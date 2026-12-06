"""HTTP surface for the ontology and the investigator."""
from __future__ import annotations

import time
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from paylens.agents.llm import LLMClient
from paylens.api.access import require_access, require_live
from paylens.investigator.agent import Investigator
from paylens.ontology import load_graph, run_competency_questions, validate
from paylens.replay.api import _experiment, _read_horizon, _store
from paylens.replay.demo import ANCHOR, EXPERIMENT_ID, SCENARIO_TRUTH, SCENARIOS, demo_engine
from paylens.storage.db import analytics_scope
from paylens.tools.governed_sql import GovernedSqlError, GovernedSqlTool

router = APIRouter(prefix="/api/v2")
live = APIRouter(prefix="/api/v2/live", dependencies=[Depends(require_access), Depends(require_live)])
Scenario = Literal["incident", "mix", "delay", "bank", "steady"]


class LiveQuestion(BaseModel):
    question: str = Field(min_length=5, max_length=300)
    window_hours: int | None = Field(default=None, ge=6, le=48)
    outcome_minutes: int | None = Field(default=None, ge=1, le=1440)
    baseline_lag_hours: int | None = Field(default=None, ge=6, le=336)


def _investigator() -> Investigator:
    llm = LLMClient()
    return Investigator(load_graph(), llm if llm.enabled else None)


def _truth(scenario: str) -> dict:
    truth = dict(SCENARIO_TRUTH[scenario])
    truth["onset"] = truth["onset"].isoformat() if truth["onset"] else None
    kg = load_graph()
    truth["cause_label"] = kg.label(truth["cause"]) if truth["cause"] else "No incident"
    return {"scenario": scenario, "title": SCENARIOS[scenario], **truth}


def _describe(understanding: dict) -> dict:
    kg = load_graph()
    entities = understanding["entities"][:4]
    if not entities:
        entities = [{"id": m.id} for m in kg.instances("Metric")]
    cards = []
    for entity in entities:
        card = kg.describe(entity["id"])
        if card["type"] == "Hypothesis":
            card["runbooks"] = [kg.label(r) for r in kg.objects(card["id"], "mitigatedBy")]
        cards.append(card)
    def sentence(card: dict) -> str:
        cls = kg.classes.get(card["type"], {}).get("label", card["type"]).lower()
        parts = [f"{card['label']} is a {cls}."]
        props = card["props"]
        if card["type"] == "Metric":
            parts.append(f"Numerator: {props['numerator']}. Denominator: {props['denominator']}.")
        if card["type"] == "Hypothesis":
            parts.append(f"Signature: {props['signature']}.")
        relations = [f"{r['label']} {r['target_label']}" for r in card["outgoing"]][:4]
        relations += [f"{r['source_label']} {r['label']} it" for r in card["incoming"]][:4]
        if relations:
            parts.append("Relations: " + "; ".join(relations) + ".")
        return " ".join(parts)

    return {"kind": "describe", "verdict": "described", "verdict_label": "Ontology lookup", "cards": cards,
            "summary": {"headline": ", ".join(c["label"] for c in cards),
                        "narrative": " ".join(sentence(c) for c in cards)},
            "claims": [], "steps": [{"index": 0, "tool": "describe", "ontology_id": "tool:describe",
                                     "label": kg.label("tool:describe"), "purpose": "Look up entities in the ontology",
                                     "serves": [], "evidence": [], "output": {"entities": [c["id"] for c in cards]}}]}


def _experiment_result(payload: dict) -> dict:
    kg = load_graph()
    report = payload["report"]
    effect = report["effect"]
    step = {"index": 0, "tool": "experiment_readout", "ontology_id": "tool:experiment_readout",
            "label": kg.label("tool:experiment_readout"), "purpose": "Registered intention-to-treat readout",
            "serves": [], "evidence": list(range(len(payload["evidence"]))),
            "output": {"verdict": report["verdict"], "effect": effect, "gates": report["gates"],
                       "guardrails": report["guardrails"]}}
    claims = []
    if effect:
        for cid, text, path in (("delta", "Treatment effect {:+.2f} pp", ("effect", "delta_pp")),
                                ("ci_low", "95% CI lower bound {:+.2f} pp", ("effect", "ci95_pp", 0)),
                                ("control", "Control conversion {:.2f}%", ("effect", "control_pct")),
                                ("treatment", "Treatment conversion {:.2f}%", ("effect", "treatment_pct"))):
            node = step["output"]
            for key in path:
                node = node[key]
            claims.append({"id": cid, "text": text.format(node), "value": node, "step": 0,
                           "tool": "experiment_readout", "path": list(path), "evidence": step["evidence"],
                           "verified": True})
    exp_id = kg.by_value("Experiment", report["protocol"]["experiment_id"])
    guardrails = {kg.value(g): kg.label(g) for g in kg.objects(exp_id, "hasGuardrail")} if exp_id else {}
    labels = {"review_candidate": "Human review candidate", "inconclusive": "Inconclusive", "hold": "Hold",
              "invalid": "Invalid readout"}
    blocked = [g["name"] for g in report["gates"] + report["guardrails"] if g["state"] != "pass"]
    narrative = (f"Treatment moved conversion {effect['delta_pp']:+.2f} pp "
                 f"(95% CI {effect['ci95_pp'][0]:+.2f} to {effect['ci95_pp'][1]:+.2f}) across all assigned users. "
                 if effect else "The effect is withheld until every gate passes. ")
    narrative += ("All gates and guardrails pass; a human must still approve the rollout." if not blocked else
                  f"Blocking checks: {', '.join(blocked)}.")
    return {"kind": "experiment", "verdict": report["verdict"], "verdict_label": labels.get(report["verdict"]),
            "summary": {"headline": labels.get(report["verdict"], report["verdict"]), "narrative": narrative},
            "experiment": {"id": report["protocol"]["experiment_id"], "ontology_id": exp_id,
                           "label": kg.label(exp_id) if exp_id else report["protocol"]["experiment_id"],
                           "primary_metric": kg.label(kg.objects(exp_id, "primaryMetric")[0]) if exp_id else None,
                           "guardrail_labels": guardrails},
            "readout": report, "claims": claims, "steps": [step]}


