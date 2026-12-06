"""HTTP surface for the agentic investigator, the curator and the backtest.

Public endpoints run on deterministic fixtures and never change state:
the curator's proposals are returned with a what-if re-run instead of being
saved. Live endpoints need the bearer token and a database; there the
curator's proposals are stored for review and approval writes a new
ontology version.
"""
from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from paylens.agentic import metrics
from paylens.agentic.controller import AgenticInvestigator
from paylens.agentic.curator import Curator, apply_proposals
from paylens.agentic.llm import default_reasoner
from paylens.agentic.simulate import KINDS, Case, case_engine, truth
from paylens.api.access import require_access, require_live
from paylens.investigator.api import _answer, _truth
from paylens.ontology.graph import KnowledgeGraph, load_graph
from paylens.replay.api import _store
from paylens.replay.demo import SCENARIO_TRUTH, SCENARIOS, demo_engine
from paylens.storage.db import session_scope
from paylens.tools.governed_sql import GovernedSqlError

router = APIRouter(prefix="/api/v2/agent")
live = APIRouter(prefix="/api/v2/live", dependencies=[Depends(require_access), Depends(require_live)])
BACKTEST = Path(__file__).parent / "data" / "backtest.json"
KIND_TITLES = {
    "gateway": "Gateway regression", "mix": "Routing-mix shift", "delay": "Delayed confirmations",
    "bank": "Issuer bank outage", "business": "Business-decline surge", "release": "Client app release",
    "compound": "Gateway regression and issuer outage at once", "drift": "New gateway the ontology lacks",
    "steady": "No incident (control)",
}


def _agent(kg: KnowledgeGraph | None = None) -> AgenticInvestigator:
    return AgenticInvestigator(kg or load_graph(), default_reasoner())


def _case(case: str) -> Case:
    kind, _, seed = case.rpartition("-")
    if kind not in KINDS or not seed.isdigit() or not 0 <= int(seed) < 20:
        raise HTTPException(422, "Use a case like 'compound-1': a kind from /api/v2/agent/cases and a seed 0-19")
    return Case(kind, int(seed))


def _source(scenario: str | None, case: str | None) -> tuple[object, dict, dict | None]:
    if case:
        c = _case(case)
        t = truth(c)
        t["cause_label"] = load_graph().label(t["cause"]) if t["cause"] else "No incident"
        t["title"] = KIND_TITLES[c.kind]
        return case_engine(c), {"id": c.key, "type": "simulated", "title": f"{KIND_TITLES[c.kind]} · seed {c.seed}"}, t
    scenario = scenario or "incident"
    return demo_engine(scenario), {"id": scenario, "type": "synthetic", "title": SCENARIOS[scenario]}, \
        _truth(scenario) if scenario in SCENARIO_TRUTH else None


def _with_proposals(body: dict, kg: KnowledgeGraph) -> dict:
    result = body["result"]
    if result.get("kind") == "incident" and result.get("material"):
        body["proposals"] = Curator(kg, default_reasoner()).propose(result.get("ontology_gaps", {}),
                                                                     run_id=body["run_id"],
                                                                     findings=result.get("findings"))
    else:
        body["proposals"] = []
    return body


@router.get("/status")
def status():
    reasoner = default_reasoner()
    agent = AgenticInvestigator(load_graph(), reasoner)
    return {"reasoner": reasoner.name, "model": getattr(reasoner, "model", None), "llm_enabled": reasoner.enabled,
            "policy": agent.policy.name, "budget": agent.budget, "ontology_version": load_graph().version}


@router.get("/cases")
def cases():
    return [{"case": f"{k}-{s}", "kind": k, "seed": s, "title": KIND_TITLES[k], "cause": truth(Case(k, s))["cause"]}
            for k in KINDS for s in range(3)]


@router.get("/investigate")
def investigate(question: str = Query("Why did payment success drop?", min_length=5, max_length=300),
                scenario: Literal["incident", "mix", "delay", "bank", "steady"] | None = None,
                case: str | None = Query(None, max_length=20),
                window_hours: int | None = Query(None, ge=6, le=48),
                outcome_minutes: int | None = Query(None, ge=1, le=1440)):
    kg = load_graph()
    engine, source, answer_key = _source(scenario, case)
    overrides = {"window_hours": window_hours, "outcome_minutes": outcome_minutes, "baseline_lag_hours": None}
    try:
        body = _answer(question, overrides, scenario=scenario, live_store=False, inv=_agent(kg), engine=engine,
                       source=source, truth=answer_key)
    except GovernedSqlError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _with_proposals(body, kg)


