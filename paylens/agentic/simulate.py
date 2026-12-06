"""Parametric incident simulator for backtesting and the agentic demos.

The public fixtures (``paylens.replay.demo``) are five fixed stories. A
diagnosis tuned on five stories can be overfit, so this module generates
families of incidents with a seed: which gateway or bank is hit, how hard,
when, what the baseline rates are, and which decoy changes land nearby all
vary. Every case carries its answer key, so the backtest can measure
accuracy, false alarms and change linking across many variations.

Kinds:

* ``gateway``  one gateway regresses after a gateway-adapter change
* ``mix``      routing moves traffic to a weaker gateway; no gateway worsens
* ``delay``    confirmations arrive after the SLA; payments still succeed
* ``bank``     one issuer bank fails on every gateway; a decoy gateway change
* ``business`` business declines (insufficient funds) rise; technical flat
* ``release``  a new client app version fails after a staged rollout
* ``compound`` a gateway regression and an issuer outage at the same time
* ``drift``    a gateway, service and decline code the ontology has never
               seen; only an ontology update lets the change be linked
* ``steady``   nothing injected, with an unrelated change as a decoy
"""
from __future__ import annotations

import zlib
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from threading import Lock

from sqlalchemy.orm import Session

from paylens.replay.demo import ANCHOR, BUSINESS_CODES, _payment, _pick
from paylens.storage.db import make_engine
from paylens.storage.ingest import IngestConsumer
from paylens.storage.models import Base, DataWatermark, DeploymentRecordDB

KINDS = ("gateway", "mix", "delay", "bank", "business", "release", "compound", "drift", "steady")
CAUSE = {"gateway": "hyp:gateway_regression", "mix": "hyp:mix_shift", "delay": "hyp:delayed_confirmation",
         "bank": "hyp:issuer_outage", "business": "hyp:business_decline_surge", "release": "hyp:app_release",
         "compound": "hyp:gateway_regression", "drift": "hyp:gateway_regression", "steady": None}
BANKS = (("HDFC", 0.30), ("ICICI", 0.25), ("SBI", 0.25), ("Axis", 0.12), ("Kotak", 0.08))
_DIRECTORY = TemporaryDirectory(prefix="paylens-sim-")
_LOCK = Lock()


@dataclass(frozen=True)
class Case:
    kind: str
    seed: int = 0
    hours: int = 54
    per_hour: int = 60

    @property
    def key(self) -> str:
        return f"{self.kind}-{self.seed}"


def _rng(case: Case, salt: str = "") -> Random:
    return Random(zlib.crc32(f"{case.kind}:{case.seed}:{salt}".encode()))


def _params(case: Case) -> dict:
    """Draw the incident's parameters from the case seed."""
    r = _rng(case, "params")
    severity = 0.7 + 0.6 * r.random()
    p = {
        "severity": round(severity, 3),
        "onset": ANCHOR - timedelta(hours=r.randint(8, 18), minutes=r.choice((0, 15, 30, 45))),
        "base": {"Gateway A": 0.925 + 0.02 * r.random(), "Gateway B": 0.925 + 0.02 * r.random(),
                 "Gateway C": 0.92 + 0.03 * r.random(), "Gateway D": 0.925 + 0.02 * r.random()},
        "share_b": 0.5 + 0.15 * r.random(),
        "gateway": r.choice(("Gateway A", "Gateway B", "Gateway C")),
        "upi_gateway": r.choice(("Gateway A", "Gateway B")),
        "bank": r.choice(("HDFC", "ICICI", "SBI")),
        "connector_change": r.random() < 0.5,
        "decoy_gateway": r.choice(("Gateway A", "Gateway B", "Gateway C")),
    }
    if case.kind == "compound":
        p["gateway"], p["bank"] = "Gateway B", "HDFC"
    return p


