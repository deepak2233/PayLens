"""Policies that decide the agent's next action.

The action space is generated from the ontology every step: an action is a
governed tool that a still-undecided hypothesis needs (``testedBy`` and
``localisedBy`` links), or an exploration drill-down on an ontology
dimension once the known hypotheses fail to explain the loss. A policy can
only reorder and choose among these actions. It cannot invent a tool, skip
the tests that could refute a hypothesis, or end the investigation while a
hypothesis is pending: the controller enforces all three.

* :class:`HeuristicPolicy` is deterministic: value of information is the
  summed prior of the undecided hypotheses an action serves, divided by its
  cost (actions that re-use the cohort query are cheaper than new queries).
* :class:`LLMPolicy` asks the model to choose, constrained by a JSON schema
  whose enum is the current action list, and falls back to the heuristic on
  any failure. Its rationale is kept in the trace for review.
"""
from __future__ import annotations

import json

from paylens.agentic import metrics
from paylens.agentic.llm import Reasoner


class HeuristicPolicy:
    name = "heuristic"

    def choose(self, state: dict, actions: list[dict]) -> tuple[dict, str]:
        best = max(actions, key=lambda a: (a["value"] / a["cost"], -actions.index(a)))
        served = ", ".join(best["serves_labels"]) or "exploration"
        why = (f"Highest value of information: tests {served} (combined prior {best['value']:.2f}) "
               f"{'re-using the cohort query' if best['cost'] == 1 else 'with one governed query'}")
        return best, why


class LLMPolicy:
    name = "llm"

    SYSTEM = (
        "You direct a payment-incident investigation. Each step you choose ONE action from the list "
        "you are given; actions are governed tools that test hypotheses from a payments ontology. "
        "Prefer the action most likely to separate the leading hypotheses from each other. "
        "Base your choice only on the evidence summaries provided. Never state numbers that are not "
        "in the evidence. Keep the rationale to one or two sentences."
    )

    def __init__(self, reasoner: Reasoner, fallback: HeuristicPolicy | None = None) -> None:
        self.reasoner = reasoner
        self.fallback = fallback or HeuristicPolicy()

    def choose(self, state: dict, actions: list[dict]) -> tuple[dict, str]:
        schema = {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": [a["id"] for a in actions]},
                "rationale": {"type": "string"},
            },
            "required": ["action", "rationale"],
            "additionalProperties": False,
        }
        user = json.dumps({"state": state, "actions": [{k: a[k] for k in ("id", "label", "purpose", "serves_labels")}
                                                        for a in actions]}, default=str)
        reply = self.reasoner.complete_json(self.SYSTEM, user, schema, purpose="policy")
        chosen = next((a for a in actions if reply and a["id"] == reply.get("action")), None)
        rationale = (reply or {}).get("rationale")
        if chosen is None or not isinstance(rationale, str) or not rationale.strip():
            metrics.incr("policy_fallbacks")
            best, why = self.fallback.choose(state, actions)
            return best, why + " (model unavailable or reply invalid; heuristic used)"
        return chosen, rationale.strip()[:400]


def make_policy(reasoner: Reasoner):
    return LLMPolicy(reasoner) if reasoner.enabled else HeuristicPolicy()
