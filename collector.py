import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests

FLAT_BASE = "https://api.flat.io/v2"
TIMEOUT = 30
MAX_SCORES_PER_CREATOR = int(os.getenv("MAX_SCORES_PER_CREATOR", "100"))

session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {os.environ['FLAT_API_TOKEN']}",
    "Accept": "application/json",
    "User-Agent": "FlatPublishPredictor/0.1"
})

supabase_url = os.environ["SUPABASE_URL"].rstrip("/")
supabase_key = os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
if not supabase_key:
    raise RuntimeError("Missing SUPABASE_SECRET_KEY GitHub secret.")

db = requests.Session()
db.headers.update({
    "apikey": supabase_key,
    "Authorization": f"Bearer {supabase_key}",
    "Content-Type": "application/json",
    "Prefer": "resolution=merge-duplicates,return=minimal"
})

def utc_now():
    return datetime.now(timezone.utc).isoformat()

def flat_get(path_or_url, params=None):
    url = path_or_url if path_or_url.startswith("https://") else f"{FLAT_BASE}{path_or_url}"
    response = session.get(url, params=params, timeout=TIMEOUT)
    response.raise_for_status()
    return response

def db_upsert(table, rows, on_conflict="id"):
    if not rows:
        return
    url = f"{supabase_url}/rest/v1/{table}"
    response = db.post(url, params={"on_conflict": on_conflict}, json=rows, timeout=TIMEOUT)
    response.raise_for_status()

def first_value(obj, *keys):
    if not isinstance(obj, dict):
        return None
    for key in keys:
        value = obj.get(key)
        if value is not None:
            return value
    return None

def count_value(value, period="total"):
    if isinstance(value, dict):
        return value.get(period)
    if isinstance(value, (int, float)):
        return value if period == "total" else None
    return None

def stat(score, stat_name, period="total"):
    return count_value(score.get(stat_name), period)

def parse_list_payload(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "results", "items"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []

def get_paginated_scores(user_id):
    url = f"{FLAT_BASE}/users/{user_id}/scores"
    params = {}
    collected = []
    while url and len(collected) < MAX_SCORES_PER_CREATOR:
        response = flat_get(url, params=params)
        params = None
        collected.extend(parse_list_payload(response.json()))
        link = response.headers.get("Link", "")
        next_url = None
        for part in link.split(","):
            if 'rel="next"' in part:
                match = re.search(r"<([^>]+)>", part)
                if match:
                    next_url = match.group(1)
                    break
        url = next_url
    return collected[:MAX_SCORES_PER_CREATOR]

def get_user(user_identifier):
    response = flat_get(f"/users/{user_identifier}")
    return response.json()

def save_creator(user):
    creator_id = user.get("id")
    if not creator_id:
        return None
    row = {
        "id": str(creator_id),
        "username": first_value(user, "username", "name"),
        "display_name": first_value(user, "displayName", "display_name"),
        "followers": first_value(user, "followersCount", "followers"),
        "public_score_count": first_value(user, "publicScoresCount", "allPublicScoresCount"),
        "last_updated": utc_now()
    }
    db_upsert("creators", [row])
    return str(creator_id)

def save_score(score, creator_id):
    score_id = score.get("id")
    if not score_id:
        return False
    details = flat_get(f"/scores/{score_id}").json()
    merged = dict(score)
    merged.update(details if isinstance(details, dict) else {})
    merged["id"] = score_id

    score_row = {
        "id": str(score_id),
        "creator_id": creator_id,
        "title": first_value(merged, "title", "name"),
        "description": first_value(merged, "description"),
        "genre": first_value(merged, "genre", "category"),
        "created_at": first_value(merged, "creationDate", "createdAt", "created_at"),
        "last_updated": utc_now()
    }
    db_upsert("scores", [score_row])

    snapshot = {
        "score_id": str(score_id),
        "collected_at": utc_now(),
        "views_total": stat(merged, "views", "total"),
        "views_weekly": stat(merged, "views", "weekly"),
        "views_monthly": stat(merged, "views", "monthly"),
        "likes_total": stat(merged, "likes", "total"),
        "plays_total": stat(merged, "plays", "total"),
        "comments_total": stat(merged, "comments", "total")
    }
    response = db.post(f"{supabase_url}/rest/v1/score_snapshots", json=snapshot, timeout=TIMEOUT)
    response.raise_for_status()
    return True

def configured_users():
    with open("config.json", "r", encoding="utf-8") as handle:
        config = json.load(handle)
    return config.get("creator_usernames", [])

def main():
    run = {"started_at": utc_now(), "status": "running"}
    run_response = db.post(f"{supabase_url}/rest/v1/collection_runs", json=run, timeout=TIMEOUT)
    run_response.raise_for_status()
    # The run row is created with an identity ID. Fetch the latest running row for finalization.
    current_user = flat_get("/me").json()
    user_ids = [str(current_user["id"])]
    for username in configured_users():
        if username and username not in user_ids:
            user_ids.append(username)

    creator_count = 0
    score_count = 0
    errors = []
    for identifier in user_ids:
        try:
            profile = get_user(identifier)
            creator_id = save_creator(profile)
            if not creator_id:
                continue
            creator_count += 1
            scores = get_paginated_scores(creator_id)
            for score in scores:
                try:
                    if save_score(score, creator_id):
                        score_count += 1
                except Exception as exc:
                    errors.append(f"Score {score.get('id', 'unknown')}: {exc}")
        except Exception as exc:
            errors.append(f"Creator {identifier}: {exc}")

    # Update the newest running collection record.
    query = requests.get(
        f"{supabase_url}/rest/v1/collection_runs",
        headers={"apikey": supabase_key, "Authorization": f"Bearer {supabase_key}"},
        params={"status": "eq.running", "order": "id.desc", "limit": "1"},
        timeout=TIMEOUT
    )
    query.raise_for_status()
    rows = query.json()
    if rows:
        run_id = rows[0]["id"]
        update = {
            "finished_at": utc_now(),
            "scores_collected": score_count,
            "creators_collected": creator_count,
            "status": "completed" if not errors else "completed_with_errors",
            "error_message": "\n".join(errors)[:4000] if errors else None
        }
        result = db.patch(
            f"{supabase_url}/rest/v1/collection_runs",
            params={"id": f"eq.{run_id}"},
            json=update,
            timeout=TIMEOUT
        )
        result.raise_for_status()

    print(json.dumps({
        "creators_collected": creator_count,
        "scores_collected": score_count,
        "errors": errors[:20]
    }, indent=2))
    if not creator_count:
        sys.exit("No creators were collected. Check token permissions and Flat API responses.")

if __name__ == "__main__":
    main()