@router.get("/curate")
def curate(case: str = Query("drift-0", max_length=20),
           question: str = Query("Why did payment success drop?", min_length=5, max_length=300)):
    """Run the agent, let the curator propose, apply every valid proposal in memory and re-run."""
    kg = load_graph()
    engine, source, answer_key = _source(None, case)
    before = _with_proposals(_answer(question, {}, scenario=None, live_store=False, inv=_agent(kg), engine=engine,
                                     source=source, truth=answer_key), kg)
    valid = [p for p in before["proposals"] if p["validation"]["valid"]]
    after = None
    if valid:
        kg2 = KnowledgeGraph(apply_proposals(kg.spec, valid))
        after = _answer(question, {}, scenario=None, live_store=False, inv=_agent(kg2), engine=engine,
                        source=source, truth=answer_key)
    def brief(body):
        r = body["result"]
        return {"verdict": r["verdict"], "verdict_label": r["verdict_label"], "confidence": r.get("confidence"),
                "localisation": r.get("localisation"), "linked": [c["change_id"] for c in r.get("changes", [])
                                                                  if c["status"] == "linked"],
                "changes": r.get("changes", []), "gaps": r.get("ontology_gaps", {}),
                "ontology_version": body["ontology_version"], "headline": r["summary"]["headline"],
                "narrative": r["summary"]["narrative"]}
    return {"case": case, "source": source, "truth": answer_key, "proposals": before["proposals"],
            "before": brief(before), "after": brief(after) if after else None, "applied": [p["id"] for p in valid],
            "note": "Public demo: proposals are applied in memory only. On the live path a reviewer approves each "
                    "one and every approval writes a new ontology version."}


@cache
def _backtest() -> dict:
    return json.loads(BACKTEST.read_text(encoding="utf-8")) if BACKTEST.exists() else {}


@router.get("/backtest")
def backtest():
    report = _backtest()
    if not report:
        raise HTTPException(404, "Run scripts/backtest.py to produce the backtest report")
    return report


@router.get("/metrics", response_class=PlainTextResponse)
def agent_metrics():
    return metrics.prometheus()


# --------------------------------------------------------------------- live
class LiveAgentQuestion(BaseModel):
    question: str = Field(min_length=5, max_length=300)
    window_hours: int | None = Field(default=None, ge=6, le=48)
    outcome_minutes: int | None = Field(default=None, ge=1, le=1440)
    baseline_lag_hours: int | None = Field(default=None, ge=6, le=336)


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    reviewer: str = Field(min_length=2, max_length=80)
    note: str = Field(default="", max_length=1000)


class Feedback(BaseModel):
    correct_cause: str = Field(min_length=3, max_length=60)
    correct_change: str | None = Field(default=None, max_length=40)
    reviewer: str = Field(min_length=2, max_length=80)
    note: str = Field(default="", max_length=1000)


@live.post("/agent/investigate")
def live_agent_investigate(body: LiveAgentQuestion):
    from paylens.agentic import store

    with session_scope() as session:
        kg = store.live_graph(session)
    try:
        result = _answer(body.question, body.model_dump(exclude={"question"}), scenario=None, live_store=True,
                         inv=_agent(kg))
    except GovernedSqlError as exc:
        raise HTTPException(422, str(exc)) from exc
    result = _with_proposals(result, kg)
    _store(result, "agent")
    with session_scope() as session:
        result["proposals_saved"] = store.save_proposals(session, result["proposals"], result["run_id"])
    return result


@live.get("/ontology/proposals")
def live_proposals(status: Literal["pending", "approved", "rejected"] | None = None):
    from paylens.agentic import store

    with session_scope() as session:
        return store.list_proposals(session, status)


@live.post("/ontology/proposals/{proposal_id}/decision")
def live_decide(proposal_id: str, body: Decision):
    from paylens.agentic import store

    try:
        with session_scope() as session:
            return store.decide(session, proposal_id, body.decision == "approve", body.reviewer, body.note)
    except KeyError as exc:
        raise HTTPException(404, "Unknown proposal") from exc
    except store.ReviewError as exc:
        raise HTTPException(409, str(exc)) from exc


@live.get("/ontology/revisions")
def live_revisions():
    from paylens.agentic import store

    with session_scope() as session:
        return {"live_version": store.live_spec(session)["version"], "revisions": store.revisions(session)}


@live.post("/reports/{run_id}/feedback")
def live_feedback(run_id: str, body: Feedback):
    from paylens.agentic import store
    from paylens.storage.models import Investigation

    with session_scope() as session:
        run = session.get(Investigation, run_id)
        if run is None:
            raise HTTPException(404, "Unknown run")
        verdict = (run.report.get("result") or {}).get("verdict", "unknown")
        return store.record_feedback(session, run_id, verdict, body.correct_cause, body.correct_change,
                                     body.reviewer, body.note)


@live.get("/agent/shadow")
def live_shadow():
    from paylens.agentic import store

    with session_scope() as session:
        return store.shadow_report(session)
