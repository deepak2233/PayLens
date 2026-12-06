"""SHACL-style constraint checks for the ontology.

The checks run in CI and on demand from the API. They keep the reference
graph consistent before the investigator relies on it.
"""
from __future__ import annotations

from collections import Counter, defaultdict

from paylens.ontology.graph import KnowledgeGraph


def validate(kg: KnowledgeGraph) -> list[dict]:
    violations: list[dict] = []

    def fail(rule: str, focus: str, message: str) -> None:
        violations.append({"rule": rule, "focus": focus, "message": message})

    for cls, spec in kg.classes.items():
        parent = spec.get("parent")
        if parent and parent not in kg.classes:
            fail("class-parent", cls, f"unknown parent class {parent}")
        if len(kg.ancestors(cls)) > 12:
            fail("class-cycle", cls, "subclass chain is cyclic or too deep")

    ids = Counter(item["id"] for item in kg.spec["individuals"])
    for node_id, count in ids.items():
        if count > 1:
            fail("unique-id", node_id, "identifier is declared more than once")

    for node in kg.nodes.values():
        if node.type not in kg.classes:
            fail("known-class", node.id, f"unknown class {node.type}")
            continue
        for cls in kg.ancestors(node.type):
            for prop in kg.classes[cls].get("required", ()):
                if node.props.get(prop) in (None, ""):
                    fail("required-property", node.id, f"{cls} requires '{prop}'")

    counts: dict[tuple[str, str], int] = defaultdict(int)
    for s, p, o in kg.edges:
        spec = kg.properties.get(p)
        if spec is None:
            fail("known-property", s, f"unknown property {p}")
            continue
        if o not in kg.nodes:
            fail("dangling-edge", s, f"{p} points to unknown node {o}")
            continue
        if not kg.is_a(s, spec["domain"]):
            fail("domain", s, f"{p} expects subject of class {spec['domain']}, got {kg.nodes[s].type}")
        if not kg.is_a(o, spec["range"]):
            fail("range", s, f"{p} expects object of class {spec['range']}, got {kg.nodes[o].type}")
        counts[s, p] += 1

    for prop, spec in kg.properties.items():
        for node in kg.instances(spec["domain"]):
            n = counts.get((node.id, prop), 0)
            if n < spec.get("min", 0):
                fail("min-count", node.id, f"{prop} needs at least {spec['min']} value(s), has {n}")
            if "max" in spec and n > spec["max"]:
                fail("max-count", node.id, f"{prop} allows at most {spec['max']} value(s), has {n}")

    aliases: dict[tuple[str, str], list[str]] = defaultdict(list)
    for node in kg.nodes.values():
        if node.type == "Intent":
            continue
        for alias in node.aliases:
            aliases[node.type, alias].append(node.id)
    for (cls, alias), owners in aliases.items():
        if len(owners) > 1:
            fail("ambiguous-alias", owners[0], f"alias '{alias}' names several {cls} entities: {owners}")
    return violations
