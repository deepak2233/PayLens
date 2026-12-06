"""The agentic investigator: a bounded observe → decide → act loop over the ontology.

What the agent adds to the fixed v2 pipeline:

1. **Adaptive control.** After every step it re-scores all hypotheses and
   generates the next actions from the ontology (the tools still-undecided
   hypotheses need). A policy, heuristic or LLM, chooses among them. If the
   first query shows no material drop it stops at once.
2. **Reflection on the residual.** When one cause is supported, the agent
   removes the traffic it explains and re-tests what is left, so a second,
   concurrent cause (an issuer outage during a gateway regression) is found
   instead of being blurred into "unexplained". When nothing is supported it
   tries joint explanations before giving up.
3. **Exploration.** If the loss is still unexplained it drills into other
   approved dimensions to find where the loss concentrates, and reports that
   as a finding with a candidate hypothesis for people to review.
4. **Ontology gaps.** Entities the data or the change log mention that the
   ontology lacks (a new gateway, bank, service or decline code) are handed to
   the curator agent, which proposes validated ontology updates for approval.

What it cannot do, by construction: invent a tool, an entity, a number or a
verdict. Tools are governed SQL; verdicts come from the hypothesis rules;
every number is a claim verified against the step that produced it; the
loop has a step budget; changes to the ontology need human approval.
"""
from __future__ import annotations

import time
from datetime import datetime

from paylens.agentic import metrics
from paylens.agentic.llm import DisabledReasoner, Reasoner
from paylens.agentic.policy import HeuristicPolicy, make_policy
from paylens.investigator.agent import Investigator
from paylens.investigator.hypotheses import (
    REQUIRES,
    bank_profile,
    calibration,
    gateway_profile,
    materiality,
    residual,
    score,
)
from paylens.investigator.tools import Scope, Toolbox
from paylens.ontology.graph import KnowledgeGraph

DEFAULT_BUDGET = 10
_COST = {"decompose": 1, "timing_profile": 1}  # re-use the cohort query; everything else is a new query


def _fmt(v: float | None) -> str:
    return "n/a" if v is None else f"{v:+.2f} pp"


