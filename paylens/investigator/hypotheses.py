"""Score ontology hypotheses against tool evidence.

Every hypothesis in the ontology carries a discriminating signature. The
rules below test that signature against tool outputs and return a status,
a score and human-readable reasons that cite the steps they used. The
rules are deterministic, so the same evidence always gives the same
diagnosis and the evaluation harness can hold them to account.
"""
from __future__ import annotations

from paylens.ontology.graph import KnowledgeGraph

# Defaults for the rule thresholds. The ontology's ``calibration`` block
# overrides them, and the backtest harness can sweep them, so thresholds
# are governed data rather than constants buried in code.
DEFAULTS = {
    "material_drop_pp": 2.0, "material_z": -1.96, "mix_share": 0.5, "gateway_concentration": 0.7,
    "bank_drop_pp": 10.0, "bank_min_starts": 15, "other_banks_flat_pp": 4.0, "hidden_delay_pp": 3.0,
    "no_terminal_rise_pp": 2.0, "business_rise_pp": 1.0, "technical_flat_pp": 0.5, "release_drop_pp": 10.0,
    "release_min_starts": 30, "residual_drop_pp": 2.0, "route_drop_pp": 5.0, "route_z": -2.5,
    "route_min_starts": 100,
}
MATERIAL_DROP_PP = DEFAULTS["material_drop_pp"]
MATERIAL_Z = DEFAULTS["material_z"]
BANK_DROP_PP = DEFAULTS["bank_drop_pp"]
BANK_MIN_STARTS = DEFAULTS["bank_min_starts"]
# Steps each hypothesis needs before it can be decided; until then it is pending.
REQUIRES = {
    "hyp:delayed_confirmation": ("cohort_compare", "timing_profile"),
    "hyp:mix_shift": ("cohort_compare", "decompose"),
    "hyp:issuer_outage": ("drill_down:bank", "decline_mix"),
    "hyp:gateway_regression": ("decompose", "drill_down:bank", "decline_mix"),
    "hyp:business_decline_surge": ("decompose", "decline_mix"),
    "hyp:app_release": ("drill_down:app_version",),
}


def calibration(kg: KnowledgeGraph | None = None, overrides: dict | None = None) -> dict:
    return {**DEFAULTS, **((kg.spec.get("calibration") or {}) if kg else {}), **(overrides or {})}


def _fmt(value: float | None, unit: str = " pp", digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:+.{digits}f}{unit}"


def materiality(cohort: dict, cal: dict | None = None) -> tuple[bool, str]:
    cal = cal or DEFAULTS
    delta, z = cohort["delta_pp"], cohort["z"]
    if delta is None:
        return False, "One of the cohorts has no eligible starts"
    drop, zmax = cal["material_drop_pp"], cal["material_z"]
    if delta <= -drop and z is not None and z <= zmax:
        return True, f"Success within SLA changed {_fmt(delta)} (z = {z:.2f}), past the material threshold"
    # A large drop on one route can be averaged away overall; test routes too.
    local = [r for r in cohort.get("routes", []) if r["z"] is not None and r["delta_pp"] is not None
             and min(r["baseline_started"], r["current_started"]) >= cal["route_min_starts"]
             and r["delta_pp"] <= -cal["route_drop_pp"] and r["z"] <= cal["route_z"]]
    if local:
        r = local[0]
        return True, (f"Success within SLA changed {_fmt(delta)} overall (z = {z:.2f}), but {r['method'].upper()} via "
                      f"{r['gateway']} changed {_fmt(r['delta_pp'])} (z = {r['z']:.2f}): material at route level")
    return False, (f"Success within SLA changed {_fmt(delta)} (z = {z:.2f}); a material drop needs "
                   f"at least -{drop} pp and z <= {zmax}")


