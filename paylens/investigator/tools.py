"""Governed tools the investigator may call.

Each tool wraps approved SQL templates (through GovernedSqlTool) or the
deterministic V2 calculations, and records a step with the indices of the
evidence queries it produced. Claims in the final report cite these steps.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from paylens.ontology.graph import KnowledgeGraph
from paylens.replay.incident import build_incident, query
from paylens.tools.governed_sql import GovernedSqlError, GovernedSqlTool


@dataclass
class Scope:
    window_hours: int = 24
    outcome_minutes: int = 30
    method: str | None = None
    baseline_lag_hours: int | None = None

    def as_dict(self) -> dict:
        return asdict(self)


class Toolbox:
    def __init__(self, sql: GovernedSqlTool, kg: KnowledgeGraph, observed_through: datetime) -> None:
        self.sql = sql
        self.kg = kg
        self.observed_through = observed_through
        self.steps: list[dict] = []

    # --------------------------------------------------------------- record
    def _record(self, tool: str, purpose: str, hypotheses: list[str], start: int, output: Any,
                reuses: int | None = None) -> dict:
        evidence = list(range(start, len(self.sql.evidence)))
        if reuses is not None and not evidence:
            evidence = list(self.steps[reuses]["evidence"])
        step = {"index": len(self.steps), "tool": tool, "ontology_id": f"tool:{tool}",
                "label": self.kg.label(f"tool:{tool}"), "purpose": purpose, "serves": hypotheses,
                "evidence": evidence, "output": output}
        self.steps.append(step)
        return step

    def _window_params(self, report: dict, scope: Scope) -> dict:
        w = report["windows"]
        return {"baseline_start": w["baseline_start"], "baseline_end": w["baseline_end"],
                "current_start": w["current_start"], "mature_end": w["mature_end"],
                "observed_through": w["observed_through"], "outcome_seconds": 60 * scope.outcome_minutes,
                "method": scope.method}

    # ---------------------------------------------------------------- tools
    def cohort_compare(self, scope: Scope, serves: list[str]) -> tuple[dict, dict]:
        start = len(self.sql.evidence)
        report = build_incident(self.sql, observed_through=self.observed_through, window_hours=scope.window_hours,
                                outcome_minutes=scope.outcome_minutes, method=scope.method,
                                baseline_lag_hours=scope.baseline_lag_hours)
        b, c = report["baseline"], report["current"]
        output = {
            "baseline_pct": b["success_within_sla_pct"], "current_pct": c["success_within_sla_pct"],
            "delta_pp": report["delta_pp"], "z": report["overall_z"],
            "baseline_started": b["started"], "current_started": c["started"],
            "baseline_lag_hours": report["baseline_lag_hours"], "onset_hour_utc": report["incident"]["onset_hour_utc"],
            "excluded_without_start": report["excluded_without_start"],
            "routes": sorted((self._route_change(seg) for seg in report["segments"]),
                             key=lambda r: r["z"] if r["z"] is not None else 0),
        }
        return report, self._record("cohort_compare", "Compare mature cohorts at the same SLA", serves, start, output)

    def _route_change(self, seg: dict) -> dict:
        """Two-proportion test for one route, so a local incident is not averaged away."""
        b, c = seg["baseline"], seg["current"]
        nb, nc, sb, sc = b["started"], c["started"], b["success_sla"], c["success_sla"]
        z = None
        if nb and nc:
            pooled = (sb + sc) / (nb + nc)
            se = (pooled * (1 - pooled) * (1 / nb + 1 / nc)) ** 0.5
            z = (sc / nc - sb / nb) / se if se else None
        delta = (100 * sc / nc - 100 * sb / nb) if nb and nc else None
        return {"route": self.kg.route_for(seg["method"], seg["gateway"]), "method": seg["method"],
                "gateway": seg["gateway"], "baseline_started": nb, "current_started": nc,
                "delta_pp": delta, "z": z}

    def decompose(self, report: dict, serves: list[str], cohort_step: int) -> dict:
        by_gateway: dict[str, dict] = {}
        for seg in report["segments"]:
            g = by_gateway.setdefault(seg["gateway"], {"gateway": seg["gateway"], "within_pp": 0.0, "mix_pp": 0.0,
                                                        "impact_pp": 0.0, "routes": []})
            g["within_pp"] += seg["within_pp"]
            g["mix_pp"] += seg["mix_pp"]
            g["impact_pp"] += seg["impact_pp"]
            g["routes"].append(self.kg.route_for(seg["method"], seg["gateway"]) or f"{seg['method']}/{seg['gateway']}")
        attribution = report["attribution"] or {"within_pp": 0.0, "mix_pp": 0.0, "unmatched_pp": 0.0}
        gateways = sorted(by_gateway.values(), key=lambda g: g["within_pp"])
        total_within = attribution["within_pp"]
        top = gateways[0] if gateways else None
        output = {
            **{k: attribution[k] for k in ("within_pp", "mix_pp", "unmatched_pp")},
            "by_gateway": gateways,
            "top_within_gateway": top["gateway"] if top else None,
            "top_within_pp": top["within_pp"] if top else 0.0,
            "within_concentration": (top["within_pp"] / total_within) if top and total_within < 0 else 0.0,
            "routes": [{"route": self.kg.route_for(s["method"], s["gateway"]), "method": s["method"],
                        "gateway": s["gateway"], "baseline_share_pct": s["baseline_share_pct"],
                        "current_share_pct": s["current_share_pct"], "within_pp": s["within_pp"],
                        "mix_pp": s["mix_pp"], "impact_pp": s["impact_pp"],
                        "baseline_pct": s["baseline"]["success_within_sla_pct"],
                        "current_pct": s["current"]["success_within_sla_pct"]} for s in report["segments"]],
        }
        return self._record("decompose", "Split the change into within-route, mix and unmatched effects",
                            serves, len(self.sql.evidence), output, reuses=cohort_step)

    def timing_profile(self, report: dict, serves: list[str], cohort_step: int) -> dict:
        b, c = report["baseline"], report["current"]

        def share(counts, key):
            return 100 * counts[key] / counts["started"] if counts["started"] else 0.0
        settled_delta = (c["settled_only_success_pct"] or 0) - (b["settled_only_success_pct"] or 0)
        output = {
            "settled_only_baseline_pct": b["settled_only_success_pct"], "settled_only_current_pct":
            c["settled_only_success_pct"], "settled_only_delta_pp": settled_delta,
            "sla_delta_pp": report["delta_pp"], "hidden_by_settled_only_pp": settled_delta - (report["delta_pp"] or 0),
            "no_terminal_within_sla_baseline_pct": share(b, "no_terminal_within_sla"),
            "no_terminal_within_sla_current_pct": share(c, "no_terminal_within_sla"),
            "no_terminal_change_pp": share(c, "no_terminal_within_sla") - share(b, "no_terminal_within_sla"),
            "late_terminals_current": c["later"], "late_terminals_baseline": b["later"],
            "unresolved_current": c["unresolved_at_cutoff"],
        }
        return self._record("timing_profile", "Separate failed payments from late confirmations", serves,
                            len(self.sql.evidence), output, reuses=cohort_step)

    def drill_down(self, report: dict, scope: Scope, dimension_id: str, serves: list[str]) -> dict:
        column = self.kg.nodes[dimension_id].props["column"]
        start = len(self.sql.evidence)
        result = self.sql.run("cohort_dimension_v1", self._window_params(report, scope), dimension=column)
        if result["meta"]["truncated"]:
            raise GovernedSqlError("Drill-down scope is too large to compute complete evidence")
        rows = result["rows"]
        cells: dict[tuple, dict] = {}
        totals: dict[str, dict] = {}
        for row in rows:
            value = row["dim_value"] or "(blank)"
            cell = cells.setdefault((row["gateway"], value), {"baseline": [0, 0], "current": [0, 0]})
            total = totals.setdefault(value, {"baseline": [0, 0], "current": [0, 0]})
            for target in (cell, total):
                target[row["period"]][0] += row["started"]
                target[row["period"]][1] += row["success_sla"]

        def summarise(counts):
            (nb, sb), (nc, sc) = counts["baseline"], counts["current"]
            rb = 100 * sb / nb if nb else None
            rc = 100 * sc / nc if nc else None
            return {"baseline_started": nb, "current_started": nc, "baseline_pct": rb, "current_pct": rc,
                    "delta_pp": (rc - rb) if rb is not None and rc is not None else None}
        values = sorted(({"value": v, "entity": self.kg.by_value("IssuerBank", v) if column == "bank" else None,
                          **summarise(t)} for v, t in totals.items()),
                        key=lambda item: (item["delta_pp"] if item["delta_pp"] is not None else 0))
        by_cell = [{"gateway": g, "value": v, **summarise(t)} for (g, v), t in sorted(cells.items())]
        output = {"dimension": dimension_id, "column": column, "values": values, "cells": by_cell,
                  "distinct_values": len(totals)}
        return self._record("drill_down", f"Localise the change by {self.kg.label(dimension_id).lower()}",
                            serves, start, output)

    def decline_mix(self, report: dict, scope: Scope, serves: list[str]) -> dict:
        start = len(self.sql.evidence)
        rows = query(self.sql, "decline_codes_v1", self._window_params(report, scope))
        started = {"baseline": report["baseline"]["started"], "current": report["current"]["started"]}
        classes: dict[str, dict] = {}
        codes: dict[str, dict] = {}
        unmapped = set()
        for row in rows:
            cls = self.kg.decline_class(row["error_code"])
            if cls is None:
                unmapped.add(row["error_code"])
                cls = "unclassified"
            for bucket, key in ((classes, cls), (codes, row["error_code"])):
                entry = bucket.setdefault(key, {"baseline": 0, "current": 0})
                entry[row["period"]] += row["failures"]

        def rate(entry, period):
            return 100 * entry[period] / started[period] if started[period] else 0.0
        class_rows = [{"class": k, "label": self.kg.label(k) if k != "unclassified" else "Unclassified",
                       "baseline_pct": rate(v, "baseline"), "current_pct": rate(v, "current"),
                       "change_pp": rate(v, "current") - rate(v, "baseline")} for k, v in classes.items()]
        code_rows = sorted(({"code": k, "class": self.kg.decline_class(k), "baseline": v["baseline"],
                             "current": v["current"], "change_pp": rate(v, "current") - rate(v, "baseline")}
                            for k, v in codes.items()), key=lambda r: -r["change_pp"])

        def change(cls_ids):
            return sum(r["change_pp"] for r in class_rows if r["class"] in cls_ids)
        output = {"classes": class_rows, "codes": code_rows,
                  "technical_change_pp": change({"dclass:technical"}),
                  "business_change_pp": change({"dclass:business", "dclass:customer"}),
                  "top_code": code_rows[0]["code"] if code_rows else None,
                  "unmapped_codes": sorted(unmapped)}
        return self._record("decline_mix", "Classify failures with the decline taxonomy", serves, start, output)

    def impact(self, report: dict, scope: Scope, serves: list[str]) -> dict:
        start = len(self.sql.evidence)
        row = self.sql.run("cohort_amount_v1", {"current_start": report["windows"]["current_start"],
                                                "mature_end": report["windows"]["mature_end"],
                                                "method": scope.method})["rows"][0]
        delta = report["delta_pp"] or 0.0
        lost = max(0.0, -delta / 100 * report["current"]["started"])
        avg = float(row["avg_amount_paise"] or 0) / 100
        output = {"lost_successes": lost, "lost_successes_per_hour": lost / scope.window_hours,
                  "avg_ticket": avg, "currency": row["currency"] or "INR",
                  "value_at_risk": lost * avg, "value_at_risk_per_hour": lost * avg / scope.window_hours}
        return self._record("impact", "Estimate failed payments and value at risk", serves, start, output)

    def change_scope(self, changes: list[dict], verdicts: list[dict], serves: list[str], cohort_step: int) -> dict:
        output = {"changes": verdicts, "linked": [v["change_id"] for v in verdicts if v["status"] == "linked"],
                  "considered": len(changes)}
        return self._record("change_scope", "Link changes to the leading cause through ontology paths", serves,
                            len(self.sql.evidence), output, reuses=cohort_step)
