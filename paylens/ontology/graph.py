"""In-memory knowledge graph over the PayLens ontology.

The ontology file is the single source of truth for payment topology,
decline taxonomy, metrics, hypotheses, tools and runbooks. This module
loads it, applies RDFS-style subclass reasoning and answers the graph
questions the investigator needs: entity resolution, route scope of a
change, decline classification and explanation paths.

The graph holds reference knowledge only. Payment facts stay in the
governed SQL store, and every number still comes from approved templates.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

SOURCE = Path(__file__).parent / "data" / "paylens.ontology.json"


@dataclass(frozen=True)
class Node:
    id: str
    type: str
    label: str
    aliases: tuple[str, ...] = ()
    props: dict = field(default_factory=dict, hash=False, compare=False)


class KnowledgeGraph:
    def __init__(self, spec: dict) -> None:
        self.spec = spec
        self.version = spec["version"]
        self.classes: dict[str, dict] = spec["classes"]
        self.properties: dict[str, dict] = spec["properties"]
        self.nodes: dict[str, Node] = {}
        self.edges: list[tuple[str, str, str]] = []
        self._out: dict[tuple[str, str], list[str]] = defaultdict(list)
        self._in: dict[tuple[str, str], list[str]] = defaultdict(list)
        for item in spec["individuals"]:
            node = Node(item["id"], item["type"], item["label"],
                        tuple(a.lower() for a in item.get("aliases", ())), dict(item.get("props", {})))
            self.nodes[node.id] = node
        for item in spec["individuals"]:
            for predicate, targets in item.get("links", {}).items():
                for target in targets:
                    self.edges.append((item["id"], predicate, target))
                    self._out[item["id"], predicate].append(target)
                    self._in[target, predicate].append(item["id"])
        self._by_value: dict[tuple[str, str], str] = {}
        for node in self.nodes.values():
            value = node.props.get("data_value")
            if value is not None:
                for cls in self.ancestors(node.type):
                    self._by_value[cls, str(value).lower()] = node.id

    # ------------------------------------------------------------ reasoning
    def ancestors(self, cls: str) -> list[str]:
        """The class and its superclasses (rdfs:subClassOf closure)."""
        chain, seen = [], set()
        while cls and cls not in seen:
            seen.add(cls)
            chain.append(cls)
            cls = self.classes.get(cls, {}).get("parent")
        return chain

    def is_a(self, node_id: str, cls: str) -> bool:
        node = self.nodes.get(node_id)
        return node is not None and cls in self.ancestors(node.type)

    def instances(self, cls: str) -> list[Node]:
        return [n for n in self.nodes.values() if cls in self.ancestors(n.type)]

    def objects(self, subject: str, predicate: str) -> list[str]:
        return list(self._out.get((subject, predicate), ()))

    def subjects(self, predicate: str, obj: str) -> list[str]:
        return list(self._in.get((obj, predicate), ()))

    def by_value(self, cls: str, value: str | None) -> str | None:
        if value is None:
            return None
        return self._by_value.get((cls, str(value).lower()))

    def label(self, node_id: str) -> str:
        node = self.nodes.get(node_id)
        return node.label if node else node_id

    def value(self, node_id: str) -> str | None:
        node = self.nodes.get(node_id)
        return None if node is None else node.props.get("data_value")

    # --------------------------------------------------------- domain queries
    def routes(self, *, gateway: str | None = None, rail: str | None = None,
               bank: str | None = None) -> list[str]:
        """Routes filtered by gateway, rail or the rails an issuer bank issues on."""
        result = []
        bank_rails = set(self.objects(bank, "issuesOn")) if bank else None
        for route in self.instances("Route"):
            r_gateway = self.objects(route.id, "viaGateway")
            r_rail = self.objects(route.id, "usesRail")
            if gateway and gateway not in r_gateway:
                continue
            if rail and rail not in r_rail:
                continue
            if bank_rails is not None and not bank_rails.intersection(r_rail):
                continue
            result.append(route.id)
        return sorted(result)

    def route_for(self, method: str, gateway: str) -> str | None:
        rail, gw = self.by_value("PaymentRail", method), self.by_value("Gateway", gateway)
        matches = self.routes(gateway=gw, rail=rail) if rail and gw else []
        return matches[0] if matches else None

    def decline_class(self, code: str | None) -> str | None:
        code_id = self.by_value("DeclineCode", code)
        classes = self.objects(code_id, "hasClass") if code_id else []
        return classes[0] if classes else None

    def change_scope(self, service_value: str, gateway_value: str | None = None) -> dict:
        """Which gateways, banks, rails and routes a change to a service can reach.

        Follows Change -> Service -> serves/servesRail/servesBank -> Route. A
        deployment record that names a gateway narrows the service's scope
        to that gateway, the way one adapter build targets one gateway.
        """
        service = self.by_value("Service", service_value)
        if service is None:
            return {"service": None, "mapped": False, "gateways": [], "rails": [], "banks": [],
                    "routes": [], "routing": False, "path": []}
        gateways = set(self.objects(service, "serves"))
        named = self.by_value("Gateway", gateway_value)
        if named:
            gateways = gateways & {named} if gateways else {named}
        rails = set(self.objects(service, "servesRail"))
        banks = set(self.objects(service, "servesBank"))
        routes = set()
        for gw in gateways:
            routes.update(self.routes(gateway=gw))
        routing = self.is_a(service, "RoutingService")
        if routing or (rails and not gateways):
            for rail in rails:
                routes.update(self.routes(rail=rail))
        for bank in banks:
            routes.update(self.routes(bank=bank))
        path = [(service, "serves", g) for g in sorted(gateways)]
        path += [(service, "servesRail", r) for r in sorted(rails)]
        path += [(service, "servesBank", b) for b in sorted(banks)]
        return {"service": service, "mapped": True, "gateways": sorted(gateways), "rails": sorted(rails),
                "banks": sorted(banks), "routes": sorted(routes), "routing": routing, "path": path}

    def explain_path(self, start: str, goal: str, max_depth: int = 4) -> list[tuple[str, str, str]]:
        """Shortest undirected path between two nodes, as triples."""
        if start == goal:
            return []
        adjacency = defaultdict(list)
        for s, p, o in self.edges:
            adjacency[s].append((s, p, o, o))
            adjacency[o].append((s, p, o, s))
        queue, parents = deque([(start, 0)]), {start: None}
        while queue:
            current, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for s, p, o, nxt in adjacency[current]:
                if nxt in parents:
                    continue
                parents[nxt] = (current, (s, p, o))
                if nxt == goal:
                    path, node = [], goal
                    while parents[node]:
                        prev, triple = parents[node]
                        path.append(triple)
                        node = prev
                    return path[::-1]
                queue.append((nxt, depth + 1))
        return []

    # ------------------------------------------------------- language layer
    def resolve(self, text: str, classes: tuple[str, ...] | None = None) -> list[dict]:
        """Map free text to canonical entities through labels and aliases.

        Longest phrases win and claim their span, so "gateway b" resolves to
        Gateway B rather than to the generic word "gateway".
        """
        lowered = " " + re.sub(r"[^a-z0-9/\- ]", " ", text.lower()) + " "
        candidates = []
        for node in self.nodes.values():
            if node.type == "Intent" or (classes and not any(self.is_a(node.id, c) for c in classes)):
                continue
            for phrase in {node.label.lower(), *node.aliases}:
                for match in re.finditer(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", lowered):
                    candidates.append((len(phrase), match.start(), match.end(), node, phrase))
        taken, found = [], {}
        for length, start, end, node, phrase in sorted(candidates, key=lambda c: (-c[0], c[1])):
            if any(start < e and s < end for s, e in taken):
                continue
            taken.append((start, end))
            found.setdefault(node.id, {"id": node.id, "type": node.type, "label": node.label, "matched": phrase})
        return sorted(found.values(), key=lambda item: lowered.find(item["matched"]))

    FUZZY_CLASSES = ("PaymentRail", "Gateway", "IssuerBank", "Route", "Service", "Experiment", "Metric")

    def resolve_fuzzy(self, text: str, cutoff: float = 0.85) -> list[dict]:
        """Typo-tolerant matching for names the exact pass missed ("hdcf", "gatway b").

        Words already matched exactly are left alone. A window of one to three
        words matches a label or alias with the same first letter when it is
        one adjacent swap, insertion, deletion or substitution away, or close
        by sequence ratio; the best match claims its words.
        """
        from difflib import SequenceMatcher

        words = re.sub(r"[^a-z0-9\- ]", " ", text.lower()).split()
        taken: set[int] = set()
        for entity in self.resolve(text):
            parts = entity["matched"].split()
            for i in range(len(words) - len(parts) + 1):
                if words[i:i + len(parts)] == parts:
                    taken.update(range(i, i + len(parts)))
        phrases = [(phrase, node) for node in self.nodes.values()
                   if any(self.is_a(node.id, c) for c in self.FUZZY_CLASSES)
                   for phrase in {node.label.lower(), *node.aliases} if len(phrase) >= 4]
        found: dict[str, dict] = {}
        for size in (3, 2, 1):
            for i in range(len(words) - size + 1):
                span = set(range(i, i + size))
                window = " ".join(words[i:i + size])
                if span & taken or len(window) < 4:
                    continue
                best = None
                for phrase, node in phrases:
                    if phrase[0] != window[0] or abs(len(phrase) - len(window)) > 2 or phrase == window:
                        continue
                    close = _edit_distance(window, phrase) <= 1
                    ratio = SequenceMatcher(None, window, phrase).ratio()
                    if (close or ratio >= cutoff) and (best is None or ratio > best[0]):
                        best = (ratio, node)
                if best and best[1].id not in found:
                    taken |= span
                    found[best[1].id] = {"id": best[1].id, "type": best[1].type, "label": best[1].label,
                                         "matched": window, "fuzzy": True, "score": round(best[0], 2)}
        return list(found.values())

    def intent(self, text: str) -> tuple[str, dict[str, int]]:
        lowered = " " + text.lower() + " "
        scores = {}
        for node in self.instances("Intent"):
            scores[node.id] = sum(1 for alias in node.aliases
                                  if re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", lowered))
        best = max(scores, key=lambda k: (scores[k], k == "intent:incident"))
        return (best if scores[best] else "intent:incident"), scores

    # ------------------------------------------------------------- exports
    def describe(self, node_id: str) -> dict:
        node = self.nodes[node_id]
        out = [{"predicate": p, "label": self.properties[p]["label"], "target": o, "target_label": self.label(o)}
               for s, p, o in self.edges if s == node_id]
        inc = [{"predicate": p, "label": self.properties[p]["label"], "source": s, "source_label": self.label(s)}
               for s, p, o in self.edges if o == node_id]
        return {"id": node.id, "type": node.type, "classes": self.ancestors(node.type), "label": node.label,
                "aliases": list(node.aliases), "props": node.props, "outgoing": out, "incoming": inc,
                "comment": self.classes.get(node.type, {}).get("comment")}

    def to_dict(self) -> dict:
        return {
            "name": self.spec["name"], "version": self.version,
            "classes": [{"id": c, "parent": v.get("parent"), "label": v["label"], "comment": v.get("comment"),
                         "instances": sum(1 for n in self.nodes.values() if n.type == c)}
                        for c, v in self.classes.items()],
            "properties": [{"id": p, **v} for p, v in self.properties.items()],
            "nodes": [{"id": n.id, "type": n.type, "label": n.label, "aliases": list(n.aliases),
                       "props": n.props, "classes": self.ancestors(n.type)} for n in self.nodes.values()],
            "edges": [{"source": s, "predicate": p, "target": o} for s, p, o in self.edges],
        }

    def to_jsonld(self) -> dict:
        ns = self.spec["namespace"]
        context = {**self.spec["context"], "@vocab": ns, "label": "rdfs:label", "subClassOf": {"@id": "rdfs:subClassOf",
                   "@type": "@id"}, "altLabel": "skos:altLabel"}
        for prop in self.properties:
            context[prop] = {"@id": f"pl:{prop}", "@type": "@id"}
        graph = [{"@id": f"pl:{c}", "@type": "rdfs:Class", "label": v["label"],
                  **({"subClassOf": f"pl:{v['parent']}"} if v.get("parent") else {})}
                 for c, v in self.classes.items()]
        graph += [{"@id": f"pl:{p}", "@type": "rdf:Property", "label": v["label"],
                   "rdfs:domain": {"@id": f"pl:{v['domain']}"}, "rdfs:range": {"@id": f"pl:{v['range']}"}}
                  for p, v in self.properties.items()]
        for node in self.nodes.values():
            entry = {"@id": f"pl:{node.id}", "@type": f"pl:{node.type}", "label": node.label}
            if node.aliases:
                entry["altLabel"] = list(node.aliases)
            entry.update({k: v for k, v in node.props.items()})
            for predicate in self.properties:
                targets = self.objects(node.id, predicate)
                if targets:
                    entry[predicate] = [f"pl:{t}" for t in targets]
            graph.append(entry)
        context["rdf"] = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
        return {"@context": context, "@graph": graph}


def _edit_distance(a: str, b: str) -> int:
    """Optimal string alignment distance: edits plus adjacent swaps."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


@cache
def load_graph(path: Path = SOURCE) -> KnowledgeGraph:
    return KnowledgeGraph(json.loads(path.read_text(encoding="utf-8")))
