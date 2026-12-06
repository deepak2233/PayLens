"""The ontology is consistent and answers its competency questions."""
import copy

from fastapi.testclient import TestClient

from paylens.api.main import app
from paylens.ontology import KnowledgeGraph, load_graph, run_competency_questions, validate


def test_shapes_hold_and_competency_questions_pass():
    kg = load_graph()
    assert validate(kg) == []
    failed = [q for q in run_competency_questions(kg) if not q["passed"]]
    assert failed == []


def test_shape_violations_are_detected():
    spec = copy.deepcopy(load_graph().spec)
    route = next(i for i in spec["individuals"] if i["id"] == "route:upi-b")
    route["links"]["viaGateway"].append("rail:upi")          # wrong range and cardinality
    code = next(i for i in spec["individuals"] if i["id"] == "code:gateway_timeout")
    del code["props"]["data_value"]                           # required property
    spec["individuals"].append({"id": "gw:x", "type": "Gateway", "label": "X", "aliases": ["gateway a"],
                                "props": {"data_value": "X"}, "links": {"supportsRail": ["rail:upi"]}})
    rules = {v["rule"] for v in validate(KnowledgeGraph(spec))}
    assert {"range", "max-count", "required-property", "ambiguous-alias"} <= rules


def test_entity_resolution_and_intents():
    kg = load_graph()
    found = {e["id"] for e in kg.resolve("Why is UPI via Gateway B failing for HDFC payers?")}
    assert found == {"route:upi-b", "bank:hdfc"}
    assert {e["id"] for e in kg.resolve("compare gateway a and gw-c")} == {"gw:a", "gw:c"}
    assert kg.intent("Is the checkout experiment ready to ship?")[0] == "intent:experiment"
    assert kg.intent("Why did success drop?")[0] == "intent:incident"
    assert kg.intent("What is success within SLA?")[0] == "intent:definition"


def test_change_scope_follows_service_paths():
    kg = load_graph()
    assert kg.change_scope("gateway adapter", "Gateway B")["routes"] == ["route:upi-b"]
    assert kg.change_scope("routing engine")["routing"] is True
    assert kg.change_scope("issuer connector hdfc")["banks"] == ["bank:hdfc"]
    assert kg.change_scope("unknown service")["mapped"] is False
    assert kg.decline_class("ISSUER_UNAVAILABLE") == "dclass:technical"
    assert kg.decline_class("INSUFFICIENT_FUNDS") == "dclass:business"
    assert kg.decline_class("NEW_CODE") is None


def test_ontology_endpoints_and_jsonld():
    with TestClient(app) as client:
        graph = client.get("/api/v2/ontology").json()
        assert len(graph["nodes"]) == len(load_graph().nodes) and graph["edges"]
        checks = client.get("/api/v2/ontology/validate").json()
        assert checks["valid"] and checks["passed"] == checks["total"]
        doc = client.get("/api/v2/ontology/jsonld").json()
        assert "@context" in doc and any(n["@id"] == "pl:gw:b" for n in doc["@graph"])
        entity = client.get("/api/v2/ontology/entities/gw:b").json()
        assert any(r["source"] == "route:upi-b" for r in entity["incoming"])
        assert client.get("/api/v2/ontology/entities/nope").status_code == 404
        resolved = client.get("/api/v2/ontology/resolve", params={"text": "HDFC on gateway b"}).json()
        assert {e["id"] for e in resolved["entities"]} == {"bank:hdfc", "gw:b"}