def bank_profile(drill: dict, cal: dict | None = None, exclude_gateways: tuple = ()) -> dict:
    """Is the loss concentrated in one issuer bank, across several gateways?

    ``exclude_gateways`` re-runs the test on the residual traffic once a
    gateway has been explained, which is how a second cause is found.
    """
    cal = cal or DEFAULTS
    if exclude_gateways:
        drill = _without_gateways(drill, exclude_gateways)
    eligible = [v for v in drill["values"] if v["delta_pp"] is not None and v["current_started"] >= 30]
    if not eligible:
        return {"worst": None}
    worst = min(eligible, key=lambda v: v["delta_pp"])
    others = [v for v in eligible if v["value"] != worst["value"]]
    nb = sum(v["baseline_started"] for v in others)
    nc = sum(v["current_started"] for v in others)
    sb = sum(v["baseline_pct"] * v["baseline_started"] / 100 for v in others)
    sc = sum(v["current_pct"] * v["current_started"] / 100 for v in others)
    others_delta = (100 * sc / nc - 100 * sb / nb) if nb and nc else None
    # Broad means every gateway that carries the bank loses at least half of the
    # bank's overall drop, so a partly-elapsed outage still counts as broad.
    bar = max(5.0, 0.5 * abs(worst["delta_pp"]))
    spread = sorted({c["gateway"] for c in drill["cells"]
                     if c["value"] == worst["value"] and c["delta_pp"] is not None
                     and min(c["baseline_started"], c["current_started"]) >= cal["bank_min_starts"]
                     and c["delta_pp"] <= -bar})
    return {"worst": worst["value"], "entity": worst["entity"], "worst_delta_pp": worst["delta_pp"],
            "others_delta_pp": others_delta, "gateways_affected": spread}


def _rate(started: int, successes: float):
    return 100 * successes / started if started else None


def _without_gateways(drill: dict, gateways: tuple) -> dict:
    """Rebuild per-value totals from the gateway × value cells, leaving some gateways out."""
    cells = [c for c in drill["cells"] if c["gateway"] not in gateways]
    totals: dict[str, list] = {}
    for c in cells:
        t = totals.setdefault(c["value"], [0, 0.0, 0, 0.0])
        t[0] += c["baseline_started"]
        t[1] += (c["baseline_pct"] or 0) * c["baseline_started"] / 100
        t[2] += c["current_started"]
        t[3] += (c["current_pct"] or 0) * c["current_started"] / 100
    values = []
    for value, (nb, sb, nc, sc) in totals.items():
        rb, rc = _rate(nb, sb), _rate(nc, sc)
        values.append({"value": value, "entity": next((v.get("entity") for v in drill["values"]
                                                        if v["value"] == value), None),
                       "baseline_started": nb, "current_started": nc, "baseline_pct": rb, "current_pct": rc,
                       "delta_pp": (rc - rb) if rb is not None and rc is not None else None})
    return {**drill, "cells": cells, "values": sorted(values, key=lambda v: v["delta_pp"] or 0)}


def residual(drill: dict, *, gateways: tuple = (), values: tuple = ()) -> dict:
    """Success change on the traffic left after removing explained gateways or values."""
    nb = nc = 0
    sb = sc = 0.0
    for c in drill["cells"]:
        if c["gateway"] in gateways or c["value"] in values:
            continue
        nb += c["baseline_started"]
        nc += c["current_started"]
        sb += (c["baseline_pct"] or 0) * c["baseline_started"] / 100
        sc += (c["current_pct"] or 0) * c["current_started"] / 100
    rb, rc = _rate(nb, sb), _rate(nc, sc)
    z = None
    if nb and nc:
        pooled = (sb + sc) / (nb + nc)
        se = (pooled * (1 - pooled) * (1 / nb + 1 / nc)) ** 0.5
        z = ((sc / nc) - (sb / nb)) / se if se else None
    return {"baseline_started": nb, "current_started": nc, "baseline_pct": rb, "current_pct": rc,
            "delta_pp": (rc - rb) if rb is not None and rc is not None else None, "z": z}


def gateway_profile(drill: dict, cal: dict | None = None, exclude_values: tuple = ()) -> dict:
    """Which gateway is worst on the traffic left after removing explained values (e.g. one bank)?"""
    cal = cal or DEFAULTS
    by_gw: dict[str, list] = {}
    for c in drill["cells"]:
        if c["value"] in exclude_values:
            continue
        g = by_gw.setdefault(c["gateway"], [0, 0.0, 0, 0.0, 0, 0])
        g[0] += c["baseline_started"]
        g[1] += (c["baseline_pct"] or 0) * c["baseline_started"] / 100
        g[2] += c["current_started"]
        g[3] += (c["current_pct"] or 0) * c["current_started"] / 100
        if c["delta_pp"] is not None and min(c["baseline_started"], c["current_started"]) >= cal["bank_min_starts"]:
            g[5] += 1
            g[4] += c["delta_pp"] <= -5
    rows = []
    for gw, (nb, sb, nc, sc, hit, cells) in by_gw.items():
        rb, rc = _rate(nb, sb), _rate(nc, sc)
        rows.append({"gateway": gw, "delta_pp": (rc - rb) if rb is not None and rc is not None else None,
                     "banks_hit": hit, "banks": cells})
    rows.sort(key=lambda r: r["delta_pp"] if r["delta_pp"] is not None else 0)
    return {"gateways": rows, "worst": rows[0] if rows else None}


