"""Score ontology hypotheses against tool evidence.

Every hypothesis in the ontology carries a discriminating signature. The
rules below test that signature against tool outputs and return a status,
a score and human-readable reasons that cite the steps they used. The
rules are deterministic, so the same evidence always gives the same
diagnosis and the evaluation harness can hold them to account.
"""
from __future__ import annotations

from paylens.ontology.graph import KnowledgeGraph

MATERIAL_DROP_PP = 2.0
MATERIAL_Z = -1.96
MIX_SHARE = 0.5
GATEWAY_CONCENTRATION = 0.7
BANK_DROP_PP = 10.0
BANK_MIN_STARTS = 15
OTHER_BANKS_FLAT_PP = 4.0
HIDDEN_DELAY_PP = 3.0
NO_TERMINAL_RISE_PP = 2.0


def _fmt(value: float | None, unit: str = " pp", digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:+.{digits}f}{unit}"


def materiality(cohort: dict) -> tuple[bool, str]:
    delta, z = cohort["delta_pp"], cohort["z"]
    if delta is None:
        return False, "One of the cohorts has no eligible starts"
    if delta <= -MATERIAL_DROP_PP and z is not None and z <= MATERIAL_Z:
        return True, f"Success within SLA changed {_fmt(delta)} (z = {z:.2f}), past the material threshold"
    return False, (f"Success within SLA changed {_fmt(delta)} (z = {z:.2f}); a material drop needs "
                   f"at least -{MATERIAL_DROP_PP} pp and z <= {MATERIAL_Z}")


def bank_profile(drill: dict) -> dict:
    """Is the loss concentrated in one issuer bank, across several gateways?"""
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
    spread = sorted({c["gateway"] for c in drill["cells"]
                     if c["value"] == worst["value"] and c["delta_pp"] is not None
                     and min(c["baseline_started"], c["current_started"]) >= BANK_MIN_STARTS
                     and c["delta_pp"] <= -BANK_DROP_PP})
    return {"worst": worst["value"], "entity": worst["entity"], "worst_delta_pp": worst["delta_pp"],
            "others_delta_pp": others_delta, "gateways_affected": spread}


def banks_hit_in_gateway(drill: dict, gateway: str | None) -> tuple[int, int]:
    cells = [c for c in drill["cells"] if c["gateway"] == gateway and c["delta_pp"] is not None
             and min(c["baseline_started"], c["current_started"]) >= BANK_MIN_STARTS]
    return sum(1 for c in cells if c["delta_pp"] <= -5), len(cells)


