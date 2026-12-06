"""Competency questions: what the ontology must be able to answer.

Each question is executable with an expected answer, so a modelling change
that breaks a question fails CI instead of silently degrading the agent.
"""
from __future__ import annotations

from paylens.ontology.graph import KnowledgeGraph
from paylens.storage.sql_templates import VALID_DIMENSIONS


def _cqs(kg: KnowledgeGraph) -> list[tuple[str, str, object, object]]:
    adapter_b = kg.change_scope("gateway adapter", "Gateway B")
    tokenization = kg.change_scope("card tokenization")
    return [
        ("CQ1", "Which routes depend on Gateway B?", kg.routes(gateway="gw:b"), ["route:upi-b"]),
        ("CQ2", "Which routes can a gateway-adapter change for Gateway B affect?",
         adapter_b["routes"], ["route:upi-b"]),
        ("CQ3", "Can a card-tokenization change affect a UPI route?",
         bool(set(tokenization["routes"]) & set(kg.routes(rail="rail:upi"))), False),
        ("CQ4", "Which decline class is GATEWAY_TIMEOUT?", kg.decline_class("GATEWAY_TIMEOUT"), "dclass:technical"),
        ("CQ5", "Which hypotheses does a technical-decline surge signal?",
         sorted(kg.objects("dclass:technical", "signals")), ["hyp:gateway_regression", "hyp:issuer_outage"]),
        ("CQ6", "Which dimension localises an issuer outage?", kg.objects("hyp:issuer_outage", "localisedBy"),
         ["dim:bank"]),
        ("CQ7", "Which dimensions may slice success within SLA?",
         sorted(kg.objects("metric:success_within_sla", "allowsDimension")),
         ["dim:bank", "dim:gateway", "dim:method"]),
        ("CQ8", "Which tools test the delayed-confirmation hypothesis?",
         sorted(kg.objects("hyp:delayed_confirmation", "testedBy")), ["tool:cohort_compare", "tool:timing_profile"]),
        ("CQ9", "Which runbook mitigates a routing-mix shift?", kg.objects("hyp:mix_shift", "mitigatedBy"),
         ["rb:routing_review"]),
        ("CQ10", "Which guardrails protect the checkout v2 trial?", sorted(kg.objects("exp:checkout-v2", "hasGuardrail")),
         ["guard:duplicate_charge", "guard:refund", "guard:timeout"]),
        ("CQ11", "Does governed SQL approve every ontology dimension column?",
         all(n.props["column"] in VALID_DIMENSIONS for n in kg.instances("Dimension")), True),
        ("CQ12", "Does an HDFC outage reach every UPI and card route?", kg.routes(bank="bank:hdfc"),
         Includes(["route:card-c", "route:upi-a", "route:upi-b"])),
        ("CQ13", "Is the routing engine a routing service that can shift UPI mix?",
         kg.is_a("svc:routing-engine", "RoutingService") and "route:upi-b" in kg.change_scope("routing engine")["routes"],
         True),
        ("CQ14", "What links a Gateway B adapter change to the UPI rail?",
         [p for _, p, _ in kg.explain_path("svc:gateway-adapter", "rail:upi")][:2], ["serves", "supportsRail"]),
    ]


class Includes(list):
    """Expected answer that must be contained in the actual one.

    Use it where adding facts is legitimate (a new route on an existing
    rail), so the question guards the knowledge it was written for without
    freezing the ontology in a closed world.
    """


def run_competency_questions(kg: KnowledgeGraph) -> list[dict]:
    results = []
    for cq_id, question, answer, expected in _cqs(kg):
        if isinstance(expected, Includes):
            passed = set(expected) <= set(answer)
            shown = {"includes": list(expected)}
        else:
            passed, shown = answer == expected, expected
        results.append({"id": cq_id, "question": question, "answer": answer, "expected": shown,
                        "passed": passed})
    return results