def localised_route(cohort: dict, cal: dict | None = None) -> dict | None:
    """The one route that dropped significantly while every other route stayed flat, if any."""
    cal = cal or DEFAULTS
    routes = [r for r in cohort.get("routes", []) if r["delta_pp"] is not None and r["z"] is not None
              and min(r["baseline_started"], r["current_started"]) >= cal["route_min_starts"]]
    if not routes:
        return None
    worst = min(routes, key=lambda r: r["z"])
    others = [r for r in routes if r is not worst]
    if (worst["delta_pp"] <= -cal["route_drop_pp"] and worst["z"] <= cal["route_z"]
            and all(r["delta_pp"] > -cal["other_banks_flat_pp"] for r in others)):
        return worst
    return None


def banks_hit_in_gateway(drill: dict, gateway: str | None, cal: dict | None = None) -> tuple[int, int]:
    cal = cal or DEFAULTS
    cells = [c for c in drill["cells"] if c["gateway"] == gateway and c["delta_pp"] is not None
             and min(c["baseline_started"], c["current_started"]) >= cal["bank_min_starts"]]
    return sum(1 for c in cells if c["delta_pp"] <= -5), len(cells)


def release_profile(drill: dict, baseline_pct: float, cal: dict | None = None) -> dict:
    """Compare each app version's current rate with the all-version baseline.

    A new version has no baseline of its own, so it is judged against the
    rate every version achieved before.
    """
    cal = cal or DEFAULTS
    rows = [{"value": v["value"], "current_started": v["current_started"], "current_pct": v["current_pct"],
             "vs_baseline_pp": (v["current_pct"] - baseline_pct) if v["current_pct"] is not None else None,
             "new": not v["baseline_started"]}
            for v in drill["values"] if v["current_started"] >= cal["release_min_starts"]]
    rows.sort(key=lambda r: r["vs_baseline_pp"] if r["vs_baseline_pp"] is not None else 0)
    return {"versions": rows, "worst": rows[0] if rows else None, "others": rows[1:]}


def score(kg: KnowledgeGraph, steps: dict[str, dict], material: bool, cal: dict | None = None) -> list[dict]:
    """Return every ontology hypothesis with status, score, reasons and evidence steps.

    A hypothesis whose required steps have not run yet is ``pending``, so an
    agent can score after every step and decide what to run next.
    """
    cal = cal or calibration(kg)
    out = {h.id: {"id": h.id, "label": h.label, "signature": h.props["signature"], "prior": h.props.get("prior"),
                  "tested_by": kg.objects(h.id, "testedBy"), "localised_by": kg.objects(h.id, "localisedBy"),
                  "status": "not_required" if not material else "refuted", "score": 0.0, "reasons": [],
                  "evidence_steps": []} for h in kg.instances("Hypothesis")}
    if not material:
        for item in out.values():
            item["reasons"].append("No material degradation, so no cause needs explaining")
        return sorted(out.values(), key=lambda h: h["label"])

    cohort = steps["cohort_compare"]["output"]
    dec = steps["decompose"]["output"] if "decompose" in steps else None
    timing = steps["timing_profile"]["output"] if "timing_profile" in steps else None
    bank = steps.get("drill_down:bank")
    app = steps.get("drill_down:app_version")
    decline = steps["decline_mix"]["output"] if "decline_mix" in steps else None
    delta = cohort["delta_pp"]
    for hid, item in out.items():
        missing = [r for r in REQUIRES.get(hid, ()) if r not in steps]
        if missing:
            item["status"] = "pending"
            item["reasons"].append("Waiting for " + ", ".join(missing))
            item["missing"] = missing

    def cite(item, *names):
        item["evidence_steps"] = sorted({steps[n]["index"] for n in names if n in steps})

    def ready(hid: str) -> bool:
        return out[hid]["status"] != "pending"

    delay_supported = False
    h = out["hyp:delayed_confirmation"]
    if ready(h["id"]):
        _delay(h, timing, delta, cal, cite)
        delay_supported = h["status"] == "supported"

    h = out["hyp:mix_shift"]
    if ready(h["id"]):
        _mix(kg, h, dec, delta, cal, cite)

    h = out["hyp:issuer_outage"]
    if ready(h["id"]):
        _issuer(h, bank, decline, cal, cite)

    h = out["hyp:gateway_regression"]
    if ready(h["id"]):
        _gateway(h, dec, bank, decline, cal, cite, delay_supported, out["hyp:issuer_outage"]["status"] == "supported",
                 localised_route(cohort, cal))

    h = out["hyp:business_decline_surge"]
    if ready(h["id"]):
        _business(h, dec, decline, delta, cal, cite, out["hyp:mix_shift"]["status"] == "supported",
                  localised_route(cohort, cal))

    h = out["hyp:app_release"]
    if ready(h["id"]):
        _release(h, app, cohort, cal, cite)

    order = {"supported": 0, "explained": 1, "pending": 2, "refuted": 3, "untestable": 4, "not_required": 5}
    return sorted(out.values(), key=lambda item: (order[item["status"]], -item["score"], item["label"]))


