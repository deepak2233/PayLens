"""The agentic layer: bounded loop, multi-cause reflection, curator, review flow and backtest."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from paylens.agentic import store
from paylens.agentic.backtest import grade, run_case, summarise
from paylens.agentic.controller import AgenticInvestigator
from paylens.agentic.curator import Curator, apply_ops, apply_proposals, check
from paylens.agentic.llm import DisabledReasoner
from paylens.agentic.policy import HeuristicPolicy, LLMPolicy
from paylens.agentic.simulate import Case, case_engine, truth
from paylens.api.main import app
from paylens.investigator.hypotheses import calibration
from paylens.investigator.tools import Scope
from paylens.ontology import load_graph
from paylens.ontology.graph import KnowledgeGraph
from paylens.replay.demo import ANCHOR, SCENARIO_TRUTH, demo_engine
from paylens.storage.db import analytics_scope, make_engine
from paylens.storage.models import Base
from paylens.tools.governed_sql import GovernedSqlTool


def investigate(engine, kg=None, policy=None, **kwargs):
    kg = kg or load_graph()
    agent = AgenticInvestigator(kg, DisabledReasoner(), policy or HeuristicPolicy(), **kwargs)
    with analytics_scope(engine) as session:
        sql = GovernedSqlTool(session, "test", "agent", record_audit=False)
        return agent.investigate_incident(sql, observed_through=ANCHOR, scope=Scope(), question="why")


@pytest.mark.parametrize("name", list(SCENARIO_TRUTH))
def test_agent_matches_every_public_answer_key(name):
    result = investigate(demo_engine(name))
    want = SCENARIO_TRUTH[name]["cause"] or "no_material_degradation"
    assert result["verdict"] == want
    assert all(c["verified"] for c in result["claims"])
    assert result["agent"]["trace"][0]["action"] == "cohort_compare"


def test_agent_stops_early_without_a_material_drop():
    result = investigate(demo_engine("steady"))
    assert result["agent"]["stopped"].startswith("No material drop")
    assert result["agent"]["actions_taken"] == 0
    assert [t["kind"] for t in result["agent"]["trace"]] == ["observe", "stop"]


def test_actions_come_from_pending_hypotheses_and_budget_holds():
    result = investigate(demo_engine("incident"), budget=2)
    assert result["agent"]["actions_taken"] == 2
    assert result["agent"]["stopped"] == "Step budget of 2 reached"
    acts = [t for t in result["agent"]["trace"] if t["kind"] == "act"]
    assert all(t["tool"].startswith("tool:") for t in acts)


@pytest.mark.parametrize("seed", [0, 1])
def test_compound_incident_finds_both_causes(seed):
    case = Case("compound", seed)
    result = investigate(case_engine(case))
    causes = {result["verdict"], *(s["id"] for s in result["secondary_causes"])}
    assert causes == {"hyp:gateway_regression", "hyp:issuer_outage"}
    places = {result["localisation"]["value"], *(s["localisation"]["value"] for s in result["secondary_causes"])}
    assert places == {"Gateway B", "HDFC"}
    assert any(t["kind"] == "reflect" for t in result["agent"]["trace"])
    assert grade(result, truth(case))["cause_ok"]


def test_curator_closes_ontology_drift_with_validated_proposals():
    kg = load_graph()
    case = Case("drift", 0)
    before = investigate(case_engine(case), kg)
    assert set(before["ontology_gaps"]) == {"gateways", "decline_codes", "services"}
    assert not [c for c in before["changes"] if c["status"] == "linked"]
    proposals = Curator(kg).propose(before["ontology_gaps"])
    kinds = {p["kind"] for p in proposals}
    assert {"add_gateway", "add_service", "add_decline_code", "add_link"} <= kinds
    assert all(p["validation"]["valid"] for p in proposals)
    service = next(p for p in proposals if p["kind"] == "add_service")
    gateway = next(p for p in proposals if p["kind"] == "add_gateway")
    assert service["requires"] == [gateway["id"]] and service["source"] == "catalog"
    code = next(p for p in proposals if p["kind"] == "add_decline_code")
    assert code["ops"][0]["individual"]["links"]["hasClass"] == ["dclass:technical"]
    kg2 = KnowledgeGraph(apply_proposals(kg.spec, proposals))
    assert kg2.version == "2.1.1"
    after = investigate(case_engine(case), kg2)
    assert [c["change_id"] for c in after["changes"] if c["status"] == "linked"] == [truth(case)["change_id"]]
    assert after["ontology_gaps"] == {}


def test_invalid_operations_and_missing_dependencies_are_refused():
    kg = load_graph()
    with pytest.raises(ValueError):
        apply_ops(kg.spec, [{"op": "add_link", "subject": "svc:nope", "predicate": "serves", "object": "gw:a"}])
    bad = apply_ops(kg.spec, [{"op": "add_link", "subject": "svc:routing-engine", "predicate": "serves",
                               "object": "rail:upi"}])
    assert not check(bad)["valid"]
    with pytest.raises(ValueError):
        apply_proposals(kg.spec, [{"id": "p2", "ops": [], "requires": []},
                                  {"id": "p3", "ops": [{"op": "add_alias", "id": "gw:a", "alias": "x"}],
                                   "requires": ["p-missing"]}])


class FakeReasoner:
    name = "fake"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    @property
    def enabled(self):
        return True

    def complete_json(self, system, user, schema, *, purpose):
        self.calls.append((purpose, schema))
        return self.replies.pop(0) if self.replies else None


def test_llm_policy_is_constrained_and_falls_back():
    actions = [{"id": "decompose", "label": "Decompose", "purpose": "", "serves_labels": ["Mix"], "value": 0.2,
                "cost": 1},
               {"id": "decline_mix", "label": "Declines", "purpose": "", "serves_labels": ["Gateway"], "value": 0.6,
                "cost": 2}]
    fake = FakeReasoner([{"action": "decline_mix", "rationale": "Separates gateway from mix."},
                         {"action": "drop_tables", "rationale": "no"}])
    policy = LLMPolicy(fake)
    chosen, why = policy.choose({}, actions)
    assert chosen["id"] == "decline_mix" and why == "Separates gateway from mix."
    assert fake.calls[0][1]["properties"]["action"]["enum"] == ["decompose", "decline_mix"]
    chosen, why = policy.choose({}, actions)
    assert chosen["id"] in {"decompose", "decline_mix"} and "heuristic used" in why


def test_llm_choices_do_not_change_the_verdict():
    picks = [{"action": a, "rationale": "Model pick"} for a in
             ("drill_down:app_version", "timing_profile", "drill_down:bank", "decline_mix", "decompose")]
    result = investigate(demo_engine("incident"), policy=LLMPolicy(FakeReasoner(picks)))
    assert result["verdict"] == "hyp:gateway_regression"
    assert result["agent"]["trace"][1]["action"] == "drill_down:app_version"
    assert result["agent"]["trace"][1]["thought"] == "Model pick"


def test_model_classifies_unknown_codes_only_into_the_taxonomy():
    kg = load_graph()
    fake = FakeReasoner([{"class_id": "dclass:business", "confidence": "high", "rationale": "Risk refusal"}])
    cls, source, confidence, _ = Curator(kg, fake).classify_code("RISK_HOLD")
    assert (cls, source, confidence) == ("dclass:business", "model", "high")
    cls, source, _, _ = Curator(kg).classify_code("WEIRD_THING")
    assert cls is None and source == "rule"


def test_typo_tolerant_entity_resolution():
    kg = load_graph()
    assert [e["id"] for e in kg.resolve_fuzzy("why are hdcf payments failing")] == ["bank:hdfc"]
    assert [e["id"] for e in kg.resolve_fuzzy("is gatway b down")] == ["gw:b"]
    assert kg.resolve_fuzzy("why did card payments drop yesterday") == []


def test_calibration_comes_from_the_ontology_and_can_be_overridden():
    kg = load_graph()
    assert calibration(kg)["bank_drop_pp"] == kg.spec["calibration"]["bank_drop_pp"]
    spec = {**kg.spec, "calibration": {**kg.spec["calibration"], "material_drop_pp": 50.0, "route_drop_pp": 90.0}}
    result = investigate(demo_engine("incident"), KnowledgeGraph(spec))
    assert result["verdict"] == "no_material_degradation"


def test_review_flow_versions_the_ontology_and_records_feedback(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'review.db'}")
    Base.metadata.create_all(engine)
    kg = load_graph()
    gaps = {"gateways": [{"gateway": "Gateway D", "method": "upi", "current_share_pct": 20.0, "step": 1}],
            "services": [{"service": "upi collect service", "gateway": "Gateway D", "change_id": "CHG-1"}]}
    proposals = Curator(kg).propose(gaps, run_id="run-1")
    gateway = next(p for p in proposals if p["kind"] == "add_gateway")
    service = next(p for p in proposals if p["kind"] == "add_service")
    with Session(engine) as session, session.begin():
        assert set(store.save_proposals(session, proposals, "run-1")) == {p["id"] for p in proposals}
        assert store.save_proposals(session, proposals, "run-1") == []
        with pytest.raises(store.ReviewError):
            store.decide(session, service["id"], True, "alex")
        first = store.decide(session, gateway["id"], True, "alex", "Confirmed with routing team")
        assert first == {"proposal_id": gateway["id"], "status": "approved", "version": "2.1.1",
                         "parent_version": kg.version}
        second = store.decide(session, service["id"], True, "sam")
        assert second["version"] == "2.1.2"
        live = store.live_graph(session)
        assert live.version == "2.1.2" and "svc:upi-collect-service" in live.nodes
        assert [r["version"] for r in store.revisions(session)][:2] == ["2.1.2", "2.1.1"]
        with pytest.raises(store.ReviewError):
            store.decide(session, gateway["id"], True, "alex")
        store.record_feedback(session, "run-1", "hyp:gateway_regression", "hyp:gateway_regression", "CHG-1", "alex")
        store.record_feedback(session, "run-2", "hyp:mix_shift", "hyp:gateway_regression", None, "alex")
    with Session(engine) as session:
        report = store.shadow_report(session)
        assert report["labelled"] == 2 and report["agreement"] == 0.5
        assert not report["ready_for_assistive_mode"]


def test_backtest_grades_modes_and_the_committed_report_holds_up():
    row = run_case(Case("compound", 1), modes=("fixed", "agentic"))
    assert not row["modes"]["fixed"]["cause_ok"] and row["modes"]["agentic"]["cause_ok"]
    summary = summarise([row], modes=("fixed", "agentic"))
    assert summary["agentic"]["cause_accuracy"] == 1.0
    with TestClient(app) as client:
        report = client.get("/api/v2/agent/backtest").json()
    s = report["summary"]
    assert s["agentic"]["cause_accuracy"] >= s["fixed"]["cause_accuracy"]
    assert s["curated"]["change_recall"] >= s["agentic"]["change_recall"]
    assert s["agentic"]["false_alarm_rate"] == 0 and s["agentic"]["change_precision"] == 1.0
    assert report["ontology_version"] == load_graph().version


def test_agent_endpoints():
    with TestClient(app) as client:
        assert client.get("/api/v2/agent/status").json()["policy"] == "heuristic"
        assert len(client.get("/api/v2/agent/cases").json()) == 27
        body = client.get("/api/v2/agent/investigate", params={"case": "compound-0"}).json()
        assert body["result"]["mode"] == "agentic" and body["truth"]["secondary"]["bank"] == "HDFC"
        assert body["source"]["type"] == "simulated"
        demo = client.get("/api/v2/agent/investigate",
                          params={"question": "Why are hdcf payments failing?", "scenario": "bank"}).json()
        assert demo["understanding"]["entities"][0]["id"] == "bank:hdfc"
        assert demo["result"]["verdict"] == "hyp:issuer_outage"
        curated = client.get("/api/v2/agent/curate", params={"case": "drift-1"}).json()
        assert curated["before"]["linked"] == [] and curated["after"]["linked"] == ["CHG-N001"]
        assert client.get("/api/v2/agent/investigate", params={"case": "nope-1"}).status_code == 422
        assert "paylens_agent_runs_total" in client.get("/api/v2/agent/metrics").text
        assert client.post("/api/v2/live/agent/investigate", json={"question": "Why did it drop?"}).status_code in (401, 503)
        assert client.get("/api/v2/live/ontology/proposals").status_code in (401, 503)


def test_simulated_truth_is_reproducible():
    assert truth(Case("bank", 2)) == truth(Case("bank", 2))
    assert datetime.fromisoformat(truth(Case("gateway", 0))["onset"]) < ANCHOR
