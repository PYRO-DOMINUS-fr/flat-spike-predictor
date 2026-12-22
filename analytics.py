import json
import math
import os
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests

# Flat Publish Predictor - Analytics Engine v1
# Reads hourly_community_stats and writes 168 hourly forecasts.
# Forecasts describe the monitored sample, not all Flat.io traffic.

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
if not SUPABASE_KEY:
    raise RuntimeError("Missing SUPABASE_SECRET_KEY.")

TIMEOUT = 30
HISTORY_DAYS = int(os.getenv("ANALYTICS_HISTORY_DAYS", "56"))
FORECAST_HOURS = int(os.getenv("FORECAST_HOURS", "168"))
PAGE_SIZE = 1000
MODEL_VERSION = "hourly_pattern_v1"

session = requests.Session()
session.headers.update({
    "apikey": SUPABASE_KEY,
    "Accept": "application/json",
    "Content-Type": "application/json",
})


def utc_now():
    return datetime.now(timezone.utc)


def parse_time(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def db_request(method, table, params=None, payload=None, prefer=None, extra_headers=None):
    headers = {}
    if prefer:
        headers["Prefer"] = prefer
    if extra_headers:
        headers.update(extra_headers)
    response = session.request(
        method,
        f"{SUPABASE_URL}/rest/v1/{table}",
        params=params,
        json=payload,
        headers=headers or None,
        timeout=TIMEOUT,
    )
    if not response.ok:
        raise RuntimeError(
            f"Supabase {method} {table} HTTP {response.status_code}: "
            f"{response.text[:1200]}"
        )
    return response


def fetch_history():
    """Fetch recent community rows, paging so the REST 1,000-row limit is safe."""
    cutoff = utc_now() - timedelta(days=HISTORY_DAYS)
    results = []
    offset = 0

    while True:
        response = db_request(
            "GET",
            "hourly_community_stats",
            params={
                "select": (
                    "hour,creators_sampled,scores_sampled,views_delta,likes_delta,"
                    "plays_delta,comments_delta,median_view_growth,p90_view_growth"
                ),
                "hour": f"gte.{cutoff.isoformat()}",
                "order": "hour.asc",
                "limit": str(PAGE_SIZE),
                "offset": str(offset),
            },
        )
        page = response.json()
        if not isinstance(page, list) or not page:
            break
        results.extend(page)
        if len(page) < PAGE_SIZE:
            break
        offset += PAGE_SIZE

    clean = []
    for row in results:
        hour = parse_time(row.get("hour"))
        if not hour:
            continue
        clean.append({
            "hour": hour,
            "views": max(0.0, float(row.get("views_delta") or 0)),
            "likes": max(0.0, float(row.get("likes_delta") or 0)),
            "plays": max(0.0, float(row.get("plays_delta") or 0)),
            "comments": max(0.0, float(row.get("comments_delta") or 0)),
            "scores": int(row.get("scores_sampled") or 0),
            "creators": int(row.get("creators_sampled") or 0),
        })
    return clean


def median_or(values, fallback):
    return float(statistics.median(values)) if values else float(fallback)


def build_forecasts(history):
    if not history:
        raise RuntimeError(
            "No hourly_community_stats history found. Let the collector run first."
        )

    # Use view growth as the initial traffic target. Keep engagement metrics in
    # the historical dataset for later model versions.
    global_values = [row["views"] for row in history]
    global_median = median_or(global_values, 0.0)

    # UTC hour-of-week buckets: Monday 00:00 = 0 ... Sunday 23:00 = 167.
    by_week_slot = defaultdict(list)
    by_hour_of_day = defaultdict(list)
    by_weekday = defaultdict(list)

    for row in history:
        dt = row["hour"]
        slot = dt.weekday() * 24 + dt.hour
        by_week_slot[slot].append(row["views"])
        by_hour_of_day[dt.hour].append(row["views"])
        by_weekday[dt.weekday()].append(row["views"])

    # A simple recent-activity adjustment. It is only applied when both
    # comparison windows have enough observations.
    current_time = utc_now()
    recent_cutoff = current_time - timedelta(hours=24)
    prior_cutoff = current_time - timedelta(hours=48)
    recent = [r["views"] for r in history if r["hour"] >= recent_cutoff]
    prior = [
        r["views"] for r in history
        if prior_cutoff <= r["hour"] < recent_cutoff
    ]

    trend_factor = 1.0
    trend_used = False
    if len(recent) >= 12 and len(prior) >= 12:
        recent_avg = statistics.mean(recent)
        prior_avg = statistics.mean(prior)
        if prior_avg > 0:
            # Limit the influence of short-lived spikes.
            trend_factor = max(0.70, min(1.30, recent_avg / prior_avg))
            trend_used = True

    forecasts = []
    start = current_time.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)

    for i in range(FORECAST_HOURS):
        forecast_hour = start + timedelta(hours=i)
        slot = forecast_hour.weekday() * 24 + forecast_hour.hour
        slot_values = by_week_slot.get(slot, [])
        hour_values = by_hour_of_day.get(forecast_hour.hour, [])

        if len(slot_values) >= 3:
            seasonal = statistics.median(slot_values)
            source = "weekday_hour"
        elif len(hour_values) >= 3:
            seasonal = statistics.median(hour_values)
            source = "hour_of_day_fallback"
        else:
            seasonal = global_median
            source = "global_fallback"

        # Blend toward the overall median when a slot has very few examples.
        if len(slot_values) > 0:
            reliability = min(1.0, len(slot_values) / 6.0)
            baseline = reliability * seasonal + (1.0 - reliability) * global_median
        else:
            baseline = seasonal

        predicted = max(0.0, baseline * trend_factor)

        # This is a data-support score, not a calibrated probability that the
        # forecast will be correct.
        slot_count = len(slot_values)
        history_support = min(1.0, len(history) / 336.0)  # two weeks
        slot_support = min(1.0, slot_count / 6.0)
        confidence = 0.10 + 0.45 * history_support + 0.30 * slot_support
        if source == "global_fallback":
            confidence -= 0.10
        if not trend_used:
            confidence -= 0.05
        confidence = max(0.05, min(0.85, confidence))

        forecasts.append({
            "generated_at": current_time.isoformat(),
            "forecast_hour": forecast_hour.isoformat(),
            "predicted_traffic": round(predicted, 2),
            "confidence": round(confidence, 3),
            "model_version": MODEL_VERSION,
        })

    return forecasts, {
        "history_rows": len(history),
        "first_observation": min(r["hour"] for r in history).isoformat(),
        "last_observation": max(r["hour"] for r in history).isoformat(),
        "global_median_views_per_hour": round(global_median, 2),
        "trend_factor": round(trend_factor, 3),
        "trend_adjustment_used": trend_used,
        "forecast_hours": len(forecasts),
    }


def save_forecasts(forecasts):
    # Requires a UNIQUE constraint/index on forecast_hour.
    # The upsert updates the forecast for each future hour instead of
    # accumulating duplicate forecast rows on every hourly run.
    db_request(
        "POST",
        "publishing_forecasts",
        params={"on_conflict": "forecast_hour"},
        payload=forecasts,
        prefer="resolution=merge-duplicates,return=minimal",
    )


def main():
    print("Starting Flat Publish Predictor analytics v1", flush=True)
    history = fetch_history()
    forecasts, summary = build_forecasts(history)
    save_forecasts(forecasts)

    print(json.dumps({
        "status": "completed",
        "model_version": MODEL_VERSION,
        "summary": summary,
        "note": (
            "Predictions estimate activity in the monitored sample. "
            "Confidence is a data-support score, not a probability."
        ),
    }, indent=2), flush=True)


if __name__ == "__main__":
    main()
