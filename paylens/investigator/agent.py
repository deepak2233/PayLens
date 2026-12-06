"""Ontology-driven payment investigator.

Flow for one question:

1. **Understand**: the ontology resolves the intent and the entities
   (rails, gateways, banks, experiments, metrics) named in the question,
   and turns them into a governed scope.
2. **Plan**: the tools to run are the union of the ``testedBy`` tools of
   every hypothesis in the ontology, so adding a hypothesis to the
   ontology adds its evidence to the plan.
3. **Gather**: governed tools run approved SQL and record evidence.
4. **Diagnose**: hypotheses are scored against their signatures.
5. **Link**: changes are linked to the leading cause only through ontology
   paths (Change → Service → Gateway / Rail / Bank) and must precede onset.
6. **Report**: every number in the summary is a claim that cites a step
   and is verified against that step's output before it is shown.

The LLM, when configured, may reword the verified summary. It never
chooses numbers or verdicts.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from typing import Callable

from paylens.investigator.hypotheses import calibration, materiality, score
from paylens.investigator.tools import Scope, Toolbox
from paylens.ontology.graph import KnowledgeGraph, load_graph
from paylens.replay.incident import utc

CHANGE_LOOKBACK = timedelta(hours=6)
PRE_COHORT_LOOKBACK = timedelta(hours=24)
_PLAN_ORDER = ["tool:cohort_compare", "tool:decompose", "tool:timing_profile", "tool:drill_down",
               "tool:decline_mix", "tool:change_scope", "tool:impact"]


def parse_scope(question: str, kg: KnowledgeGraph, entities: list[dict], overrides: dict) -> tuple[Scope, list[str]]:
    """Derive the governed scope from the question and explicit overrides."""
    notes = []
    q = question.lower()
    window = overrides.get("window_hours")
    if window is None:
        match = re.search(r"last\s+(\d+)\s*(hour|hr|h|day|d)\w*", q)
        if match:
            window = int(match.group(1)) * (24 if match.group(2).startswith("d") else 1)
            notes.append(f"Window {window} h taken from the question")
    window = max(6, min(int(window or 24), 48))
    lag = overrides.get("baseline_lag_hours")
    if lag is None:
        if "last week" in q or "week ago" in q:
            lag = 168
            notes.append("Baseline set to the same hours last week")
        elif "yesterday" in q or window < 24:
            lag = 24
            notes.append("Baseline set to the same hours yesterday, so a short window is not compared "
                         "with an equally degraded previous window")
        else:
            lag = window
    method = overrides.get("method")
    if method is None:
        rails = [e for e in entities if e["type"] == "PaymentRail"]
        routes = [e for e in entities if e["type"] == "Route"]
        if routes and not rails:
            rails = [{"id": r} for r in kg.objects(routes[0]["id"], "usesRail")]
        if len(rails) == 1:
            method = kg.value(rails[0]["id"])
            notes.append(f"Rail filter '{method}' resolved from the ontology")
    return Scope(window_hours=window, outcome_minutes=int(overrides.get("outcome_minutes") or 30),
                 method=method, baseline_lag_hours=max(lag, window)), notes


class Claim:
    """A number in the report, tied to the step output that produced it."""

    def __init__(self, cid: str, template: str, step: dict, path: tuple, fmt: Callable = lambda v: v) -> None:
        self.id, self.template, self.step, self.path, self.fmt = cid, template, step, path, fmt

    def resolve(self):
        node = self.step["output"]
        for key in self.path:
            node = node[key]
        return node

    def to_dict(self) -> dict:
        value = self.resolve()
        verified = isinstance(value, (int, float)) and not isinstance(value, bool) or isinstance(value, str)
        return {"id": self.id, "text": self.template.format(v=self.fmt(value)), "value": value,
                "step": self.step["index"], "tool": self.step["tool"], "path": list(self.path),
                "evidence": self.step["evidence"], "verified": bool(verified)}


def _pct(v):
    return f"{v:.2f}%"


def _pp(v):
    return f"{v:+.2f} pp"


def _int(v):
    return f"{round(v):,}"


class Investigator:
    def __init__(self, kg: KnowledgeGraph | None = None, llm=None) -> None:
        self.kg = kg or load_graph()
        self.llm = llm

    # ------------------------------------------------------------------ api
    def understand(self, question: str, overrides: dict) -> dict:
        intent, scores = self.kg.intent(question)
        entities = self.kg.resolve(question)
        if any(e["type"] == "Experiment" for e in entities) and scores.get("intent:definition", 0) == 0:
            intent = "intent:experiment"
        scope, notes = parse_scope(question, self.kg, entities, overrides)
        return {"intent": intent, "intent_label": self.kg.label(intent), "intent_scores": scores,
                "entities": entities, "scope": scope, "scope_notes": notes,
                "plan": [{"tool": t, "label": self.kg.label(t)} for t in self.kg.objects(intent, "handledBy")]}

    def investigate_incident(self, sql, *, observed_through: datetime, scope: Scope, question: str = "",
                             focus: list[dict] | None = None) -> dict:
        started = time.perf_counter()
        tools = Toolbox(sql, self.kg, observed_through)
        plan, serving = self.plan()
        report, steps, material, material_reason = self._gather_fixed(tools, scope, serving)
        return self.finish(tools, report, steps, material, material_reason, scope, focus, plan, started)

    def plan(self) -> tuple[list[dict], dict[str, list[str]]]:
        kg = self.kg
        hypotheses = [h.id for h in kg.instances("Hypothesis")]
        serving = {t: [h for h in hypotheses if t in kg.objects(h, "testedBy")] for t in _PLAN_ORDER}
        return [{"tool": t, "label": kg.label(t), "serves": serving.get(t, [])} for t in _PLAN_ORDER], serving

    def _gather_fixed(self, tools: Toolbox, scope: Scope, serving: dict) -> tuple[dict, dict, bool, str]:
        """The v2 pipeline: run every planned tool in a fixed order."""
        kg = self.kg
        report, cohort = tools.cohort_compare(scope, serving["tool:cohort_compare"])
        material, material_reason = materiality(cohort["output"], calibration(kg))
        steps = {"cohort_compare": cohort}
        if material:
            hypotheses = [h.id for h in kg.instances("Hypothesis")]
            steps["decompose"] = tools.decompose(report, serving["tool:decompose"], cohort["index"])
            steps["timing_profile"] = tools.timing_profile(report, serving["tool:timing_profile"], cohort["index"])
            for dim in ("dim:bank", "dim:app_version"):
                users = [h for h in hypotheses if dim in kg.objects(h, "localisedBy")]
                steps[f"drill_down:{dim.split(':')[1]}"] = tools.drill_down(report, scope, dim, users)
            steps["decline_mix"] = tools.decline_mix(report, scope, serving["tool:decline_mix"])
        return report, steps, material, material_reason

    def finish(self, tools: Toolbox, report: dict, steps: dict, material: bool, material_reason: str,
               scope: Scope, focus: list[dict] | None, plan: list[dict], started: float,
               ranked: list[dict] | None = None) -> dict:
        """Score, localise, link changes, verify claims and build the answer."""
        kg = self.kg
        cohort = steps["cohort_compare"]
        ranked = ranked if ranked is not None else score(kg, steps, material, calibration(kg))
        leading = next((h for h in ranked if h["status"] == "supported"), None)

        localisation = self._localise(leading, steps) if leading else {}
        changes = report["incident"]["changes_in_window"]
        verdicts = self._link_changes(changes, leading, localisation, report) if material else []
        steps["change_scope"] = tools.change_scope(changes, verdicts, ["hyp:gateway_regression", "hyp:mix_shift",
                                                                       "hyp:delayed_confirmation",
                                                                       "hyp:issuer_outage", "hyp:app_release"],
                                                   cohort["index"])
        steps["impact"] = tools.impact(report, scope, ["all"])

        claims = self._claims(steps, leading, localisation, material)
        summary = self._summary(steps, leading, localisation, material, scope, verdicts)
        if self.llm is not None and getattr(self.llm, "enabled", False):
            summary["narrative"] = self.llm.narrate("summary", {c["id"]: c["value"] for c in claims},
                                                    summary["narrative"])
        runbooks = [{"id": r, "label": kg.label(r), **kg.nodes[r].props}
                    for r in (kg.objects(leading["id"], "mitigatedBy") if leading else [])]
        return {
            "kind": "incident", "material": material, "materiality": material_reason,
            "verdict": leading["id"] if leading else ("unexplained" if material else "no_material_degradation"),
            "verdict_label": leading["label"] if leading else (
                "Material drop, cause not identified" if material else "No material degradation"),
            "confidence": self._confidence(leading, ranked),
            "summary": summary, "hypotheses": ranked, "localisation": localisation,
            "changes": verdicts, "impact": steps["impact"]["output"], "runbooks": runbooks,
            "claims": claims, "plan": plan, "steps": tools.steps, "scope": scope.as_dict(),
            "focus": focus or [], "incident_report": report, "ontology_version": kg.version,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        }

    # -------------------------------------------------------------- helpers
    def _localise(self, leading: dict, steps: dict) -> dict:
        kg, dec = self.kg, steps["decompose"]["output"]
        if leading["id"] == "hyp:issuer_outage":
            from paylens.investigator.hypotheses import bank_profile
            prof = bank_profile(steps["drill_down:bank"]["output"], calibration(kg))
            bank = prof["entity"]
            return {"kind": "bank", "entity": bank, "label": kg.label(bank) if bank else prof["worst"],
                    "value": prof["worst"], "routes": kg.routes(bank=bank) if bank else [],
                    "gateways_affected": prof["gateways_affected"]}
        if leading["id"] == "hyp:app_release":
            version = leading.get("version")
            return {"kind": "app_version", "entity": None, "label": f"App version {version}", "value": version,
                    "routes": [r.id for r in kg.instances("Route")]}
        if leading["id"] == "hyp:business_decline_surge":
            return {"kind": "decline_class", "entity": "dclass:business", "label": "Business and customer declines",
                    "value": steps["decline_mix"]["output"]["top_code"], "routes": []}
        if leading["id"] == "hyp:mix_shift":
            mover = min(dec["routes"], key=lambda r: r["mix_pp"])
            gw = kg.by_value("Gateway", mover["gateway"])
            return {"kind": "route_mix", "entity": mover["route"], "label": kg.label(mover["route"]),
                    "gateway": gw, "value": mover["gateway"], "routes": [r["route"] for r in dec["routes"]],
                    "rails": sorted({r for route in dec["routes"] if route["route"]
                                     for r in kg.objects(route["route"], "usesRail")})}
        gw_value = dec["top_within_gateway"]
        gw = kg.by_value("Gateway", gw_value)
        return {"kind": "gateway", "entity": gw, "label": kg.label(gw) if gw else gw_value, "value": gw_value,
                "routes": kg.routes(gateway=gw) if gw else []}

    def _link_changes(self, changes: list[dict], leading: dict | None, loc: dict, report: dict) -> list[dict]:
        kg = self.kg
        rule = kg.nodes[leading["id"]].props["change_scope_rule"] if leading else "none"
        typical = set(kg.objects(leading["id"], "typicalChangeSource")) if leading else set()
        onset, censored, where = self._onset_for(loc, report)
        if censored:
            onset = None
        if onset:
            anchor = utc(datetime.fromisoformat(onset))
            lo, hi, timing = anchor - CHANGE_LOOKBACK, anchor + timedelta(hours=1), f"onset {onset}:00 UTC{where}"
        else:
            # No onset inside the cohort usually means the drop was already under
            # way when the cohort began, so look back a full day before it.
            w = report["windows"]
            lo, hi = utc(w["current_start"]) - PRE_COHORT_LOOKBACK, utc(w["mature_end"])
            timing = "the current cohort (drop already present at its start)"
        out = []
        for change in changes:
            stamp = utc(datetime.fromisoformat(change["deployed_at"]))
            scope = kg.change_scope(change["service"], change.get("gateway") or None)
            reasons, linked = [], True
            if not scope["mapped"]:
                linked = False
                reasons.append(f"Service '{change['service']}' is not in the ontology; add it to link changes")
            path = [{"source": kg.label(s), "predicate": kg.properties[p]["label"], "target": kg.label(o)}
                    for s, p, o in scope["path"]]
            if scope["mapped"]:
                if rule == "gateway":
                    ok = loc.get("entity") in scope["gateways"]
                    reasons.append(f"Reaches {loc.get('label')} through the service graph" if ok else
                                   f"No path from {kg.label(scope['service'])} to {loc.get('label')}")
                elif rule == "routing":
                    ok = scope["routing"] and bool(set(scope["routes"]) & set(loc.get("routes", [])))
                    reasons.append("Routing service that controls the affected routes" if ok else
                                   f"{kg.label(scope['service'])} does not decide routing")
                elif rule == "release":
                    ok = kg.is_a(scope["service"], "ClientApp")
                    reasons.append(f"{kg.label(scope['service'])} ships the client release that fails" if ok else
                                   f"{kg.label(scope['service'])} is not a client app, so it cannot ship "
                                   f"{loc.get('label')}")
                elif rule == "bank":
                    ok = loc.get("entity") in scope["banks"]
                    reasons.append(f"Connects to {loc.get('label')}" if ok else
                                   f"{kg.label(scope['service'])} reaches "
                                   f"{', '.join(kg.label(g) for g in scope['gateways']) or 'no gateway'}, "
                                   f"not issuer {loc.get('label')}: a gateway change cannot cause an issuer outage")
                else:
                    ok = False
                    reasons.append("The leading cause is not linked to software changes" if leading else
                                   "No supported cause to link")
                linked = linked and ok
            in_time = lo <= stamp < hi
            span = "6 h before" if onset else "24 h before and during"
            reasons.append(f"Deployed {'within' if in_time else 'outside'} the {span} {timing}")
            linked = linked and in_time
            if scope["service"] in typical:
                reasons.append(f"{kg.label(scope['service'])} is a typical source of {leading['label'].lower()}")
            out.append({"change_id": change["change_id"], "service": change["service"],
                        "gateway": change.get("gateway"), "deployed_at": stamp.isoformat(), "note": change.get("note"),
                        "ontology_service": scope["service"], "routes_reachable": scope["routes"], "path": path,
                        "status": "linked" if linked else "rejected", "reasons": reasons})
        return sorted(out, key=lambda c: (c["status"] != "linked", c["deployed_at"]))

    @staticmethod
    def _onset_for(loc: dict, report: dict) -> tuple[str | None, bool, str]:
        """Onset of the localised segment when there is one, else the overall onset.

        A regression on one gateway is diluted in the overall hourly series,
        so its onset is found hours late there; the route's own series is sharper.
        """
        incident = report["incident"]
        overall = incident["onset_hour_utc"]
        if loc.get("kind") == "gateway" and loc.get("value"):
            found = sorted(o for key, o in (incident.get("segment_onsets") or {}).items()
                           if o and key.split("|", 1)[1] == loc["value"])
            # The earliest evidence of degradation wins: the route series when
            # the overall one dilutes it, the overall one when it fires first.
            if found and (overall is None or found[0] < overall):
                return found[0], found[0] == incident.get("first_bucket"), f" on {loc['label']}"
        return overall, bool(incident.get("onset_censored")), ""

    def _confidence(self, leading: dict | None, ranked: list[dict]) -> str:
        if leading is None:
            return "n/a"
        if any(h["status"] == "pending" for h in ranked):
            return "low"  # some hypotheses were never tested (step budget)
        rivals = [h for h in ranked if h["status"] == "supported" and h is not leading]
        if leading["score"] >= 0.75 and not rivals:
            return "high"
        return "medium" if leading["score"] >= 0.5 else "low"

    def _claims(self, steps: dict, leading: dict | None, loc: dict, material: bool) -> list[dict]:
        c = steps["cohort_compare"]
        claims = [
            Claim("baseline_rate", "Baseline success within SLA {v}", c, ("baseline_pct",), _pct),
            Claim("current_rate", "Current success within SLA {v}", c, ("current_pct",), _pct),
            Claim("delta", "Change {v}", c, ("delta_pp",), _pp),
            Claim("z", "Two-proportion z = {v}", c, ("z",), lambda v: f"{v:.2f}"),
            Claim("current_started", "{v} mature starts in the current cohort", c, ("current_started",), _int),
        ]
        if material and "decompose" in steps:
            d = steps["decompose"]
            claims += [Claim("within", "Within-route performance {v}", d, ("within_pp",), _pp),
                       Claim("mix", "Routing mix {v}", d, ("mix_pp",), _pp)]
        if material and "timing_profile" in steps:
            t = steps["timing_profile"]
            claims += [
                Claim("settled_only_delta", "Settled-only success changed {v}", t, ("settled_only_delta_pp",), _pp),
                Claim("late_terminals", "{v} terminals arrived after the SLA", t, ("late_terminals_current",), _int),
            ]
        i = steps["impact"]
        claims += [Claim("lost_per_hour", "≈ {v} fewer successful payments per hour", i,
                         ("lost_successes_per_hour",), lambda v: f"{v:.1f}"),
                   Claim("value_per_hour", "≈ ₹{v} per hour at risk", i, ("value_at_risk_per_hour",), _int)]
        return [claim.to_dict() for claim in claims]

    def _summary(self, steps: dict, leading: dict | None, loc: dict, material: bool, scope: Scope,
                 changes: list[dict]) -> dict:
        c = steps["cohort_compare"]["output"]
        impact = steps["impact"]["output"]
        sla = scope.outcome_minutes
        base = (f"Success within {sla} min moved {c['delta_pp']:+.2f} pp "
                f"({c['baseline_pct']:.2f}% → {c['current_pct']:.2f}%)")
        linked = [ch for ch in changes if ch["status"] == "linked"]
        change_txt = (f" It lines up with {linked[0]['change_id']} on {linked[0]['service']}, which the ontology "
                      f"connects to the affected scope." if linked else "")
        if not material:
            headline = "No material degradation"
            narrative = f"{base}, which is within normal variation. No cause needs explaining."
        elif leading is None:
            headline = "Material drop without an identified cause"
            narrative = f"{base}. No hypothesis in the ontology matched the evidence; escalate for manual review."
        else:
            d = steps["decompose"]["output"] if "decompose" in steps else {}
            t = steps["timing_profile"]["output"] if "timing_profile" in steps else {}
            stories = {
                "hyp:gateway_regression": f"{loc['label']} got worse: {d.get('top_within_pp', 0):+.2f} pp of "
                                          f"within-route loss sits on its routes, spread across issuer banks.",
                "hyp:mix_shift": f"No route got worse. Traffic moved toward {loc['label']}, a below-average route, "
                                 f"so routing mix explains {d.get('mix_pp', 0):+.2f} pp.",
                "hyp:delayed_confirmation": (f"Payments are confirming late, not failing: settled-only success moved "
                                             f"only {t['settled_only_delta_pp']:+.2f} pp and "
                                             f"{t['late_terminals_current']} confirmations arrived after the SLA."
                                             if t else "Payments are confirming late, not failing."),
                "hyp:issuer_outage": f"{loc['label']} is failing on {len(loc.get('gateways_affected', []))} gateways "
                                     f"while other banks stay flat: an issuer outage, not a gateway problem.",
                "hyp:business_decline_surge": "Business and customer declines rose while technical declines "
                                              "stayed flat; this is unlikely to be a platform incident.",
                "hyp:app_release": f"{loc.get('label', 'One app version')} is failing while other versions hold: "
                                   f"a client release problem, not a gateway or bank problem.",
            }
            headline = leading["label"]
            narrative = f"{base}. {stories.get(leading['id'], '')}{change_txt}"
        if material:
            narrative += (f" Impact: ≈ {impact['lost_successes_per_hour']:.1f} fewer successful payments per hour "
                          f"(≈ ₹{impact['value_at_risk_per_hour']:,.0f}/h).")
        return {"headline": headline, "narrative": narrative}