def _delay(h, timing, delta, cal, cite):
    """Delayed confirmations: SLA falls, settled-only does not, unresolved outcomes rise."""
    cite(h, "cohort_compare", "timing_profile")
    hidden, pending = timing["hidden_by_settled_only_pp"], timing["no_terminal_change_pp"]
    h["reasons"].append(f"Settled-only success changed {_fmt(timing['settled_only_delta_pp'])} while success within "
                        f"SLA changed {_fmt(delta)}, so {_fmt(hidden)} of the loss is invisible to settled-only")
    h["reasons"].append(f"Starts with no terminal inside the SLA moved {_fmt(pending)}; "
                        f"{timing['late_terminals_current']} terminals arrived after the SLA")
    if hidden >= cal["hidden_delay_pp"] and pending >= cal["no_terminal_rise_pp"]:
        h["status"], h["score"] = "supported", min(1.0, 0.55 + hidden / abs(delta) * 0.45)


def _mix(kg, h, dec, delta, cal, cite):
    """Routing-mix shift: the mix term dominates and within-route change is small."""
    cite(h, "cohort_compare", "decompose")
    mix, within = dec["mix_pp"], dec["within_pp"]
    h["reasons"].append(f"Mix contributes {_fmt(mix)} and within-route performance {_fmt(within)} "
                        f"of the {_fmt(delta)} change")
    movers = sorted(dec["routes"], key=lambda r: r["mix_pp"])[:1]
    if movers:
        r = movers[0]
        h["reasons"].append(f"{kg.label(r['route']) if r['route'] else r['gateway']} share moved "
                            f"{r['baseline_share_pct']:.1f}% → {r['current_share_pct']:.1f}% at "
                            f"{r['current_pct']:.1f}% success")
    if mix <= -1.0 and abs(mix) >= cal["mix_share"] * abs(delta) and abs(within) < abs(mix):
        h["status"], h["score"] = "supported", min(1.0, abs(mix) / abs(delta))


def _issuer(h, bank, decline, cal, cite):
    """Issuer bank outage: one bank drops on several gateways while others stay flat."""
    cite(h, "drill_down:bank", "decline_mix")
    profile = bank_profile(bank["output"], cal) if bank else {"worst": None}
    if profile["worst"] is None:
        h["status"], h["reasons"] = "untestable", ["No issuer-bank values were observed in this store"]
    else:
        h["reasons"].append(f"Worst bank {profile['worst']} changed {_fmt(profile['worst_delta_pp'])}; "
                            f"other banks together {_fmt(profile['others_delta_pp'])}")
        h["reasons"].append(f"{profile['worst']} dropped at least half of its {abs(profile['worst_delta_pp']):.1f} pp "
                            f"loss on "
                            f"{len(profile['gateways_affected'])} gateway(s): "
                            f"{', '.join(profile['gateways_affected']) or 'none'}")
        issuer_code = next((c for c in decline["codes"] if c["code"] == "ISSUER_UNAVAILABLE"), None)
        if issuer_code:
            h["reasons"].append(f"Issuer-unavailable declines moved {_fmt(issuer_code['change_pp'])} of starts")
        if (profile["worst_delta_pp"] <= -cal["bank_drop_pp"] and len(profile["gateways_affected"]) >= 2
                and profile["others_delta_pp"] is not None
                and profile["others_delta_pp"] > -cal["other_banks_flat_pp"]):
            h["status"], h["score"] = "supported", min(1.0, 0.6 + 0.1 * len(profile["gateways_affected"]))


