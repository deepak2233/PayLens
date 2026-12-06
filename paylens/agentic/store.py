"""Persistence for the live path: ontology versions, proposals and reviewer feedback.

* The live ontology is the newest approved :class:`OntologyRevision`, or the
  packaged file when none has been approved yet.
* Proposals from the curator are stored as ``pending``. Approving one
  re-validates it against the *current* live ontology (which may have moved
  on since it was proposed), applies it with anything it requires, and
  writes a new revision. A proposal that no longer validates is refused.
* Feedback records a reviewer's verdict for an investigation; the shadow
  report compares those labels with what the agent said.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from paylens.agentic.curator import apply_proposals, check
from paylens.ontology.graph import KnowledgeGraph, load_graph
from paylens.storage.models import AgentFeedback, OntologyProposalRecord, OntologyRevision

_CACHE: dict[str, KnowledgeGraph] = {}


class ReviewError(ValueError):
    """A decision that cannot be applied (conflict, invalid or missing dependency)."""


def live_spec(session: Session) -> dict:
    row = session.scalars(select(OntologyRevision).order_by(OntologyRevision.created_at.desc()).limit(1)).first()
    return row.spec if row else load_graph().spec


def live_graph(session: Session) -> KnowledgeGraph:
    spec = live_spec(session)
    graph = _CACHE.get(spec["version"])
    if graph is None:
        graph = _CACHE[spec["version"]] = KnowledgeGraph(spec)
    return graph


def save_proposals(session: Session, proposals: list[dict], run_id: str | None) -> list[str]:
    saved = []
    for p in proposals:
        if session.get(OntologyProposalRecord, p["id"]) is None:
            session.add(OntologyProposalRecord(proposal_id=p["id"], base_version=p["base_version"],
                                               status="pending", payload=p, source_run_id=run_id))
            saved.append(p["id"])
    return saved


def list_proposals(session: Session, status: str | None = None) -> list[dict]:
    query = select(OntologyProposalRecord).order_by(OntologyProposalRecord.created_at.desc())
    if status:
        query = query.where(OntologyProposalRecord.status == status)
    return [{**r.payload, "status": r.status, "reviewer": r.reviewer, "note": r.note,
             "decided_at": r.decided_at.isoformat() if r.decided_at else None}
            for r in session.scalars(query.limit(200))]


def decide(session: Session, proposal_id: str, approve: bool, reviewer: str, note: str = "") -> dict:
    record = session.get(OntologyProposalRecord, proposal_id)
    if record is None:
        raise KeyError(proposal_id)
    if record.status != "pending":
        raise ReviewError(f"Proposal is already {record.status}")
    stamp = datetime.now(timezone.utc)
    result: dict = {"proposal_id": proposal_id, "status": "rejected" if not approve else None}
    if approve:
        proposal = record.payload
        if not proposal.get("ops"):
            raise ReviewError("This proposal is not an ontology edit; it needs an engineer to write a rule")
        spec = live_spec(session)
        known = {item["id"] for item in spec["individuals"]}
        missing = []
        for req in proposal.get("requires", []):
            dep = session.get(OntologyProposalRecord, req)
            entity = dep.payload.get("entity") if dep else None
            if not dep or (dep.status != "approved" and entity not in known):
                missing.append(req)
        if missing:
            raise ReviewError("Approve the proposals this one depends on first: " + ", ".join(missing))
        try:
            # Dependencies are already in the live spec (checked above).
            candidate = apply_proposals(spec, [{**proposal, "requires": []}])
        except ValueError as exc:
            raise ReviewError(str(exc)) from exc
        verdict = check(candidate)
        if not verdict["valid"]:
            raise ReviewError("The proposal no longer validates against the live ontology: "
                              + "; ".join(v["message"] for v in verdict["violations"])
                              + ("; failed " + ", ".join(verdict["competency_failed"])
                                 if verdict["competency_failed"] else ""))
        session.add(OntologyRevision(version=candidate["version"], spec=candidate, parent_version=spec["version"],
                                     proposal_id=proposal_id, approved_by=reviewer, created_at=stamp))
        result.update(status="approved", version=candidate["version"], parent_version=spec["version"])
    record.status = result["status"]
    record.reviewer, record.note, record.decided_at = reviewer, note, stamp
    return result


def revisions(session: Session) -> list[dict]:
    rows = session.scalars(select(OntologyRevision).order_by(OntologyRevision.created_at.desc()).limit(100))
    return [{"version": r.version, "parent_version": r.parent_version, "proposal_id": r.proposal_id,
             "approved_by": r.approved_by, "created_at": r.created_at.isoformat()} for r in rows]


def record_feedback(session: Session, run_id: str, agent_verdict: str, correct_cause: str,
                    correct_change: str | None, reviewer: str, note: str = "") -> dict:
    row = AgentFeedback(run_id=run_id, agent_verdict=agent_verdict, correct_cause=correct_cause,
                        correct_change=correct_change, agrees=agent_verdict == correct_cause, reviewer=reviewer,
                        note=note)
    session.add(row)
    return {"run_id": run_id, "agrees": row.agrees}


def shadow_report(session: Session) -> dict:
    rows = list(session.scalars(select(AgentFeedback)))
    by_cause: dict[str, list[bool]] = {}
    for r in rows:
        by_cause.setdefault(r.correct_cause, []).append(r.agrees)
    return {"labelled": len(rows), "agreement": (sum(r.agrees for r in rows) / len(rows)) if rows else None,
            "by_cause": {k: {"labelled": len(v), "agreement": sum(v) / len(v)} for k, v in sorted(by_cause.items())},
            "ready_for_assistive_mode": len(rows) >= 50 and rows and sum(r.agrees for r in rows) / len(rows) >= 0.9}