def truth(case: Case) -> dict:
    p = _params(case)
    k = case.kind
    t = {"case": case.key, "kind": k, "cause": CAUSE[k], "gateway": None, "bank": None, "version": None,
         "change_id": None, "secondary": None, "requires_curation": k == "drift",
         "onset": p["onset"].isoformat() if k != "steady" else None, "severity": p["severity"]}
    if k in {"gateway", "compound"}:
        t["gateway"], t["change_id"] = p["gateway"], f"CHG-G{case.seed:03d}"
    if k == "compound":
        t["secondary"] = {"cause": "hyp:issuer_outage", "bank": p["bank"]}
    if k == "mix":
        t["gateway"], t["change_id"] = p["upi_gateway"], f"CHG-M{case.seed:03d}"
    if k == "delay":
        t["gateway"], t["change_id"] = p["upi_gateway"], f"CHG-D{case.seed:03d}"
    if k == "bank":
        t["bank"] = p["bank"]
        if p["bank"] == "HDFC" and p["connector_change"]:
            t["change_id"] = f"CHG-I{case.seed:03d}"
    if k == "release":
        t["version"], t["change_id"] = "4.1.0", f"CHG-R{case.seed:03d}"
    if k == "drift":
        t["gateway"], t["change_id"] = "Gateway D", f"CHG-N{case.seed:03d}"
    return t


def changes(case: Case) -> list[dict]:
    p, k, s = _params(case), case.kind, case.seed
    onset = p["onset"]
    out = []
    if k in {"gateway", "compound"}:
        out.append({"change_id": f"CHG-G{s:03d}", "service": "gateway adapter", "gateway": p["gateway"],
                    "deployed_at": onset - timedelta(minutes=10), "note": "Simulated adapter rollout"})
    if k == "mix":
        out.append({"change_id": f"CHG-M{s:03d}", "service": "routing engine", "gateway": "",
                    "deployed_at": onset - timedelta(minutes=15), "note": "Simulated routing-rule update"})
    if k == "delay":
        out.append({"change_id": f"CHG-D{s:03d}", "service": "confirmation worker", "gateway": p["upi_gateway"],
                    "deployed_at": onset - timedelta(minutes=10), "note": "Simulated confirmation-worker release"})
    if k == "bank":
        out.append({"change_id": f"CHG-X{s:03d}", "service": "gateway adapter", "gateway": p["decoy_gateway"],
                    "deployed_at": onset - timedelta(minutes=20), "note": "Simulated TLS rotation (decoy)"})
        if p["bank"] == "HDFC" and p["connector_change"]:
            out.append({"change_id": f"CHG-I{s:03d}", "service": "issuer connector hdfc", "gateway": "",
                        "deployed_at": onset - timedelta(minutes=5), "note": "Simulated connector config push"})
    if k == "business":
        out.append({"change_id": f"CHG-X{s:03d}", "service": "card tokenization", "gateway": "Gateway C",
                    "deployed_at": onset - timedelta(minutes=30), "note": "Simulated unrelated change (decoy)"})
    if k == "release":
        out.append({"change_id": f"CHG-R{s:03d}", "service": "checkout app", "gateway": "",
                    "deployed_at": onset - timedelta(minutes=15), "note": "Simulated staged rollout of 4.1.0"})
    if k == "drift":
        out.append({"change_id": f"CHG-N{s:03d}", "service": "upi collect service", "gateway": "Gateway D",
                    "deployed_at": onset - timedelta(minutes=10), "note": "Simulated collect-flow release"})
    if k == "steady":
        out.append({"change_id": f"CHG-X{s:03d}", "service": "gateway adapter", "gateway": p["decoy_gateway"],
                    "deployed_at": ANCHOR - timedelta(hours=10), "note": "Simulated routine deploy (decoy)"})
    return out


