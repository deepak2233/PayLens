"""Backtest: measure diagnosis quality across many simulated incidents.

Three modes run on the same cases:

* ``fixed``     the v2 pipeline (fixed tool order, single cause)
* ``agentic``   the agent loop with residual reflection and exploration
* ``curated``   the agent after the curator's validated proposals are
                applied (what a reviewer approving them would get)

Scoring per case: right cause (for compound incidents both causes, in
either order), right localisation, exactly the right linked change (none
when the truth has none), false alarm on the control, and cost in queries
and time. Thresholds come from the ontology's calibration block, and
``calibration`` overrides let you sweep them here before changing the
ontology.
"""
from __future__ import annotations

import statistics
import time
from collections import defaultdict

from paylens.agentic.controller import AgenticInvestigator
from paylens.agentic.curator import Curator, apply_proposals
from paylens.agentic.llm import DisabledReasoner
from paylens.agentic.policy import HeuristicPolicy
from paylens.agentic.simulate import KINDS, Case, case_engine, suite, truth
from paylens.investigator.agent import Investigator
from paylens.investigator.tools import Scope
from paylens.ontology.graph import KnowledgeGraph, load_graph
from paylens.replay.demo import ANCHOR
from paylens.storage.db import analytics_scope
from paylens.tools.governed_sql import GovernedSqlTool

MODES = ("fixed", "agentic", "curated")


def _investigate(case: Case, kg: KnowledgeGraph, agentic: bool) -> tuple[dict, int]:
    with analytics_scope(case_engine(case)) as session:
        sql = GovernedSqlTool(session, f"backtest-{case.key}", "backtest", record_audit=False)
        inv = (AgenticInvestigator(kg, DisabledReasoner(), HeuristicPolicy()) if agentic else Investigator(kg))
        result = inv.investigate_incident(sql, observed_through=ANCHOR, scope=Scope(), question="backtest")
        return result, len(sql.evidence)


def grade(result: dict, t: dict) -> dict:
    causes = [result["verdict"]] + [s["id"] for s in result.get("secondary_causes", [])]
    expected = [t["cause"] or "no_material_degradation"]
    if t["secondary"]:
        expected.append(t["secondary"]["cause"])
    cause_ok = sorted(causes[:len(expected)]) == sorted(expected) and len(causes) == len(expected)
    loc = result.get("localisation") or {}
    want = t["gateway"] or t["bank"] or t["version"]
    found = {loc.get("value")} | {s["localisation"]["value"] for s in result.get("secondary_causes", [])}
    if t["kind"] == "compound":
        loc_ok = {t["gateway"], t["secondary"]["bank"]} <= found
    else:
        loc_ok = want is None or want in found
    linked = sorted({c["change_id"] for c in result["changes"] if c["status"] == "linked"}
                    | {c["change_id"] for s in result.get("secondary_causes", [])
                       for c in s.get("changes", []) if c["status"] == "linked"})
    change_ok = linked == ([t["change_id"]] if t["change_id"] else [])
    return {"cause_ok": cause_ok, "loc_ok": loc_ok, "change_ok": change_ok, "linked": linked,
            "false_alarm": t["cause"] is None and result["material"],
            "verdict": result["verdict"], "secondary": [s["id"] for s in result.get("secondary_causes", [])]}


def run_case(case: Case, kg: KnowledgeGraph | None = None, modes: tuple[str, ...] = MODES) -> dict:
    kg = kg or load_graph()
    t = truth(case)
    out = {"case": case.key, "kind": case.kind, "seed": case.seed, "truth": t, "modes": {}}
    agentic_result = None
    for mode in modes:
        started = time.perf_counter()
        if mode == "curated":
            base = agentic_result or _investigate(case, kg, True)[0]
            proposals = [p for p in Curator(kg).propose(base["ontology_gaps"], findings=base["findings"])
                         if p["validation"]["valid"]]
            kg2 = KnowledgeGraph(apply_proposals(kg.spec, proposals)) if proposals else kg
            result, queries = _investigate(case, kg2, True)
            extra = {"proposals_applied": len(proposals)}
        else:
            result, queries = _investigate(case, kg, mode == "agentic")
            extra = {}
            if mode == "agentic":
                agentic_result = result
        out["modes"][mode] = {**grade(result, t), "queries": queries,
                              "ms": round((time.perf_counter() - started) * 1000, 1), **extra}
    return out


def summarise(rows: list[dict], modes: tuple[str, ...] = MODES) -> dict:
    summary = {}
    for mode in modes:
        graded = [r["modes"][mode] for r in rows if mode in r["modes"]]
        incidents = [r["modes"][mode] for r in rows if mode in r["modes"] and r["truth"]["cause"]]
        controls = [r["modes"][mode] for r in rows if mode in r["modes"] and not r["truth"]["cause"]]
        with_change = [r["modes"][mode] for r in rows if mode in r["modes"] and r["truth"]["change_id"]]
        linked_any = [g for g in graded if g["linked"]]
        by_kind = defaultdict(list)
        for r in rows:
            if mode in r["modes"]:
                by_kind[r["kind"]].append(r["modes"][mode]["cause_ok"])
        summary[mode] = {
            "cases": len(graded),
            "cause_accuracy": sum(g["cause_ok"] for g in graded) / len(graded) if graded else None,
            "localisation_accuracy": sum(g["loc_ok"] for g in incidents) / len(incidents) if incidents else None,
            "change_recall": (sum(g["change_ok"] for g in with_change) / len(with_change)) if with_change else None,
            "change_precision": (sum(g["change_ok"] for g in linked_any) / len(linked_any)) if linked_any else None,
            "false_alarm_rate": (sum(g["false_alarm"] for g in controls) / len(controls)) if controls else None,
            "mean_queries": statistics.mean(g["queries"] for g in graded) if graded else None,
            "p50_ms": statistics.median(g["ms"] for g in graded) if graded else None,
            "by_kind": {k: sum(v) / len(v) for k, v in sorted(by_kind.items())},
        }
    return summary


def run(seeds: int = 3, kinds: tuple[str, ...] = KINDS, modes: tuple[str, ...] = MODES) -> dict:
    kg = load_graph()
    rows = [run_case(case, kg, modes) for case in suite(seeds, kinds)]
    return {"ontology_version": kg.version, "seeds": seeds, "kinds": list(kinds), "modes": list(modes),
            "calibration": kg.spec.get("calibration", {}), "summary": summarise(rows, modes), "cases": rows}
