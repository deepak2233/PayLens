"""In-process counters and latency summaries for the agentic layer.

Exposed at ``/api/v2/agent/metrics`` in Prometheus text format so a
production deployment can scrape run counts, verdict mix, LLM fallbacks and
latency without extra dependencies. Per-process only: aggregate across
replicas in the scraper.
"""
from __future__ import annotations

from collections import defaultdict
from threading import Lock

_LOCK = Lock()
_COUNTERS: dict[tuple[str, str], int] = defaultdict(int)
_LATENCY: dict[str, list[float]] = defaultdict(list)
_MAX_SAMPLES = 500


def incr(name: str, label: str = "", value: int = 1) -> None:
    with _LOCK:
        _COUNTERS[name, label] += value


def observe(name: str, millis: float) -> None:
    with _LOCK:
        samples = _LATENCY[name]
        samples.append(millis)
        if len(samples) > _MAX_SAMPLES:
            del samples[: len(samples) - _MAX_SAMPLES]


def snapshot() -> dict:
    with _LOCK:
        counters = [{"name": n, "label": label, "value": v} for (n, label), v in sorted(_COUNTERS.items())]
        latency = {}
        for name, samples in _LATENCY.items():
            ordered = sorted(samples)
            latency[name] = {"count": len(ordered), "p50_ms": ordered[len(ordered) // 2],
                             "p95_ms": ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]} if ordered else {}
    return {"counters": counters, "latency": latency}


def prometheus() -> str:
    snap = snapshot()
    lines = []
    for c in snap["counters"]:
        label = f'{{label="{c["label"]}"}}' if c["label"] else ""
        lines.append(f"paylens_agent_{c['name']}_total{label} {c['value']}")
    for name, s in snap["latency"].items():
        if s:
            lines.append(f'paylens_agent_{name}_ms{{quantile="0.5"}} {s["p50_ms"]:.1f}')
            lines.append(f'paylens_agent_{name}_ms{{quantile="0.95"}} {s["p95_ms"]:.1f}')
    return "\n".join(lines) + "\n"
