"""The curator agent: keeps the ontology in step with the data and the service catalogue.

A hand-maintained ontology drifts: a new gateway goes live, a team ships a
new service, a bank starts returning a decline code nobody mapped. The
investigator then cannot localise or link changes. The curator closes that
loop without giving up control:

1. **Detect gaps.** The investigator reports entities the data or change log
   mention that the ontology lacks (gateways, banks, services, decline codes).
2. **Propose.** Each gap becomes a proposal: concrete operations on the
   ontology (add an individual, a link or an alias), with its evidence, its
   source (service catalogue, data, model or rule) and a confidence.
   Unknown decline codes are classified by the model when one is
   configured (constrained to the taxonomy's class ids) and otherwise by
   keyword rules; low-confidence proposals are marked for closer review.
3. **Validate.** Every proposal is applied to a copy of the ontology and
   must pass the shape checks and every competency question. Invalid
   proposals are kept with their violations but cannot be approved.
4. **Approve.** Nothing changes until a person approves. An approval writes a
   new ontology version with the reviewer, the proposal and the parent
   version, so every change is auditable and reversible.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from paylens.agentic import metrics
from paylens.agentic.llm import DisabledReasoner, Reasoner
from paylens.ontology.competency import run_competency_questions
from paylens.ontology.graph import KnowledgeGraph
from paylens.ontology.shapes import validate

CATALOG = Path(__file__).parent / "data" / "service_catalog.json"
RAILS = {"upi": "rail:upi", "card": "rail:card"}
_CODE_RULES = (
    ("dclass:technical", ("TIMEOUT", "UNAVAILABLE", "EXPIRED", "ERROR", "SDK", "NETWORK", "SYSTEM", "DOWN")),
    ("dclass:business", ("INSUFFICIENT", "LIMIT", "DECLINE", "RISK", "FRAUD", "BLOCKED", "RESTRICTED")),
    ("dclass:customer", ("ABORT", "CANCEL", "AUTH", "PIN", "OTP", "USER")),
)


def load_catalog(path: Path = CATALOG) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"services": [], "gateways": []}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def gateway_id(name: str) -> str:
    return "gw:" + _slug(re.sub(r"^gateway\s+", "", name.strip(), flags=re.I))


def bump(version: str) -> str:
    major, minor, patch = (int(p) for p in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


# --------------------------------------------------------------------- ops
def apply_ops(spec: dict, ops: list[dict]) -> dict:
    """Apply proposal operations to a copy of the spec. Raises ValueError on a bad op."""
    spec = copy.deepcopy(spec)
    index = {item["id"]: item for item in spec["individuals"]}
    for op in ops:
        kind = op["op"]
        if kind == "add_individual":
            item = op["individual"]
            if item["id"] in index:
                raise ValueError(f"{item['id']} already exists")
            spec["individuals"].append(copy.deepcopy(item))
            index[item["id"]] = spec["individuals"][-1]
        elif kind == "add_link":
            subject = index.get(op["subject"])
            if subject is None:
                raise ValueError(f"Unknown subject {op['subject']}")
            targets = subject.setdefault("links", {}).setdefault(op["predicate"], [])
            if op["object"] not in targets:
                targets.append(op["object"])
        elif kind == "add_alias":
            node = index.get(op["id"])
            if node is None:
                raise ValueError(f"Unknown entity {op['id']}")
            aliases = node.setdefault("aliases", [])
            if op["alias"] not in aliases:
                aliases.append(op["alias"])
        else:
            raise ValueError(f"Unknown operation {kind}")
    return spec


def check(spec: dict) -> dict:
    """Shape checks and competency questions on a candidate spec."""
    kg = KnowledgeGraph(spec)
    violations = validate(kg)
    questions = run_competency_questions(kg)
    failed = [q["id"] for q in questions if not q["passed"]]
    return {"valid": not violations and not failed, "violations": violations, "competency_failed": failed,
            "competency_passed": len(questions) - len(failed), "competency_total": len(questions)}


def apply_proposals(spec: dict, proposals: list[dict]) -> dict:
    """Apply proposals in dependency order and bump the version once."""
    done: set[str] = set()
    pending = {p["id"]: p for p in proposals if p.get("ops")}
    out = spec
    while pending:
        ready = [p for p in pending.values() if all(r in done for r in p.get("requires", []))]
        if not ready:
            raise ValueError("Proposals depend on proposals that are not included: "
                             + ", ".join(sorted(pending)))
        for p in ready:
            out = apply_ops(out, p["ops"])
            done.add(p["id"])
            pending.pop(p["id"])
    out = copy.deepcopy(out)
    out["version"] = bump(spec["version"])
    return out


# ----------------------------------------------------------------- curator
class Curator:
    def __init__(self, kg: KnowledgeGraph, reasoner: Reasoner | None = None, catalog: dict | None = None) -> None:
        self.kg = kg
        self.reasoner = reasoner or DisabledReasoner()
        self.catalog = catalog if catalog is not None else load_catalog()

    def _catalog_gateway(self, name: str) -> dict | None:
        return next((g for g in self.catalog.get("gateways", []) if g["name"].lower() == name.lower()), None)

    def _catalog_service(self, name: str) -> dict | None:
        return next((s for s in self.catalog.get("services", [])
                     if s["name"].lower() == name.lower() or name.lower() in [a.lower() for a in s.get("aliases", [])]),
                    None)

    def propose(self, gaps: dict, *, run_id: str | None = None, findings: list[dict] | None = None) -> list[dict]:
        proposals: list[dict] = []
        gateway_props: dict[str, str] = {}
        for gap in gaps.get("gateways", []):
            p = self._gateway(gap)
            gateway_props[p["entity"]] = p["id"]
            proposals.append(p)
            # The catalogue may say existing services already serve the new gateway.
            for svc in self.catalog.get("services", []):
                sid = self.kg.by_value("Service", svc["name"])
                if sid and gap["gateway"] in svc.get("serves_gateways", []):
                    proposals.append(self._finish({
                        "kind": "add_link", "title": f"{self.kg.label(sid)} serves {gap['gateway']}",
                        "rationale": f"The service catalogue lists {gap['gateway']} among the gateways "
                                     f"{svc['name']} serves", "source": "catalog", "confidence": "high",
                        "ops": [{"op": "add_link", "subject": sid, "predicate": "serves", "object": p["entity"]}],
                        "requires": [p["id"]], "evidence": {"catalog": svc}}))
        for gap in gaps.get("services", []):
            proposals.append(self._service(gap, gateway_props))
        for gap in gaps.get("decline_codes", []):
            proposals.append(self._code(gap))
        for gap in gaps.get("banks", []):
            proposals.append(self._bank(gap))
        for f in findings or []:
            proposals.append(self._finish({
                "kind": "hypothesis_candidate", "title": f"New hypothesis? {f['candidate_hypothesis']}",
                "rationale": f"{f['value']} ({f['label'].lower()}) carries {f['share_of_loss']:.0%} of an "
                             f"unexplained loss; a hypothesis with a testable signature needs an engineer to write "
                             f"its rule", "source": "exploration", "confidence": "low", "ops": [],
                "evidence": f, "needs_engineering": True}))
        # Validate cumulatively: a proposal is checked together with what it requires.
        by_id = {p["id"]: p for p in proposals}
        for p in proposals:
            if not p["ops"]:
                p["validation"] = {"valid": False, "violations": [], "competency_failed": [],
                                   "note": "Not an ontology edit; needs a rule written by an engineer"}
                continue
            chain = [by_id[r] for r in p.get("requires", []) if r in by_id] + [p]
            try:
                p["validation"] = check(apply_proposals(self.kg.spec, chain))
            except ValueError as exc:
                p["validation"] = {"valid": False, "violations": [{"rule": "apply", "focus": p["id"],
                                                                   "message": str(exc)}], "competency_failed": []}
        for p in proposals:
            p["base_version"] = self.kg.version
            p["source_run_id"] = run_id
        metrics.incr("proposals", value=len(proposals))
        return proposals

    # ------------------------------------------------------------ builders
    def _finish(self, p: dict) -> dict:
        digest = hashlib.sha1(json.dumps(p["ops"] or p["title"], sort_keys=True).encode()).hexdigest()[:10]
        return {"id": f"prop-{digest}", "requires": [], **p}

    def _gateway(self, gap: dict) -> dict:
        name, method = gap["gateway"], gap["method"]
        gid = gateway_id(name)
        cat = self._catalog_gateway(name)
        rails = [RAILS[r] for r in (cat or {}).get("rails", [method]) if r in RAILS] or [RAILS.get(method, "rail:upi")]
        rail = RAILS.get(method, rails[0])
        suffix = gid.split(":", 1)[1]
        individual = {"id": gid, "type": "Gateway", "label": name,
                      "aliases": sorted(set((cat or {}).get("aliases", [name.lower()]))),
                      "props": {"data_value": name}, "links": {"supportsRail": rails}}
        route = {"id": f"route:{method}-{suffix}", "type": "Route", "label": f"{method.upper()} via {name}",
                 "aliases": [f"{method} via {name.lower()}"], "links": {"usesRail": [rail], "viaGateway": [gid]}}
        return self._finish({
            "kind": "add_gateway", "entity": gid, "title": f"Add {name} and its {method.upper()} route",
            "rationale": (f"{name} carries {gap['current_share_pct']:.1f}% of current starts but is not in the "
                          f"ontology, so its route cannot be localised or linked to changes"
                          + ("; the service catalogue confirms it" if cat else "")),
            "source": "catalog" if cat else "data", "confidence": "high" if cat else "medium",
            "ops": [{"op": "add_individual", "individual": individual},
                    {"op": "add_individual", "individual": route}],
            "evidence": {"data": gap, "catalog": cat}})

    def _service(self, gap: dict, gateway_props: dict[str, str]) -> dict:
        name = gap["service"]
        cat = self._catalog_service(name)
        sid = "svc:" + _slug(name)
        kind = (cat or {}).get("kind", "Service")
        links: dict[str, list[str]] = {}
        requires = []
        gateways = (cat or {}).get("serves_gateways") or ([gap["gateway"]] if gap.get("gateway") else [])
        for g in gateways:
            target = self.kg.by_value("Gateway", g) or gateway_id(g)
            links.setdefault("serves", []).append(target)
            if target in gateway_props:
                requires.append(gateway_props[target])
        rails = [RAILS[r] for r in (cat or {}).get("serves_rails", []) if r in RAILS]
        if rails:
            links["servesRail"] = rails
        individual = {"id": sid, "type": kind, "label": name[:1].upper() + name[1:],
                      "aliases": sorted({name.lower(), *[a.lower() for a in (cat or {}).get("aliases", [])]}),
                      "props": {"data_value": name.lower(), "owner": (cat or {}).get("owner", "unknown")},
                      "links": links}
        source, confidence = ("catalog", "high") if cat else ("data", "low")
        rationale = (f"Change {gap['change_id']} was deployed on '{name}', which the ontology does not know, so it "
                     f"could not be linked to any route")
        rationale += ("; the service catalogue lists what it serves" if cat else
                      "; without a catalogue entry its scope is inferred from the deployment record's gateway "
                      "field and needs an owner to confirm")
        return self._finish({"kind": "add_service", "entity": sid, "title": f"Add service '{name}'",
                             "rationale": rationale, "source": source, "confidence": confidence,
                             "ops": [{"op": "add_individual", "individual": individual}],
                             "requires": requires, "evidence": {"data": gap, "catalog": cat}})

    def classify_code(self, code: str) -> tuple[str | None, str, str, str]:
        """Return (class id, source, confidence, rationale) for an unknown decline code."""
        classes = [c.id for c in self.kg.instances("DeclineClass")]
        if self.reasoner.enabled:
            schema = {"type": "object", "properties": {
                "class_id": {"type": "string", "enum": classes},
                "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                "rationale": {"type": "string"}}, "required": ["class_id", "confidence", "rationale"],
                "additionalProperties": False}
            taxonomy = "; ".join(f"{c} = {self.kg.label(c)}: {self.kg.nodes[c].props.get('description', '')}"
                                 for c in classes)
            examples = "; ".join(f"{n.props['data_value']} -> {self.kg.objects(n.id, 'hasClass')[0]}"
                                 for n in self.kg.instances("DeclineCode") if self.kg.objects(n.id, "hasClass"))
            reply = self.reasoner.complete_json(
                "Classify a payment decline code into the decline taxonomy. Technical means the platform, gateway "
                "or bank failed; business means the bank or risk rules refused; customer means the payer stopped "
                "or failed authentication.",
                f"Code: {code}\nTaxonomy: {taxonomy}\nKnown examples: {examples}", schema, purpose="decline_code")
            if reply and reply.get("class_id") in classes:
                return reply["class_id"], "model", reply.get("confidence", "low"), str(reply.get("rationale", ""))[:300]
        for cls, words in _CODE_RULES:
            hit = next((w for w in words if w in code.upper()), None)
            if hit:
                return cls, "rule", "medium", f"The code contains '{hit}', a {self.kg.label(cls).lower()} marker"
        return None, "rule", "low", "No rule matches; a person must classify it"

    def _code(self, gap: dict) -> dict:
        code = gap["code"]
        cls, source, confidence, why = self.classify_code(code)
        individual = {"id": "code:" + code.lower(), "type": "DeclineCode", "label": code.replace("_", " ").title(),
                      "aliases": [code.lower()], "props": {"data_value": code},
                      "links": {"hasClass": [cls]} if cls else {}}
        return self._finish({
            "kind": "add_decline_code", "entity": individual["id"],
            "title": f"Map decline code {code}" + (f" to {self.kg.label(cls).lower()}" if cls else ""),
            "rationale": (f"{code} appears {gap.get('current') or 0} times in the current cohort "
                          f"({(gap.get('change_pp') or 0):+.2f} pp of starts) but has no class, so the decline mix "
                          f"cannot weigh it. {why}"),
            "source": source, "confidence": confidence,
            "ops": [{"op": "add_individual", "individual": individual}], "evidence": {"data": gap}})

    def _bank(self, gap: dict) -> dict:
        name = gap["bank"]
        individual = {"id": "bank:" + _slug(name), "type": "IssuerBank", "label": name,
                      "aliases": [name.lower()], "props": {"data_value": name}, "links": {}}
        return self._finish({
            "kind": "add_bank", "entity": individual["id"], "title": f"Add issuer bank {name}",
            "rationale": f"{name} has {gap['current_started']} current starts but is not in the ontology",
            "source": "data", "confidence": "medium",
            "ops": [{"op": "add_individual", "individual": individual}], "evidence": {"data": gap}})


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat()
