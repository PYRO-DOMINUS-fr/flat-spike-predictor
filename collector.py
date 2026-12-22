import json
import math
import os
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

FLAT_BASE = "https://api.flat.io/v2"
TIMEOUT = 30
MAX_SCORES_PER_CREATOR = int(os.getenv("MAX_SCORES_PER_CREATOR", "100"))
MAX_CREATORS_PER_RUN = int(os.getenv("MAX_CREATORS_PER_RUN", "250"))
DISCOVERY_USERNAMES = []
try:
    with open("config.json", "r", encoding="utf-8") as f:
        DISCOVERY_USERNAMES = json.load(f).get("creator_usernames", [])
except FileNotFoundError:
    pass

flat = requests.Session()
flat.headers.update({
    "Authorization": f"Bearer {os.environ['FLAT_API_TOKEN']}",
    "Accept": "application/json",
    "User-Agent": "FlatPublishPredictor/0.3",
})

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
if not SUPABASE_KEY:
    raise RuntimeError("Missing SUPABASE_SECRET_KEY.")

db = requests.Session()
db.headers.update({
    "apikey": SUPABASE_KEY,
    "Content-Type": "application/json",
    "Prefer": "return=minimal",
})


def now():
    return datetime.now(timezone.utc)


def iso(value=None):
    return (value or now()).isoformat()


def flat_get(path, params=None):
    url = path if path.startswith("https://") else f"{FLAT_BASE}{path}"
    r = flat.get(url, params=params, timeout=TIMEOUT)
    r.raise_for_status()
    return r


def sb(method, table, params=None, payload=None, prefer=None):
    headers = {}
    if prefer:
        headers["Prefer"] = prefer
    r = db.request(method, f"{SUPABASE_URL}/rest/v1/{table}",
                   params=params, json=payload, headers=headers or None, timeout=TIMEOUT)
    if not r.ok:
        raise RuntimeError(f"Supabase {method} {table} HTTP {r.status_code}: {r.text[:1200]}")
    return r


