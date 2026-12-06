"""Explain aggregate conversion changes over fully observed start cohorts."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import groupby
import math

from paylens.tools.governed_sql import GovernedSqlError, GovernedSqlTool

METRIC = {
    "id": "payment_success_within_sla",
    "version": 1,
    "numerator": "Attempts whose first terminal event was a success within the selected SLA",
    "denominator": "Explicitly started attempts in equal-duration cohorts with the full SLA elapsed",
}
_FIELDS = ("started", "selected", "initiated", "success_sla", "fail_sla",
           "later", "success_observed", "settled_observed", "timeout_sla")


def utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def query(sql: GovernedSqlTool, template: str, params: dict) -> list[dict]:
    result = sql.run(template, params)
    if result["meta"]["truncated"]:
        raise GovernedSqlError("Scope is too large to compute complete evidence")
    return result["rows"]


def _rates(counter: dict) -> dict:
    started = counter["started"]
    settled = counter["settled_observed"]
    return {
        **counter,
        "unresolved_at_cutoff": started - settled,
        "no_terminal_within_sla": started - counter["success_sla"] - counter["fail_sla"],
        "success_within_sla_pct": 100 * counter["success_sla"] / started if started else None,
        "settled_only_success_pct": 100 * counter["success_observed"] / settled if settled else None,
    }


def _attribution(groups: dict, baseline: dict, current: dict) -> tuple[dict | None, list[dict]]:
    """Exact midpoint decomposition with centred mix and unmatched terms.

    Mix and unmatched effects are measured against the average overall rate
    R̄, so a route only scores a mix loss when traffic moved toward a
    below-average route or away from an above-average one. The centring
    term sums to zero over all routes, so the totals still reconcile to the
    overall change exactly.
    """
    if not baseline["started"] or not current["started"]:
        return None, []

    centre = (baseline["success_within_sla_pct"] + current["success_within_sla_pct"]) / 2
    totals = {"within_pp": 0.0, "mix_pp": 0.0, "unmatched_pp": 0.0}
    segments = []
    for (method, gateway), periods in groups.items():
        before, after = periods["baseline"], periods["current"]
        if not before["started"] and not after["started"]:
            continue
        w_a, w_b = before["started"] / baseline["started"], after["started"] / current["started"]
        r_a, r_b = before["success_within_sla_pct"], after["success_within_sla_pct"]
        if r_a is None or r_b is None:
            within, mix = 0.0, 0.0
            unmatched = w_b * ((r_b if r_b is not None else centre) - centre) \
                - w_a * ((r_a if r_a is not None else centre) - centre)
        else:
            within = (w_a + w_b) * (r_b - r_a) / 2
            mix = ((r_b + r_a) / 2 - centre) * (w_b - w_a)
            unmatched = 0.0
        components = {"within_pp": within, "mix_pp": mix, "unmatched_pp": unmatched}
        for name, amount in components.items():
            totals[name] += amount
        segments.append({
            "method": method, "gateway": gateway, "baseline": before, "current": after,
            "baseline_share_pct": 100 * w_a, "current_share_pct": 100 * w_b,
            "impact_pp": sum(components.values()), **components,
        })
    segments.sort(key=lambda item: (item["impact_pp"], item["method"], item["gateway"]))
    return totals, segments


def _z(success_a: int, n_a: int, success_b: int, n_b: int) -> float | None:
    """Pooled two-proportion z statistic for B minus A, or None without data."""
    if not n_a or not n_b:
        return None
    pooled = (success_a + success_b) / (n_a + n_b)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n_a + 1 / n_b))
    return 0.0 if se == 0 else (success_b / n_b - success_a / n_a) / se


ONSET_Z = -1.96
ONSET_MIN_STARTS = 20
ONSET_MIN_GAP_PP = 5.0
CHANGE_LOOKBACK = timedelta(hours=6)
CHANGE_FETCH = timedelta(hours=24)


def _onset(hourly: dict, lag: int) -> tuple[list, str | None]:
    """Onset screening on matching relative hour buckets.

    A bucket is flagged only when it has enough starts, a material gap and a
    significant two-proportion z statistic. Two consecutive flagged hours
    mark onset.
    """
    signals = []
    for (period, bucket), counts in sorted(hourly.items()):
        if period != "current":
            continue
        earlier = (datetime.fromisoformat(bucket) - timedelta(hours=lag)).strftime("%Y-%m-%dT%H")
        before = hourly.get(("baseline", earlier))
        flagged = False
        if before and min(counts["started"], before["started"]) >= ONSET_MIN_STARTS:
            gap = _rates(counts)["success_within_sla_pct"] - _rates(before)["success_within_sla_pct"]
            z = _z(before["success_sla"], before["started"], counts["success_sla"], counts["started"])
            flagged = gap <= -ONSET_MIN_GAP_PP and z is not None and z <= ONSET_Z
        signals.append((bucket, flagged))
    onset = None
    for flagged, run in groupby(signals, key=lambda point: point[1]):
        points = list(run)
        if flagged and len(points) >= 2:
            for (before, _), (after, _) in zip(points, points[1:]):
                if datetime.fromisoformat(after) - datetime.fromisoformat(before) == timedelta(hours=1):
                    onset = before
                    break
        if onset:
            break
    return signals, onset


CHANGEPOINT_Z = -3.0


def _changepoint(hourly: dict) -> str | None:
    """Single change point on a sparse route series.

    Hourly counts on one route are often too small for the hourly screen, so
    pool instead: for every split hour k of the current cohort, compare the
    starts from k onward with the baseline cohort plus the current hours
    before k. The split with the most negative z is the onset if it clears
    ``CHANGEPOINT_Z`` and a 5 pp gap, and keeps at least two hours after it.
    """
    base = [v for (p, _), v in hourly.items() if p == "baseline"]
    cur = sorted(((b, v) for (p, b), v in hourly.items() if p == "current"), key=lambda item: item[0])
    if len(cur) < 3 or not base:
        return None
    b_n = sum(v["started"] for v in base)
    b_s = sum(v["success_sla"] for v in base)
    best, best_z = None, CHANGEPOINT_Z
    for k in range(1, len(cur) - 1):
        pre_n = b_n + sum(v["started"] for _, v in cur[:k])
        pre_s = b_s + sum(v["success_sla"] for _, v in cur[:k])
        post_n = sum(v["started"] for _, v in cur[k:])
        post_s = sum(v["success_sla"] for _, v in cur[k:])
        if min(pre_n, post_n) < ONSET_MIN_STARTS:
            continue
        z = _z(pre_s, pre_n, post_s, post_n)
        gap = 100 * (post_s / post_n - pre_s / pre_n)
        if z is not None and z < best_z and gap <= -ONSET_MIN_GAP_PP:
            best, best_z = k, z

    def degraded(rows) -> bool:
        n, s = sum(v["started"] for _, v in rows), sum(v["success_sla"] for _, v in rows)
        z = _z(b_s, b_n, s, n) if n >= ONSET_MIN_STARTS else None
        return z is not None and z <= ONSET_Z and 100 * (s / n - b_s / b_n) <= -ONSET_MIN_GAP_PP

    # If the hours before the split are already worse than the baseline, the
    # drop predates the cohort: report the first bucket so it reads as censored.
    if best is not None:
        return cur[0][0] if degraded(cur[:best]) else cur[best][0]
    return cur[0][0] if degraded(cur) else None


def build_incident(sql: GovernedSqlTool, *, observed_through: datetime, window_hours: int,
                   outcome_minutes: int, method: str | None, baseline_lag_hours: int | None = None) -> dict:
    """Compare a mature current cohort with a baseline cohort of equal duration.

    ``baseline_lag_hours`` is how far the baseline cohort starts before the
    current one. The default (equal to the window) is the immediately
    preceding window; 24 compares with the same hours yesterday.
    """
    lag = window_hours if baseline_lag_hours is None else baseline_lag_hours
    if not window_hours <= lag <= 24 * 14:
        raise GovernedSqlError("The baseline must not overlap the current cohort and must start within 14 days")
    observed_through = utc(observed_through)
    mature_end = observed_through - timedelta(minutes=outcome_minutes)
    current_start = mature_end - timedelta(hours=window_hours)
    baseline_start = current_start - timedelta(hours=lag)
    baseline_end = baseline_start + timedelta(hours=window_hours)
    params = {
        "baseline_start": baseline_start, "current_start": current_start, "mature_end": mature_end,
        "observed_through": observed_through, "outcome_seconds": 60 * outcome_minutes, "method": method,
    }
    if lag == window_hours:
        rows = query(sql, "cohort_sla_v1", params)
    else:
        rows = query(sql, "cohort_sla_v2", {**params, "baseline_end": baseline_end})
    cohorts = ("baseline", "current", "recent")
    periods = {p: dict.fromkeys(_FIELDS, 0) for p in cohorts}
    hourly = defaultdict(lambda: dict.fromkeys(_FIELDS, 0))
    seg_hourly = defaultdict(lambda: defaultdict(lambda: dict.fromkeys(_FIELDS, 0)))
    groups = defaultdict(lambda: {p: dict.fromkeys(_FIELDS, 0) for p in ("baseline", "current")})
    for row in rows:
        period = row["period"]
        hour = hourly[period, row["bucket"]]
        segment = groups[row["method"], row["gateway"]].get(period)
        seg_hour = seg_hourly[row["method"], row["gateway"]][period, row["bucket"]]
        for field in _FIELDS:
            count = row[field]
            periods[period][field] += count
            hour[field] += count
            seg_hour[field] += count
            if segment is not None:
                segment[field] += count
    baseline, current = (_rates(periods[p]) for p in ("baseline", "current"))
    segments = {key: {p: _rates(v) for p, v in values.items()} for key, values in groups.items()}
    attribution, ranked = _attribution(segments, baseline, current)
    delta = (current["success_within_sla_pct"] - baseline["success_within_sla_pct"]
             if attribution is not None else None)
    top = ranked[0] if ranked and ranked[0]["impact_pp"] < 0 else None
    signals, onset = _onset(hourly, lag)
    # The same screen per route: a regression on one route is diluted in the
    # overall series, so its onset is found later there than on the route.
    segment_onsets = {f"{m}|{g}": _changepoint(series) for (m, g), series in seg_hourly.items()}

    changes = query(sql, "deployments_in_window", {
        "baseline_start": current_start - CHANGE_FETCH, "window_end": mature_end,
    })
    # An onset in the first current bucket is left-censored: the drop was
    # already present when the cohort began, so its true start is earlier.
    first_bucket = signals[0][0] if signals else None
    censored = onset is not None and onset == first_bucket
    related = []
    if onset:
        first = utc(datetime.fromisoformat(onset))
        lookback = CHANGE_FETCH if censored else CHANGE_LOOKBACK
        for change in changes:
            stamp = change["deployed_at"]
            stamp = utc(datetime.fromisoformat(stamp) if isinstance(stamp, str) else stamp)
            # A change can only explain an onset it precedes; the onset bucket
            # spans an hour, so a deploy inside that hour still counts.
            precedes = first - lookback <= stamp < first + timedelta(hours=1)
            if precedes and (not top or not change["gateway"] or change["gateway"] == top["gateway"]):
                related.append({**change, "deployed_at": stamp.isoformat(),
                                "lead_minutes": round((first - stamp).total_seconds() / 60)})
    missing_start = query(sql, "cohort_start_quality_v1", {
        "baseline_start": baseline_start, "observed_through": observed_through, "method": method,
    })[0]["missing_start"]

    return {
        "metric": METRIC, "outcome_minutes": outcome_minutes, "method": method, "delta_pp": delta,
        "baseline_lag_hours": lag, "overall_z": _z(baseline["success_sla"], baseline["started"],
                                                     current["success_sla"], current["started"]),
        "windows": {"baseline_start": baseline_start, "baseline_end": baseline_end, "current_start": current_start,
                    "mature_end": mature_end, "observed_through": observed_through},
        "baseline": baseline, "current": current, "recent_attempts": periods["recent"]["started"],
        "excluded_without_start": missing_start, "attribution": attribution, "segments": ranked[:30],
        "segment_count": len(ranked),
        "hourly": [{"cohort": p, "hour": bucket, **_rates(v)}
                   for (p, bucket), v in sorted(hourly.items()) if p != "recent"],
        "incident": {"onset_hour_utc": onset, "onset_censored": censored, "nearby_changes": related,
                     "segment_onsets": segment_onsets, "first_bucket": first_bucket,
                     "largest_loss": top,
                     "changes_in_window": [{**c, "deployed_at": utc(datetime.fromisoformat(c["deployed_at"])
                                                                   if isinstance(c["deployed_at"], str)
                                                                   else c["deployed_at"]).isoformat()}
                                           for c in changes],
                     "onset_rule": {"min_starts": ONSET_MIN_STARTS, "min_gap_pp": ONSET_MIN_GAP_PP,
                                    "z_threshold": ONSET_Z, "sustained_hours": 2}},
    }
