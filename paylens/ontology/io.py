"""Read and write the ontology file in its reviewable one-entry-per-line layout."""
from __future__ import annotations

import json


def _line(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def dumps(spec: dict) -> str:
    """Serialise a spec so each class, property and individual is one diffable line."""
    out = ["{"]
    keys = list(spec)
    for n, key in enumerate(keys):
        comma = "," if n < len(keys) - 1 else ""
        value = spec[key]
        if key in {"classes", "properties", "context", "calibration"} and isinstance(value, dict):
            out.append(f"  {_line(key)}: {{")
            items = list(value.items())
            for i, (k, v) in enumerate(items):
                out.append(f"    {_line(k)}: {_line(v)}{',' if i < len(items) - 1 else ''}")
            out.append(f"  }}{comma}")
        elif key == "individuals":
            out.append(f"  {_line(key)}: [")
            for i, item in enumerate(value):
                out.append(f"    {_line(item)}{',' if i < len(value) - 1 else ''}")
            out.append(f"  ]{comma}")
        else:
            out.append(f"  {_line(key)}: {_line(value)}{comma}")
    out.append("}")
    return "\n".join(out) + "\n"
