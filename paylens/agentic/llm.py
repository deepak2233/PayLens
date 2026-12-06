"""Reasoning client for the agentic layer.

The model is used for judgement calls whose answer can be checked:

* which ontology action to run next (an id from a fixed list),
* which ontology entities a question names (ids that must exist),
* how to classify an unknown decline code (a class id from the taxonomy).

Every call uses structured output, so the reply must match a JSON schema
whose enums are generated from the ontology: the model can only pick an
option the ontology allows. Every caller validates the reply again and falls
back to a deterministic rule when the model is off, slow, refuses or replies
with anything unexpected. Numbers and verdicts never come from the model.

Configuration (environment):

* ``PAYLENS_AGENT_LLM``   ``anthropic`` to enable, anything else disables
* ``PAYLENS_AGENT_MODEL`` model id, default ``claude-opus-5-5``
* ``PAYLENS_AGENT_EFFORT`` ``low`` by default; these are short routing choices
* credentials: the Anthropic SDK's usual resolution (``ANTHROPIC_API_KEY``,
  an ``ant auth login`` profile, ...)
"""
from __future__ import annotations

import json
import logging
import os
from typing import Protocol

from paylens.agentic import metrics

log = logging.getLogger("paylens.agentic")
DEFAULT_MODEL = "claude-opus-5-5"


class Reasoner(Protocol):
    name: str

    @property
    def enabled(self) -> bool: ...

    def complete_json(self, system: str, user: str, schema: dict, *, purpose: str) -> dict | None: ...


class DisabledReasoner:
    name = "deterministic"

    @property
    def enabled(self) -> bool:
        return False

    def complete_json(self, system: str, user: str, schema: dict, *, purpose: str) -> dict | None:
        return None


class AnthropicReasoner:
    """Claude through the official SDK, with schema-constrained replies."""

    name = "claude"

    def __init__(self, model: str | None = None, effort: str | None = None, timeout_s: float = 30.0) -> None:
        self.model = model or os.getenv("PAYLENS_AGENT_MODEL", DEFAULT_MODEL)
        self.effort = effort or os.getenv("PAYLENS_AGENT_EFFORT", "low")
        self._client = None
        try:
            import anthropic

            self._anthropic = anthropic
            self._client = anthropic.Anthropic(timeout=timeout_s, max_retries=2)
        except Exception as exc:  # SDK missing or no credentials: stay deterministic
            log.info("Agent reasoner disabled: %s", exc)

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def complete_json(self, system: str, user: str, schema: dict, *, purpose: str) -> dict | None:
        if self._client is None:
            return None
        metrics.incr("llm_calls", purpose)
        try:
            response = self._client.beta.messages.create(
                model=self.model,
                max_tokens=4000,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
                # On a policy decline the API retries on a fallback model inside the same call.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except self._anthropic.APIError as exc:
            metrics.incr("llm_failures", purpose)
            log.warning("Agent reasoner call failed (%s): %s", purpose, exc)
            return None
        if response.stop_reason in {"refusal", "max_tokens"}:
            metrics.incr("llm_failures", purpose)
            return None
        text = next((block.text for block in response.content if block.type == "text"), None)
        try:
            return json.loads(text) if text else None
        except json.JSONDecodeError:
            metrics.incr("llm_failures", purpose)
            return None


def default_reasoner() -> Reasoner:
    if os.getenv("PAYLENS_AGENT_LLM", "").lower() == "anthropic":
        reasoner = AnthropicReasoner()
        if reasoner.enabled:
            return reasoner
    return DisabledReasoner()