class AgenticInvestigator(Investigator):
    def __init__(self, kg: KnowledgeGraph | None = None, reasoner: Reasoner | None = None, policy=None,
                 budget: int = DEFAULT_BUDGET, llm=None) -> None:
        super().__init__(kg, llm)
        self.reasoner = reasoner or DisabledReasoner()
        self.policy = policy or make_policy(self.reasoner)
        self.budget = budget

    # ------------------------------------------------------------ understand
    def understand(self, question: str, overrides: dict) -> dict:
        """Ontology resolution, then typo-tolerant matching, then optional model extraction.

        Model output is limited to ids from the ontology and merged only when
        the id exists, so the model can widen recall but not invent entities.
        """
        found = super().understand(question, overrides)
        known = {e["id"] for e in found["entities"]}
        extra = [e for e in self.kg.resolve_fuzzy(question) if e["id"] not in known]
        if self.reasoner.enabled:
            candidates = [n for n in self.kg.nodes.values()
                          if n.type in {"PaymentRail", "Gateway", "IssuerBank", "Route", "Experiment", "Metric"}]
            schema = {"type": "object", "properties": {"entities": {"type": "array", "items": {
                "type": "string", "enum": [n.id for n in candidates]}}}, "required": ["entities"],
                "additionalProperties": False}
            reply = self.reasoner.complete_json(
                "Map the user's question to the ontology entities it refers to. Return only ids from the enum; "
                "return an empty list if none apply.",
                f"Question: {question}\nEntities: " + "; ".join(f"{n.id} = {n.label}" for n in candidates),
                schema, purpose="entities")
            for eid in (reply or {}).get("entities", []):
                if eid in self.kg.nodes and eid not in known and all(e["id"] != eid for e in extra):
                    node = self.kg.nodes[eid]
                    extra.append({"id": eid, "type": node.type, "label": node.label, "matched": "model"})
        if extra:
            entities = found["entities"] + extra
            from paylens.investigator.agent import parse_scope

            scope, notes = parse_scope(question, self.kg, entities, overrides)
            found = {**found, "entities": entities, "scope": scope, "scope_notes": notes
                     + [f"Matched {e['label']} by {'model' if e['matched'] == 'model' else 'close spelling'}"
                        for e in extra]}
        return found

    # ----------------------------------------------------------- investigate
    def investigate_incident(self, sql, *, observed_through: datetime, scope: Scope, question: str = "",
                             focus: list[dict] | None = None) -> dict:
        kg = self.kg
        cal = calibration(kg)
        started = time.perf_counter()
        tools = Toolbox(sql, kg, observed_through)
        plan, serving = self.plan()
        trace: list[dict] = []

        report, cohort = tools.cohort_compare(scope, serving["tool:cohort_compare"])
        material, material_reason = materiality(cohort["output"], cal)
        steps = {"cohort_compare": cohort}
        trace.append(self._entry("observe", "cohort_compare", cohort, "Always first: is there a material drop?",
                                 material_reason, "rule"))
        stopped = None
        if not material:
            skipped = sum(len(v) for v in REQUIRES.values())
            stopped = "No material drop, so no hypothesis needs testing; stopped after one query"
            trace.append({"kind": "stop", "thought": stopped, "skipped_checks": skipped})
        else:
            for _ in range(self.budget):
                ranked = score(kg, steps, True, cal)
                actions = self._actions(ranked, steps)
                if not actions:
                    break
                state = self._state(cohort, ranked, steps, question)
                action, why = self.policy.choose(state, actions)
                step = self._run(action["id"], tools, report, scope, serving, steps, cohort)
                after = score(kg, steps, True, cal)
                decided = [h for h in after if h["status"] not in {"pending"}
                           and next(r for r in ranked if r["id"] == h["id"])["status"] == "pending"]
                trace.append(self._entry("act", action["id"], step, why,
                                         "; ".join(f"{h['label']}: {h['status']}" for h in decided) or "No change",
                                         self.policy.name))
            else:
                stopped = f"Step budget of {self.budget} reached"

        ranked = score(kg, steps, material, cal)
        secondary, findings = [], []
        if material:
            ranked, secondary = self._reflect(ranked, steps, tools, trace, cal)
            if not any(h["status"] == "supported" for h in ranked):
                findings = self._explore(report, scope, steps, tools, trace, cal)
        result = self.finish(tools, report, steps, material, material_reason, scope, focus, plan, started,
                             ranked=ranked)
        for sec in secondary:
            sec["changes"] = self._link_changes(report["incident"]["changes_in_window"],
                                                next(h for h in ranked if h["id"] == sec["id"]),
                                                sec["localisation"], report)
        if secondary:
            result["summary"]["narrative"] += " " + " ".join(s["narrative"] for s in secondary)
            result["confidence"] = "medium" if result["confidence"] == "high" else result["confidence"]
        result["kind"] = "incident"
        result["mode"] = "agentic"
        result["secondary_causes"] = secondary
        result["findings"] = findings
        result["ontology_gaps"] = self.ontology_gaps(steps, result["changes"])
        result["agent"] = {"policy": self.policy.name, "reasoner": self.reasoner.name, "budget": self.budget,
                           "actions_taken": sum(1 for t in trace if t["kind"] == "act"),
                           "queries": len(sql.evidence), "stopped": stopped, "trace": trace}
        metrics.incr("runs", "agentic")
        metrics.incr("verdicts", result["verdict"])
        metrics.observe("investigation", result["duration_ms"])
        return result

    # --------------------------------------------------------------- actions
    def _actions(self, ranked: list[dict], steps: dict) -> list[dict]:
        kg = self.kg
        pending = [h for h in ranked if h["status"] == "pending"]
        wanted: dict[str, list[dict]] = {}
        for h in pending:
            for need in h.get("missing", []):
                wanted.setdefault(need, []).append(h)
        out = []
        for key, hyps in wanted.items():
            tool = "tool:" + key.split(":")[0]
            label = kg.label(tool) + (f" by {kg.label('dim:' + key.split(':')[1]).lower()}" if ":" in key else "")
            out.append({"id": key, "tool": tool, "label": label, "purpose": kg.nodes[tool].props.get("purpose", ""),
                        "serves": [h["id"] for h in hyps], "serves_labels": [h["label"] for h in hyps],
                        "value": sum(h["prior"] or 0.05 for h in hyps), "cost": _COST.get(key, 2)})
        order = ["decompose", "timing_profile", "decline_mix", "drill_down:bank", "drill_down:app_version"]
        return sorted(out, key=lambda a: order.index(a["id"]) if a["id"] in order else 99)

    def _state(self, cohort: dict, ranked: list[dict], steps: dict, question: str) -> dict:
        c = cohort["output"]
        return {"question": question, "delta_pp": c["delta_pp"], "z": c["z"],
                "hypotheses": [{"id": h["id"], "label": h["label"], "status": h["status"],
                                "signature": h["signature"], "evidence": h["reasons"][:3]} for h in ranked],
                "steps_done": list(steps)}

    def _run(self, key: str, tools: Toolbox, report: dict, scope: Scope, serving: dict, steps: dict,
             cohort: dict) -> dict:
        kg = self.kg
        if key == "decompose":
            step = tools.decompose(report, serving["tool:decompose"], cohort["index"])
        elif key == "timing_profile":
            step = tools.timing_profile(report, serving["tool:timing_profile"], cohort["index"])
        elif key == "decline_mix":
            step = tools.decline_mix(report, scope, serving["tool:decline_mix"])
        elif key.startswith("drill_down:"):
            dim = "dim:" + key.split(":")[1]
            users = [h.id for h in kg.instances("Hypothesis") if dim in kg.objects(h.id, "localisedBy")]
            step = tools.drill_down(report, scope, dim, users)
        else:
            raise ValueError(f"Unknown action {key}")
        steps[key] = step
        return step

    @staticmethod
    def _entry(kind: str, action: str, step: dict, thought: str, observation: str, decided_by: str) -> dict:
        return {"kind": kind, "action": action, "tool": step["ontology_id"], "label": step["label"],
                "step": step["index"], "queries": len(step["evidence"]), "thought": thought,
                "observation": observation, "decided_by": decided_by}

    # ------------------------------------------------------------ reflection
    def _reflect(self, ranked: list[dict], steps: dict, tools: Toolbox, trace: list[dict],
                 cal: dict) -> tuple[list[dict], list[dict]]:
        """Test the residual after the leading cause, or joint causes when none is supported."""
        bank_step = steps.get("drill_down:bank")
        if not bank_step:
            return ranked, []
        drill = bank_step["output"]
        by_id = {h["id"]: h for h in ranked}
        leading = next((h for h in ranked if h["status"] == "supported"), None)
        secondary: list[dict] = []
        output: dict = {"leading": leading["id"] if leading else None}

        def material_residual(res: dict) -> bool:
            return (res["delta_pp"] is not None and res["z"] is not None
                    and res["delta_pp"] <= -cal["residual_drop_pp"] and res["z"] <= cal["material_z"])

        def issuer_on(exclude_gateways: tuple) -> dict | None:
            prof = bank_profile(drill, cal, exclude_gateways=exclude_gateways)
            if prof["worst"] is None:
                return None
            ok = (prof["worst_delta_pp"] <= -cal["bank_drop_pp"] and prof["others_delta_pp"] is not None
                  and prof["others_delta_pp"] > -cal["other_banks_flat_pp"]
                  and len(prof["gateways_affected"]) >= min(2, len({c["gateway"] for c in drill["cells"]}
                                                                - set(exclude_gateways))))
            return prof if ok else None

        def gateway_on(exclude_values: tuple) -> dict | None:
            prof = gateway_profile(drill, cal, exclude_values=exclude_values)
            worst = prof["worst"]
            if not worst or worst["delta_pp"] is None or not worst["banks"]:
                return None
            others = [g["delta_pp"] for g in prof["gateways"][1:] if g["delta_pp"] is not None]
            ok = (worst["delta_pp"] <= -5 and worst["banks_hit"] / worst["banks"] >= 0.6
                  and all(o > -cal["other_banks_flat_pp"] for o in others))
            return worst if ok else None

        if leading and leading["id"] in {"hyp:gateway_regression", "hyp:delayed_confirmation"}:
            gw = steps["decompose"]["output"]["top_within_gateway"]
            res = residual(drill, gateways=(gw,))
            output["residual"] = {"removed": gw, **res}
            note = f"Removed {gw}; the remaining traffic changed {_fmt(res['delta_pp'])}"
            if material_residual(res):
                prof = issuer_on((gw,))
                if prof:
                    secondary.append(self._secondary("hyp:issuer_outage", by_id, prof, res, gw))
                    note += f"; {prof['worst']} fails across the rest: a concurrent issuer outage"
                else:
                    note += "; still material, but no known cause fits the residual"
            else:
                note += ", within normal variation: one cause explains the drop"
            trace.append({"kind": "reflect", "action": "residual", "tool": "tool:residual",
                          "label": self.kg.label("tool:residual"), "thought":
                          f"Is anything left after explaining {gw}?", "observation": note, "decided_by": "rule"})
        elif leading and leading["id"] == "hyp:issuer_outage":
            bank = bank_profile(drill, cal)["worst"]
            res = residual(drill, values=(bank,))
            output["residual"] = {"removed": bank, **res}
            note = f"Removed {bank}; the remaining traffic changed {_fmt(res['delta_pp'])}"
            if material_residual(res):
                worst = gateway_on((bank,))
                if worst:
                    secondary.append(self._secondary("hyp:gateway_regression", by_id, worst, res, bank))
                    note += f"; {worst['gateway']} fails across other banks: a concurrent gateway regression"
                else:
                    note += "; still material, but no known cause fits the residual"
            else:
                note += ", within normal variation: one cause explains the drop"
            trace.append({"kind": "reflect", "action": "residual", "tool": "tool:residual",
                          "label": self.kg.label("tool:residual"), "thought":
                          f"Is anything left after explaining {bank}?", "observation": note, "decided_by": "rule"})
        elif leading is None:
            # Joint explanation: the worst gateway once its bank effect is removed,
            # and the worst bank once that gateway is removed.
            g = gateway_profile(drill, cal)["worst"]
            gw = g["gateway"] if g else None
            bank_prof = issuer_on((gw,)) if gw else None
            gw_hit = gateway_on((bank_prof["worst"],)) if bank_prof else None
            note = "No single cause fits"
            if bank_prof and gw_hit and gw_hit["gateway"] == gw:
                loss_gw = residual(drill, values=(bank_prof["worst"],))
                loss_bank = residual(drill, gateways=(gw,))
                gw_first = (loss_gw["delta_pp"] or 0) <= (loss_bank["delta_pp"] or 0)
                primary, other = ("hyp:gateway_regression", "hyp:issuer_outage") if gw_first else \
                    ("hyp:issuer_outage", "hyp:gateway_regression")
                h = by_id[primary]
                h["status"], h["score"] = "supported", 0.7
                h["reasons"].append(
                    f"Supported jointly: with {bank_prof['worst']} removed, {gw} still falls "
                    f"{_fmt(gw_hit['delta_pp'])} across {gw_hit['banks_hit']} of {gw_hit['banks']} banks; "
                    f"with {gw} removed, {bank_prof['worst']} still falls {_fmt(bank_prof['worst_delta_pp'])}")
                h["joint"] = True
                if other == "hyp:issuer_outage":
                    secondary.append(self._secondary(other, by_id, bank_prof, loss_bank, gw))
                else:
                    secondary.append(self._secondary(other, by_id, gw_hit, loss_gw, bank_prof["worst"]))
                note = (f"Two concurrent causes: {gw} regression and {bank_prof['worst']} issuer outage; "
                        f"{by_id[primary]['label'].lower()} carries more of the loss")
                output["joint"] = {"gateway": gw, "bank": bank_prof["worst"]}
            trace.append({"kind": "reflect", "action": "joint", "tool": "tool:residual",
                          "label": self.kg.label("tool:residual"),
                          "thought": "No hypothesis fits alone; could two causes together explain the loss?",
                          "observation": note, "decided_by": "rule"})
        if secondary or "residual" in output or "joint" in output:
            tools._record("residual", "Remove the explained traffic and re-test the rest", [s["id"] for s in secondary],
                          len(tools.sql.evidence), {**output, "secondary": [s["id"] for s in secondary]},
                          reuses=bank_step["index"])
        order = {"supported": 0, "explained": 1, "pending": 2, "refuted": 3, "untestable": 4, "not_required": 5}
        ranked.sort(key=lambda item: (order[item["status"]], -item["score"], item["label"]))
        return ranked, secondary

    def _secondary(self, hid: str, by_id: dict, prof: dict, res: dict, removed: str) -> dict:
        kg = self.kg
        h = by_id[hid]
        if hid == "hyp:issuer_outage":
            entity = prof.get("entity") or kg.by_value("IssuerBank", prof["worst"])
            loc = {"kind": "bank", "entity": entity, "label": kg.label(entity) if entity else prof["worst"],
                   "value": prof["worst"], "routes": kg.routes(bank=entity) if entity else [],
                   "gateways_affected": prof["gateways_affected"]}
            narrative = (f"A second cause runs at the same time: with {removed} removed, {loc['label']} still falls "
                         f"{_fmt(prof['worst_delta_pp'])} while other banks stay flat (concurrent issuer outage).")
        else:
            entity = kg.by_value("Gateway", prof["gateway"])
            loc = {"kind": "gateway", "entity": entity, "label": kg.label(entity) if entity else prof["gateway"],
                   "value": prof["gateway"], "routes": kg.routes(gateway=entity) if entity else []}
            narrative = (f"A second cause runs at the same time: with {removed} removed, {loc['label']} still falls "
                         f"{_fmt(prof['delta_pp'])} across issuer banks (concurrent gateway regression).")
        if h["status"] != "supported":
            h["status"], h["score"] = "explained", max(h["score"], 0.5)
            h["reasons"].append(f"Supported on the residual after removing {removed}: a concurrent cause")
        return {"id": hid, "label": h["label"], "localisation": loc, "residual": res, "narrative": narrative,
                "runbooks": [{"id": r, "label": kg.label(r), **kg.nodes[r].props}
                             for r in kg.objects(hid, "mitigatedBy")]}

    # ------------------------------------------------------------ exploration
    def _explore(self, report: dict, scope: Scope, steps: dict, tools: Toolbox, trace: list[dict],
                 cal: dict) -> list[dict]:
        """Find where an unexplained loss concentrates, across approved dimensions."""
        kg = self.kg
        findings = []
        for dim in ("dim:method", "dim:gateway"):
            key = "drill_down:" + dim.split(":")[1]
            if key not in steps:
                steps[key] = tools.drill_down(report, scope, dim, [])
        for key, step in steps.items():
            if not key.startswith("drill_down:"):
                continue
            values = step["output"]["values"]
            losses = [(v, (v["current_pct"] - v["baseline_pct"]) * v["current_started"] / 100)
                      for v in values if v["delta_pp"] is not None]
            total = sum(loss for _, loss in losses if loss < 0)
            if total >= 0 or not losses:
                continue
            value, loss = min(losses, key=lambda item: item[1])
            share = loss / total
            if share >= 0.6 and value["delta_pp"] <= -cal["route_drop_pp"]:
                dim_label = kg.label("dim:" + key.split(":")[1])
                findings.append({"dimension": key.split(":")[1], "label": dim_label, "value": value["value"],
                                 "share_of_loss": share, "delta_pp": value["delta_pp"], "step": step["index"],
                                 "candidate_hypothesis": f"Loss concentrated in {dim_label.lower()} "
                                                         f"{value['value']} with no matching hypothesis"})
        findings.sort(key=lambda f: -f["share_of_loss"])
        trace.append({"kind": "explore", "action": "explore", "tool": "tool:explore", "label": kg.label("tool:explore"),
                      "thought": "No known hypothesis explains the loss; where does it concentrate?",
                      "observation": ("; ".join(f"{f['value']} ({f['label'].lower()}) carries "
                                                f"{f['share_of_loss']:.0%} of the loss" for f in findings[:3])
                                      or "The loss is spread out; escalate for manual review"),
                      "decided_by": "rule"})
        return findings

    # ----------------------------------------------------------- ontology gaps
    def ontology_gaps(self, steps: dict, changes: list[dict]) -> dict:
        kg = self.kg
        gaps = {"gateways": [], "banks": [], "decline_codes": [], "services": [], "app_versions": []}
        if "decompose" in steps:
            for r in steps["decompose"]["output"]["routes"]:
                if r["route"] is None and kg.by_value("Gateway", r["gateway"]) is None:
                    gaps["gateways"].append({"gateway": r["gateway"], "method": r["method"],
                                             "current_share_pct": r["current_share_pct"],
                                             "step": steps["decompose"]["index"]})
        if "drill_down:bank" in steps:
            for v in steps["drill_down:bank"]["output"]["values"]:
                if v["entity"] is None and v["value"] not in {"(blank)", ""}:
                    gaps["banks"].append({"bank": v["value"], "current_started": v["current_started"],
                                          "step": steps["drill_down:bank"]["index"]})
        if "decline_mix" in steps:
            out = steps["decline_mix"]["output"]
            for code in out["unmapped_codes"]:
                row = next((c for c in out["codes"] if c["code"] == code), {})
                gaps["decline_codes"].append({"code": code, "current": row.get("current"),
                                              "change_pp": row.get("change_pp"), "step": steps["decline_mix"]["index"]})
        for ch in changes:
            if not ch.get("ontology_service"):
                gaps["services"].append({"service": ch["service"], "gateway": ch.get("gateway"),
                                         "change_id": ch["change_id"]})
        return {k: v for k, v in gaps.items() if v}


def investigator_for(kg: KnowledgeGraph, reasoner: Reasoner | None = None, deterministic: bool = False):
    if deterministic:
        return AgenticInvestigator(kg, DisabledReasoner(), HeuristicPolicy())
    return AgenticInvestigator(kg, reasoner)