def events(case: Case) -> list[dict]:
    p, k = _params(case), case.kind
    rng, side = _rng(case, "draws"), _rng(case, "side")
    start = ANCHOR - timedelta(hours=case.hours)
    sev, onset = p["severity"], p["onset"]
    out = []
    for hour in range(case.hours):
        for unit in range(case.per_hour):
            at = start + timedelta(hours=hour, seconds=int(3600 * unit / case.per_hour) + 5)
            after = at >= onset and k != "steady"
            card = rng.random() < 0.20
            route, draw, slow = rng.random(), rng.random(), rng.random()
            bank = _pick(side, BANKS)
            business_code = _pick(side, BUSINESS_CODES)
            version = "4.0.2"
            if k == "release" and after and side.random() < 0.4:
                version = "4.1.0"
            if card:
                gateway, method = "Gateway C", "card"
            else:
                method = "upi"
                weak = p["upi_gateway"]
                if k == "mix":
                    other = "Gateway B" if weak == "Gateway A" else "Gateway A"
                    share = 0.22 + (0.45 * sev if after else 0)
                    gateway = weak if route < share else other
                elif k == "drift" and route < 0.3:
                    gateway = "Gateway D"
                else:
                    gateway = "Gateway B" if route < p["share_b"] else "Gateway A"
            rate = p["base"][gateway]
            if k == "mix" and gateway == p["upi_gateway"]:
                rate = 0.74 + 0.05 * (p["base"][gateway] - 0.925) / 0.02
            code, technical = None, False
            if after and k in {"gateway", "compound"} and gateway == p["gateway"]:
                rate -= 0.25 * sev
                technical = True
            issuer_down = after and k in {"bank", "compound"} and bank == p["bank"]
            if issuer_down:
                rate -= 0.40 * sev
            if after and k == "business":
                rate -= 0.06 * sev
            if k == "release" and version == "4.1.0":
                rate -= 0.25 * sev
            if after and k == "drift" and gateway == "Gateway D":
                rate -= 0.28 * sev
            state = "success" if draw < rate else "fail"
            if state == "fail":
                lost = draw < p["base"][gateway]  # would have succeeded without the incident
                if issuer_down and lost:
                    code = "ISSUER_UNAVAILABLE"
                elif technical and lost:
                    code = "GATEWAY_TIMEOUT"
                elif k == "release" and version == "4.1.0" and lost:
                    code = "CLIENT_SDK_ERROR"
                elif k == "drift" and gateway == "Gateway D" and after and lost:
                    code = "UPI_COLLECT_EXPIRED"
                elif k == "business" and after and lost:
                    code = "INSUFFICIENT_FUNDS"
                else:
                    code = business_code
            delay = 7200 if k == "delay" and after and gateway == p["upi_gateway"] and slow < 0.55 * sev else 30
            key = f"{case.key}-{hour * case.per_hour + unit}"
            for event in _payment(key, at, gateway, method, state, delay, bank=bank, error_code=code):
                event["app_version"] = version
                out.append(event)
    return out


@lru_cache(maxsize=48)
def _build(case: Case):
    engine = make_engine(f"sqlite:///{Path(_DIRECTORY.name) / (case.key + f'-{case.hours}-{case.per_hour}.db')}")
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        IngestConsumer(None, session).process_records(events(case), [])
        session.add_all(DeploymentRecordDB(**c) for c in changes(case))
        session.add_all(DataWatermark(stream=s, complete_through=ANCHOR) for s in ("payments", "assignments"))
    return engine


def case_engine(case: Case):
    with _LOCK:
        return _build(case)


def suite(seeds: int = 3, kinds: tuple[str, ...] = KINDS, hours: int = 54, per_hour: int = 60) -> list[Case]:
    return [Case(kind, seed, hours, per_hour) for kind in kinds for seed in range(seeds)]


def describe(case: Case) -> dict:
    t = truth(case)
    return {**asdict(case), **t, "changes": [{**c, "deployed_at": c["deployed_at"].isoformat()}
                                             for c in changes(case)]}


def anchor() -> datetime:
    return ANCHOR