def score(kg: KnowledgeGraph, steps: dict[str, dict], material: bool) -> list[dict]:
    """Return every ontology hypothesis with status, score, reasons and evidence steps."""
    out = {h.id: {"id": h.id, "label": h.label, "signature": h.props["signature"], "prior": h.props.get("prior"),
                  "tested_by": kg.objects(h.id, "testedBy"), "localised_by": kg.objects(h.id, "localisedBy"),
                  "status": "not_required" if not material else "refuted", "score": 0.0, "reasons": [],
                  "evidence_steps": []} for h in kg.instances("Hypothesis")}
    if not material:
        for item in out.values():
            item["reasons"].append("No material degradation, so no cause needs explaining")
        return sorted(out.values(), key=lambda h: h["label"])

    cohort = steps["cohort_compare"]["output"]
    dec = steps["decompose"]["output"]
    timing = steps["timing_profile"]["output"]
    bank = steps.get("drill_down:bank")
    app = steps.get("drill_down:app_version")
    decline = steps["decline_mix"]["output"]
    delta = cohort["delta_pp"]

    def cite(item, *names):
        item["evidence_steps"] = sorted({steps[n]["index"] for n in names if n in steps})

    # Delayed confirmations: SLA falls, settled-only does not, unresolved outcomes rise.
    h = out["hyp:delayed_confirmation"]
    cite(h, "cohort_compare", "timing_profile")
    hidden, pending = timing["hidden_by_settled_only_pp"], timing["no_terminal_change_pp"]
    h["reasons"].append(f"Settled-only success changed {_fmt(timing['settled_only_delta_pp'])} while success within "
                        f"SLA changed {_fmt(delta)}, so {_fmt(hidden)} of the loss is invisible to settled-only")
    h["reasons"].append(f"Starts with no terminal inside the SLA moved {_fmt(pending)}; "
                        f"{timing['late_terminals_current']} terminals arrived after the SLA")
    if hidden >= HIDDEN_DELAY_PP and pending >= NO_TERMINAL_RISE_PP:
        h["status"], h["score"] = "supported", min(1.0, 0.55 + hidden / abs(delta) * 0.45)
    delay_supported = h["status"] == "supported"

    # Routing-mix shift: the mix term dominates and within-route change is small.
    h = out["hyp:mix_shift"]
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
    if mix <= -1.0 and abs(mix) >= MIX_SHARE * abs(delta) and abs(within) < abs(mix):
        h["status"], h["score"] = "supported", min(1.0, abs(mix) / abs(delta))

    # Issuer bank outage: one bank drops on several gateways while others stay flat.
    h = out["hyp:issuer_outage"]
    cite(h, "drill_down:bank", "decline_mix")
    profile = bank_profile(bank["output"]) if bank else {"worst": None}
    if profile["worst"] is None:
        h["status"], h["reasons"] = "untestable", ["No issuer-bank values were observed in this store"]
    else:
        h["reasons"].append(f"Worst bank {profile['worst']} changed {_fmt(profile['worst_delta_pp'])}; "
                            f"other banks together {_fmt(profile['others_delta_pp'])}")
        h["reasons"].append(f"{profile['worst']} dropped at least {BANK_DROP_PP:.0f} pp on "
                            f"{len(profile['gateways_affected'])} gateway(s): "
                            f"{', '.join(profile['gateways_affected']) or 'none'}")
        issuer_code = next((c for c in decline["codes"] if c["code"] == "ISSUER_UNAVAILABLE"), None)
        if issuer_code:
            h["reasons"].append(f"Issuer-unavailable declines moved {_fmt(issuer_code['change_pp'])} of starts")
        if (profile["worst_delta_pp"] <= -BANK_DROP_PP and len(profile["gateways_affected"]) >= 2
                and profile["others_delta_pp"] is not None and profile["others_delta_pp"] > -OTHER_BANKS_FLAT_PP):
            h["status"], h["score"] = "supported", min(1.0, 0.6 + 0.1 * len(profile["gateways_affected"]))

    # Gateway regression: within-route loss concentrated in one gateway, across its banks.
    h = out["hyp:gateway_regression"]
    cite(h, "decompose", "drill_down:bank", "decline_mix")
    top_gw, concentration = dec["top_within_gateway"], dec["within_concentration"]
    hit, cells = banks_hit_in_gateway(bank["output"], top_gw) if bank else (0, 0)
    share = "all" if concentration >= 1 else f"{concentration:.0%}"
    h["reasons"].append(f"{top_gw} carries {share} of the within-route loss ({_fmt(dec['top_within_pp'])} "
                        f"of {_fmt(within)}{'; other gateways improved' if concentration > 1 else ''})")
    if cells:
        h["reasons"].append(f"{hit} of {cells} issuer banks on {top_gw} fell by 5 pp or more")
    h["reasons"].append(f"Technical declines moved {_fmt(decline['technical_change_pp'])} of starts; "
                        f"top code {decline['top_code'] or 'n/a'}")
    broad = cells == 0 or hit / cells >= 0.6
    if within <= -1.0 and concentration >= GATEWAY_CONCENTRATION and broad:
        if delay_supported:
            h["status"], h["score"] = "explained", 0.3
            h["reasons"].append("Late confirmations account for this loss, so it is not a processing failure")
        elif out["hyp:issuer_outage"]["status"] == "supported":
            h["status"], h["score"] = "explained", 0.25
        else:
            h["status"], h["score"] = "supported", min(1.0, 0.5 + 0.5 * concentration)

    # Business-decline surge: business declines rise, technical stays flat.
    h = out["hyp:business_decline_surge"]
    cite(h, "decline_mix")
    h["reasons"].append(f"Business and customer declines moved {_fmt(decline['business_change_pp'])}; "
                        f"technical {_fmt(decline['technical_change_pp'])}")
    if decline["business_change_pp"] >= 1.0 and decline["technical_change_pp"] < 0.5:
        h["status"], h["score"] = "supported", min(1.0, decline["business_change_pp"] / abs(delta))

    # Client release: needs more than one app version in the data.
    h = out["hyp:app_release"]
    cite(h, "drill_down:app_version")
    if not app or app["output"]["distinct_values"] < 2:
        h["status"] = "untestable"
        h["reasons"].append("Only one app version is present in this store, so a release cannot be isolated")
    else:
        worst = app["output"]["values"][0]
        h["reasons"].append(f"Worst app version {worst['value']} changed {_fmt(worst['delta_pp'])}")
        if worst["delta_pp"] is not None and worst["delta_pp"] <= -BANK_DROP_PP:
            h["status"], h["score"] = "supported", 0.6

    order = {"supported": 0, "explained": 1, "refuted": 2, "untestable": 3, "not_required": 4}
    return sorted(out.values(), key=lambda item: (order[item["status"]], -item["score"], item["label"]))
