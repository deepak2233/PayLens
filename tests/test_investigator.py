"""Evaluation harness: the investigator must recover the injected truth.

Each public scenario has an answer key (paylens.replay.demo.SCENARIO_TRUTH).
These tests fail if a change to the ontology, rules or SQL stops the agent
from naming the right cause, localising it, linking the right change,
avoiding false alarms, or backing every number with verified evidence.
"""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from paylens.api.main import app
from paylens.replay.demo import SCENARIO_TRUTH

SCENARIOS = list(SCENARIO_TRUTH)


@pytest.fixture(scope="module")
def answers():
    with TestClient(app) as client:
        return {name: client.get("/api/v2/investigate",
                                 params={"question": "Why did payment success drop?", "scenario": name}).json()
                for name in SCENARIOS}


@pytest.mark.parametrize("name", SCENARIOS)
def test_root_cause_matches_answer_key(answers, name):
    truth, result = SCENARIO_TRUTH[name], answers[name]["result"]
    if truth["cause"] is None:
        assert result["verdict"] == "no_material_degradation"
        assert not result["material"]
        assert all(h["status"] == "not_required" for h in result["hypotheses"])
    else:
        assert result["verdict"] == truth["cause"]
        assert result["confidence"] == "high"
        assert sum(h["status"] == "supported" for h in result["hypotheses"]) == 1


@pytest.mark.parametrize("name", [n for n in SCENARIOS if SCENARIO_TRUTH[n]["cause"]])
def test_localisation_onset_and_change_linking(answers, name):
    truth, body = SCENARIO_TRUTH[name], answers[name]
    result = body["result"]
    loc = result["localisation"]
    if truth["bank"]:
        assert loc["kind"] == "bank" and loc["value"] == truth["bank"]
    else:
        assert loc["value"] == truth["gateway"]
    onset = result["incident_report"]["incident"]["onset_hour_utc"]
    assert onset is not None
    assert datetime.fromisoformat(onset + ":00:00+00:00") >= truth["onset"].replace(minute=0)
    linked = [c["change_id"] for c in result["changes"] if c["status"] == "linked"]
    assert linked == ([truth["change_id"]] if truth["change_id"] else [])
    assert body["truth"]["cause"] == truth["cause"]


def test_decoy_change_is_rejected_by_ontology_path(answers):
    decoy = next(c for c in answers["bank"]["result"]["changes"] if c["change_id"] == "CHG-9110")
    assert decoy["status"] == "rejected"
    assert any("cannot cause an issuer outage" in r for r in decoy["reasons"])


@pytest.mark.parametrize("name", SCENARIOS)
def test_every_claim_is_verified_against_its_step(answers, name):
    body = answers[name]
    result = body["result"]
    steps = {s["index"]: s for s in result["steps"]}
    assert result["claims"]
    for claim in result["claims"]:
        assert claim["verified"]
        node = steps[claim["step"]]["output"]
        for key in claim["path"]:
            node = node[key]
        assert node == claim["value"]
        assert all(0 <= i < len(body["evidence"]) for i in claim["evidence"])
    numbers = [c["value"] for c in result["claims"]]
    assert result["summary"]["narrative"] and numbers


def test_plan_comes_from_ontology_and_untestable_is_honest(answers):
    result = answers["incident"]["result"]
    assert [p["tool"] for p in result["plan"]][:2] == ["tool:cohort_compare", "tool:decompose"]
    app_release = next(h for h in result["hypotheses"] if h["id"] == "hyp:app_release")
    assert app_release["status"] == "untestable"
    assert result["runbooks"] and result["runbooks"][0]["requires_approval"] is True


def test_short_window_uses_yesterday_baseline_and_finds_ongoing_incident():
    with TestClient(app) as client:
        body = client.get("/api/v2/investigate", params={
            "question": "Why did UPI success drop in the last 6 hours?", "scenario": "incident"}).json()
    scope = body["understanding"]["scope"]
    assert scope == {"window_hours": 6, "outcome_minutes": 30, "method": "upi", "baseline_lag_hours": 24}
    assert body["result"]["verdict"] == "hyp:gateway_regression"
    assert [c["change_id"] for c in body["result"]["changes"] if c["status"] == "linked"] == ["CHG-8841"]


def test_intent_routing_to_experiment_and_definitions():
    with TestClient(app) as client:
        exp = client.get("/api/v2/investigate", params={"question": "Is the checkout experiment ready to ship?"}).json()
        assert exp["result"]["kind"] == "experiment"
        assert exp["result"]["verdict"] == "review_candidate"
        assert exp["result"]["experiment"]["primary_metric"] == "User conversion within assignment horizon"
        assert exp["truth"] is None
        definition = client.get("/api/v2/investigate", params={"question": "What is success within SLA?"}).json()
        assert definition["result"]["kind"] == "describe"
        assert "Denominator" in definition["result"]["summary"]["narrative"]
        assert client.post("/api/v2/live/investigate", json={"question": "Why did it drop?"}).status_code in (401, 503)