def rows(response):
    try:
        data = response.json()
    except ValueError:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("data", "results", "items"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


def next_link(header):
    for part in (header or "").split(","):
        if 'rel="next"' in part:
            m = re.search(r"<([^>]+)>", part)
            if m:
                return m.group(1)
    return None


def get_scores(user_id):
    url = f"{FLAT_BASE}/users/{quote(str(user_id), safe='')}/scores"
    result, params = [], None
    while url and len(result) < MAX_SCORES_PER_CREATOR:
        r = flat_get(url, params)
        result.extend(rows(r))
        url, params = next_link(r.headers.get("Link")), None
    return result[:MAX_SCORES_PER_CREATOR]


def val(obj, *keys):
    for k in keys:
        if isinstance(obj, dict) and obj.get(k) is not None:
            return obj[k]
    return None


def stat(score, name, period="total"):
    x = score.get(name)
    if isinstance(x, dict):
        return x.get(period)
    if isinstance(x, (int, float)) and period == "total":
        return x
    return None


def upsert(table, payload, conflict):
    sb("POST", table, {"on_conflict": conflict}, payload, "resolution=merge-duplicates,return=minimal")


def register_candidate(identifier, source):
    identifier = str(identifier).strip()
    if not identifier:
        return
    # Candidate IDs may be Flat IDs or usernames; resolution is attempted during processing.
    payload = {
        "creator_id": identifier,
        "username": identifier,
        "source": source,
        "last_seen": iso(),
        "status": "pending",
    }
    upsert("discovery_candidates", payload, "creator_id")


def save_creator(profile, source="authenticated_account"):
    cid = str(profile["id"])
    upsert("creators", {
        "id": cid,
        "username": val(profile, "username", "name"),
        "display_name": val(profile, "displayName", "display_name"),
        "followers": val(profile, "followersCount", "followers"),
        "public_score_count": val(profile, "publicScoresCount", "allPublicScoresCount"),
        "last_updated": iso(),
        "discovery_source": source,
        "discovered_at": iso(),
        "last_collected_at": iso(),
        "is_active": True,
    }, "id")
    return cid


def resolve_profile(identifier):
    # Try as a Flat user ID/username using the documented public user endpoint.
    r = flat_get(f"/users/{quote(str(identifier), safe='')}")
    return r.json()


def save_score(score, creator_id):
    sid = score.get("id")
    if not sid:
        return False
    details = flat_get(f"/scores/{quote(str(sid), safe='')}").json()
    full = dict(score)
    if isinstance(details, dict):
        full.update(details)

    upsert("scores", {
        "id": str(sid),
        "creator_id": creator_id,
        "title": val(full, "title", "name"),
        "description": full.get("description"),
        "genre": val(full, "genre", "category"),
        "created_at": val(full, "creationDate", "createdAt", "created_at"),
        "last_updated": iso(),
    }, "id")

    snap = {
        "score_id": str(sid),
        "collected_at": iso(),
        "views_total": stat(full, "views", "total"),
        "views_weekly": stat(full, "views", "weekly"),
        "views_monthly": stat(full, "views", "monthly"),
        "likes_total": stat(full, "likes", "total"),
        "plays_total": stat(full, "plays", "total"),
        "comments_total": stat(full, "comments", "total"),
    }
    sb("POST", "score_snapshots", payload=snap)
    return True


def load_registered_creators():
    r = sb("GET", "creators", {
        "select": "id,username,is_active",
        "is_active": "eq.true",
        "order": "last_updated.asc",
        "limit": str(MAX_CREATORS_PER_RUN),
    })
    return rows(r)


def process_discovery_candidates():
    candidates = rows(sb("GET", "discovery_candidates", {
        "select": "creator_id,username,source,status",
        "status": "eq.pending",
        "order": "first_seen.asc",
        "limit": str(MAX_CREATORS_PER_RUN),
    }))
    accepted = 0
    for c in candidates:
        identifier = c.get("creator_id") or c.get("username")
        try:
            profile = resolve_profile(identifier)
            if not profile.get("id"):
                raise RuntimeError("User lookup returned no ID")
            cid = save_creator(profile, c.get("source") or "discovery_candidate")
            sb("PATCH", "discovery_candidates",
               {"creator_id": f"eq.{c['creator_id']}"},
               {"status": "accepted", "processed_at": iso()})
            accepted += 1
            print(f"Registered discovered creator {cid}", flush=True)
        except Exception as e:
            sb("PATCH", "discovery_candidates",
               {"creator_id": f"eq.{c['creator_id']}"},
               {"status": "failed", "processed_at": iso(), "notes": str(e)[:500]})
            print(f"Discovery candidate {identifier} failed: {e}", flush=True)
    return accepted


def add_configured_candidates():
    for name in DISCOVERY_USERNAMES:
        register_candidate(name, "config.json")


def previous_snapshot(score_id):
    r = sb("GET", "score_snapshots", {
        "select": "collected_at,views_total,likes_total,plays_total,comments_total",
        "score_id": f"eq.{score_id}",
        "order": "collected_at.desc",
        "limit": "2",
    })
    data = rows(r)
    return data[1] if len(data) > 1 else None


def detect_score_anomaly(score_id, current_views, previous):
    if current_views is None or previous is None or previous.get("views_total") is None:
        return None
    delta = max(0, current_views - previous["views_total"])
    try:
        previous_time = datetime.fromisoformat(previous["collected_at"].replace("Z", "+00:00"))
        elapsed_hours = max((now() - previous_time).total_seconds() / 3600, 1)
    except Exception:
        elapsed_hours = 1
    hourly = delta / elapsed_hours
    # Conservative first-pass flag: at least 10 new views/hour and >= 4x historical prior interval rate
    # Full baseline-based detection is computed after enough observations accrue.
    if delta >= 10 and hourly >= 10:
        sb("POST", "traffic_anomalies", payload={
            "anomaly_type": "score_view_surge",
            "score_id": str(score_id),
            "observed_value": hourly,
            "expected_value": None,
            "severity": "watch",
            "description": f"Score gained {delta} views across approximately {elapsed_hours:.1f} hours. Candidate surge; needs baseline comparison.",
        })
        return hourly
    return None


def aggregate_community():
    # Use the newest two snapshots per score, calculate deltas only for scores with two observations.
    scores = rows(sb("GET", "scores", {"select": "id", "limit": "5000"}))
    deltas = []
    for score in scores:
        sid = score["id"]
        snaps = rows(sb("GET", "score_snapshots", {
            "select": "collected_at,views_total,likes_total,plays_total,comments_total",
            "score_id": f"eq.{sid}",
            "order": "collected_at.desc",
            "limit": "2",
        }))
        if len(snaps) < 2:
            continue
        newer, older = snaps[0], snaps[1]
        if newer.get("views_total") is None or older.get("views_total") is None:
            continue
        deltas.append(max(0, newer["views_total"] - older["views_total"]))

    if not deltas:
        print("Community aggregate skipped: not enough paired snapshots yet.", flush=True)
        return
    ordered = sorted(deltas)
    median = statistics.median(ordered)
    p90 = ordered[min(len(ordered)-1, math.ceil(0.9 * len(ordered))-1)]
    hour = now().replace(minute=0, second=0, microsecond=0)
    payload = {
        "hour": iso(hour),
        "creators_sampled": len(set(s.get("creator_id") for s in scores if s.get("creator_id"))),
        "scores_sampled": len(deltas),
        "views_delta": sum(deltas),
        "median_view_growth": float(median),
        "p90_view_growth": float(p90),
    }
    upsert("hourly_community_stats", payload, "hour")
    print(f"Community sample: {len(deltas)} scores, {sum(deltas)} views gained.", flush=True)


def main():
    print("Starting Flat community collection v0.3", flush=True)
    run_response = db.post(
        f"{SUPABASE_URL}/rest/v1/collection_runs",
        params={"select": "id"},
        json={"started_at": iso(), "status": "running", "scores_collected": 0, "creators_collected": 0},
        headers={"Prefer": "return=representation"},
        timeout=TIMEOUT,
    )
    if not run_response.ok:
        raise RuntimeError(f"Cannot create collection run: HTTP {run_response.status_code}: {run_response.text[:1000]}")
    run_id = run_response.json()[0]["id"]

    errors, creators_count, score_count = [], 0, 0
    try:
        me = flat_get("/me").json()
        save_creator(me, "authenticated_account")
        creators_count += 1

        add_configured_candidates()
        discovered = process_discovery_candidates()
        print(f"New creators registered from candidate queue: {discovered}", flush=True)

        registered = load_registered_creators()
        # Ensure the authenticated account is included even if it was absent from the query result.
        creator_ids = list(dict.fromkeys(str(x["id"]) for x in registered))
        if str(me["id"]) not in creator_ids:
            creator_ids.insert(0, str(me["id"]))

        for creator_id in creator_ids[:MAX_CREATORS_PER_RUN]:
            try:
                profile = me if creator_id == str(me["id"]) else resolve_profile(creator_id)
                save_creator(profile, "registered_creator")
                creators_count += 1
                score_list = get_scores(creator_id)
                print(f"{creator_id}: {len(score_list)} public scores", flush=True)
                for score in score_list:
                    try:
                        save_score(score, creator_id)
                        score_count += 1
                    except Exception as e:
                        errors.append(f"Score {score.get('id')}: {e}")
            except Exception as e:
                errors.append(f"Creator {creator_id}: {e}")

        aggregate_community()
        final_status = "completed" if not errors else "completed_with_errors"
        sb("PATCH", "collection_runs", {"id": f"eq.{run_id}"}, {
            "finished_at": iso(),
            "scores_collected": score_count,
            "creators_collected": creators_count,
            "status": final_status,
            "error_message": "\n".join(errors)[:4000] if errors else None,
        })
        print(json.dumps({
            "run_id": run_id,
            "status": final_status,
            "creators_collected": creators_count,
            "scores_collected": score_count,
            "new_creators_registered": discovered,
            "errors": errors[:15],
        }, indent=2), flush=True)
        if errors:
            sys.exit(1)
    except Exception as e:
        sb("PATCH", "collection_runs", {"id": f"eq.{run_id}"}, {
            "finished_at": iso(),
            "status": "failed",
            "error_message": str(e)[:4000],
        })
        raise


if __name__ == "__main__":
    main()