def _answer(question: str, overrides: dict, *, scenario: str | None, live_store: bool, inv=None, engine=None,
            source: dict | None = None, truth: dict | None = None) -> dict:
    started = time.perf_counter()
    run_id = str(uuid.uuid4())
    inv = inv or _investigator()
    understanding = inv.understand(question, overrides)
    intent = understanding["intent"]
    scope = understanding["scope"]
    source = source or {"id": scenario or "live", "type": "private_stream" if live_store else "synthetic",
                        "title": "Live payment events" if live_store else SCENARIOS[scenario]}
    evidence: list[dict] = []
    if intent == "intent:experiment":
        experiments = [e for e in understanding["entities"] if e["type"] == "Experiment"]
        exp_id = load_graph().value(experiments[0]["id"]) if experiments else (None if live_store else EXPERIMENT_ID)
        if exp_id is None:
            raise HTTPException(422, "Name a registered experiment in the question")
        payload = _experiment(exp_id, public=not live_store)
        result, evidence = _experiment_result(payload), payload["evidence"]
        source = payload["source"]
    elif intent in {"intent:definition", "intent:entity"} and (understanding["entities"] or intent == "intent:definition"):
        result = _describe(understanding)
        source = {"id": "ontology", "type": "ontology", "title": f"Ontology v{load_graph().version}"}
    else:
        bind = None if live_store else (engine or demo_engine(scenario))
        with analytics_scope(bind) as session:
            if live_store:
                observed, complete = _read_horizon(session, ("payments",))
            else:
                observed, complete = ANCHOR, True
            sql = GovernedSqlTool(session, run_id, "investigator", record_audit=False)
            result = inv.investigate_incident(sql, observed_through=observed, scope=scope, question=question,
                                              focus=understanding["entities"])
            evidence = sql.evidence
        source["coverage"] = "fixture" if not live_store else "attested" if complete else "latest_event_only"
        source["observed_through"] = observed.isoformat()
    understanding = {**understanding, "scope": scope.as_dict()}
    if truth is None and scenario in SCENARIO_TRUTH and result["kind"] == "incident":
        truth = _truth(scenario)
    return {"run_id": run_id, "question": question, "understanding": understanding, "source": source,
            "truth": truth if result["kind"] == "incident" else None,
            "result": result, "evidence": evidence, "ontology_version": inv.kg.version,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1)}


@router.get("/investigate")
def investigate(question: str = Query("Why did payment success drop?", min_length=5, max_length=300),
                scenario: Scenario = "incident",
                window_hours: int | None = Query(None, ge=6, le=48),
                outcome_minutes: int | None = Query(None, ge=1, le=1440),
                baseline_lag_hours: int | None = Query(None, ge=6, le=96)):
    overrides = {"window_hours": window_hours, "outcome_minutes": outcome_minutes,
                 "baseline_lag_hours": baseline_lag_hours}
    try:
        return _answer(question, overrides, scenario=scenario, live_store=False)
    except GovernedSqlError as exc:
        raise HTTPException(422, str(exc)) from exc


@live.post("/investigate")
def live_investigate(body: LiveQuestion):
    try:
        result = _answer(body.question, body.model_dump(exclude={"question"}), scenario=None, live_store=True)
    except GovernedSqlError as exc:
        raise HTTPException(422, str(exc)) from exc
    _store(result, "investigation")
    return result


@router.get("/scenarios")
def scenarios():
    return [_truth(name) for name in SCENARIOS]


@router.get("/ontology")
def ontology():
    return load_graph().to_dict()


@router.get("/ontology/validate")
def ontology_validate():
    kg = load_graph()
    violations = validate(kg)
    questions = run_competency_questions(kg)
    return {"version": kg.version, "valid": not violations, "violations": violations,
            "competency_questions": questions, "passed": sum(q["passed"] for q in questions),
            "total": len(questions)}


@router.get("/ontology/jsonld")
def ontology_jsonld():
    return load_graph().to_jsonld()


@router.get("/ontology/entities/{entity_id:path}")
def ontology_entity(entity_id: str):
    kg = load_graph()
    if entity_id not in kg.nodes:
        raise HTTPException(404, "Unknown ontology entity")
    return kg.describe(entity_id)


@router.get("/ontology/resolve")
def ontology_resolve(text: str = Query(..., min_length=1, max_length=300)):
    kg = load_graph()
    intent, scores = kg.intent(text)
    return {"intent": intent, "intent_scores": scores, "entities": kg.resolve(text)}