def _gateway(h, dec, bank, decline, cal, cite, delay_supported, issuer_supported, route=None):
    """Gateway regression: within-route loss concentrated in one gateway, across its banks."""
    cite(h, "decompose", "drill_down:bank", "decline_mix")
    within = dec["within_pp"]
    top_gw, concentration = dec["top_within_gateway"], dec["within_concentration"]
    hit, cells = banks_hit_in_gateway(bank["output"], top_gw, cal) if bank else (0, 0)
    share = "all" if concentration >= 1 else f"{concentration:.0%}"
    h["reasons"].append(f"{top_gw} carries {share} of the within-route loss ({_fmt(dec['top_within_pp'])} "
                        f"of {_fmt(within)}{'; other gateways improved' if concentration > 1 else ''})")
    if cells:
        h["reasons"].append(f"{hit} of {cells} issuer banks on {top_gw} fell by 5 pp or more")
    h["reasons"].append(f"Technical declines moved {_fmt(decline['technical_change_pp'])} of starts; "
                        f"top code {decline['top_code'] or 'n/a'}")
    broad = cells == 0 or hit / cells >= 0.6
    isolated = route is not None and route["gateway"] == top_gw
    if isolated:
        h["reasons"].append(f"{route['method'].upper()} via {top_gw} fell {_fmt(route['delta_pp'])} "
                            f"(z = {route['z']:.2f}) while every other route stayed flat")
    if within <= -1.0 and (concentration >= cal["gateway_concentration"] or isolated) and broad:
        if delay_supported:
            h["status"], h["score"] = "explained", 0.3
            h["reasons"].append("Late confirmations account for this loss, so it is not a processing failure")
        elif issuer_supported:
            h["status"], h["score"] = "explained", 0.25
        else:
            h["status"], h["score"] = "supported", min(1.0, 0.5 + 0.5 * concentration)


def _business(h, dec, decline, delta, cal, cite, mix_supported, route=None):
    """Business-decline surge: business declines rise on every route, technical stays flat."""
    cite(h, "decompose", "decline_mix")
    h["reasons"].append(f"Business and customer declines moved {_fmt(decline['business_change_pp'])}; "
                        f"technical {_fmt(decline['technical_change_pp'])}")
    if decline.get("unmapped_codes"):
        h["reasons"].append(f"Unclassified codes {', '.join(decline['unmapped_codes'])} are not counted as business")
    broad = dec["within_concentration"] < cal["gateway_concentration"] and route is None
    h["reasons"].append(f"The within-route loss is {'spread across' if broad else 'concentrated on'} gateways "
                        f"(top gateway carries {min(dec['within_concentration'], 1):.0%})")
    if (decline["business_change_pp"] >= cal["business_rise_pp"]
            and decline["technical_change_pp"] < cal["technical_flat_pp"] and broad):
        if mix_supported:
            h["status"], h["score"] = "explained", 0.3
            h["reasons"].append("More declines come from moving traffic to a weaker route, not from payers")
        else:
            h["status"], h["score"] = "supported", min(1.0, 0.5 + decline["business_change_pp"] / abs(delta) * 0.5)


def _release(h, app, cohort, cal, cite):
    """Client release: one app version, often a new one, fails while others hold."""
    cite(h, "drill_down:app_version")
    if not app or app["output"]["distinct_values"] < 2:
        h["status"] = "untestable"
        h["reasons"].append("Only one app version is present in this store, so a release cannot be isolated")
        return
    prof = release_profile(app["output"], cohort["baseline_pct"], cal)
    worst = prof["worst"]
    if worst is None:
        h["reasons"].append("No app version has enough mature starts to judge")
        return
    others = [o["vs_baseline_pp"] for o in prof["others"] if o["vs_baseline_pp"] is not None]
    h["reasons"].append(f"App version {worst['value']}{' (new in this cohort)' if worst['new'] else ''} runs "
                        f"{_fmt(worst['vs_baseline_pp'])} against the all-version baseline")
    if others:
        h["reasons"].append(f"Other versions run {_fmt(max(others))} at best and {_fmt(min(others))} at worst")
    if (worst["vs_baseline_pp"] is not None and worst["vs_baseline_pp"] <= -cal["release_drop_pp"]
            and all(o > -cal["other_banks_flat_pp"] for o in others)):
        h["status"], h["score"] = "supported", min(1.0, 0.6 + abs(worst["vs_baseline_pp"]) / 100)
        h["version"] = worst["value"]
