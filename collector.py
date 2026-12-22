import json
import os
import re
import sys
from datetime import datetime, timezone

import requests

FLAT_BASE = "https://api.flat.io/v2"
TIMEOUT = 30
MAX_SCORES_PER_CREATOR = int(os.getenv("MAX_SCORES_PER_CREATOR", "100"))

# Flat.io API session
flat = requests.Session()
flat.headers.update({
    "Authorization": f"Bearer {os.environ['FLAT_API_TOKEN']}",
    "Accept": "application/json",
    "User-Agent": "FlatPublishPredictor/0.2",
})

# Supabase session. New sb_secret_* keys are sent as apikey.
SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = (
    os.environ.get("SUPABASE_SECRET_KEY")
    or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
)
if not SUPABASE_KEY:
    raise RuntimeError("Missing SUPABASE_SECRET_KEY GitHub Actions secret.")

db = requests.Session()
db.headers.update({
    "apikey": SUPABASE_KEY,
    "Content-Type": "application/json",
    "Prefer": "return=minimal",
})


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def flat_get(path, params=None):
    url = path if path.startswith("https://") else f"{FLAT_BASE}{path}"
    response = flat.get(url, params=params, timeout=TIMEOUT)
    response.raise_for_status()
    return response


def supabase_request(method, table, *, params=None, payload=None):
    url = f"{SUPABASE_URL}/rest/v1/{table}"
    response = db.request(
        method,
        url,
        params=params,
        json=payload,
        timeout=TIMEOUT,
    )
    if not response.ok:
        # Include the response body so GitHub Actions logs show the real DB error.
        raise RuntimeError(
            f"Supabase {method} {table} returned HTTP {response.status_code}: "
            f"{response.text[:1500]}"
        )
    return response


def list_from_payload(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "results", "items"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def get_next_link(link_header):
    for part in (link_header or "").split(","):
        if 'rel="next"' in part:
            match = re.search(r"<([^>]+)>", part)
            if match:
                return match.group(1)
    return None


def get_public_scores(user_id):
    url = f"{FLAT_BASE}/users/{user_id}/scores"
    params = None
    scores = []

    while url and len(scores) < MAX_SCORES_PER_CREATOR:
        response = flat_get(url, params=params)
        params = None
        scores.extend(list_from_payload(response.json()))
        url = get_next_link(response.headers.get("Link"))

    return scores[:MAX_SCORES_PER_CREATOR]


def stat_value(score, name, period="total"):
    value = score.get(name)
    if isinstance(value, dict):
        return value.get(period)
    if isinstance(value, (int, float)) and period == "total":
        return value
    return None


def first_present(obj, *keys):
    for key in keys:
        if isinstance(obj, dict) and obj.get(key) is not None:
            return obj[key]
    return None


def save_creator(user):
    creator_id = user.get("id")
    if not creator_id:
        raise RuntimeError("Flat.io user response did not contain an id.")

    row = {
        "id": str(creator_id),
        "username": first_present(user, "username", "name"),
        "display_name": first_present(user, "displayName", "display_name"),
        "followers": first_present(user, "followersCount", "followers"),
        "public_score_count": first_present(
            user, "publicScoresCount", "allPublicScoresCount"
        ),
        "last_updated": now_utc(),
    }
    supabase_request(
        "POST",
        "creators",
        params={"on_conflict": "id"},
        payload=row,
    )
    return str(creator_id)


def save_score(score, creator_id):
    score_id = score.get("id")
    if not score_id:
        return False

    # Fetch the full score record so statistics are present where available.
    detail_response = flat_get(f"/scores/{score_id}")
    details = detail_response.json()
    merged = dict(score)
    if isinstance(details, dict):
        merged.update(details)

    score_row = {
        "id": str(score_id),
        "creator_id": creator_id,
        "title": first_present(merged, "title", "name"),
        "description": merged.get("description"),
        "genre": first_present(merged, "genre", "category"),
        "created_at": first_present(
            merged, "creationDate", "createdAt", "created_at"
        ),
        "last_updated": now_utc(),
    }
    supabase_request(
        "POST",
        "scores",
        params={"on_conflict": "id"},
        payload=score_row,
    )

    snapshot = {
        "score_id": str(score_id),
        "collected_at": now_utc(),
        "views_total": stat_value(merged, "views", "total"),
        "views_weekly": stat_value(merged, "views", "weekly"),
        "views_monthly": stat_value(merged, "views", "monthly"),
        "likes_total": stat_value(merged, "likes", "total"),
        "plays_total": stat_value(merged, "plays", "total"),
        "comments_total": stat_value(merged, "comments", "total"),
    }
    supabase_request("POST", "score_snapshots", payload=snapshot)
    return True


def configured_creator_ids():
    try:
        with open("config.json", "r", encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError:
        return []
    return config.get("creator_usernames", [])


def main():
    print("Starting Flat.io collection...", flush=True)

    run_row = {
        "started_at": now_utc(),
        "status": "running",
        "scores_collected": 0,
        "creators_collected": 0,
    }
    # Ask PostgREST to return the inserted run id.
    run_response = db.post(
        f"{SUPABASE_URL}/rest/v1/collection_runs",
        params={"select": "id"},
        json=run_row,
        headers={"Prefer": "return=representation"},
        timeout=TIMEOUT,
    )
    if not run_response.ok:
        raise RuntimeError(
            f"Could not create collection_runs row "
            f"(HTTP {run_response.status_code}): {run_response.text[:1500]}"
        )
    run_data = run_response.json()
    if not run_data:
        raise RuntimeError(
            "Supabase did not return a collection run id. "
            "Check that collection_runs has an identity/serial id column."
        )
    run_id = run_data[0]["id"]
    print(f"Created collection run {run_id}.", flush=True)

    creator_identifiers = []
    me_response = flat_get("/me")
    me = me_response.json()
    if not me.get("id"):
        raise RuntimeError(f"Flat /me response has no id: {str(me)[:1000]}")
    creator_identifiers.append(str(me["id"]))

    for identifier in configured_creator_ids():
        if identifier and str(identifier) not in creator_identifiers:
            creator_identifiers.append(str(identifier))

    creator_count = 0
    score_count = 0
    errors = []

    for identifier in creator_identifiers:
        try:
            print(f"Loading creator: {identifier}", flush=True)
            if identifier == str(me["id"]):
                profile = me
            else:
                profile = flat_get(f"/users/{identifier}").json()

            creator_id = save_creator(profile)
            creator_count += 1
            scores = get_public_scores(creator_id)
            print(
                f"Found {len(scores)} public scores for creator {creator_id}.",
                flush=True,
            )

            for score in scores:
                try:
                    if save_score(score, creator_id):
                        score_count += 1
                except Exception as exc:
                    errors.append(f"Score {score.get('id', 'unknown')}: {exc}")

        except Exception as exc:
            errors.append(f"Creator {identifier}: {exc}")

    final_status = "completed" if not errors else "completed_with_errors"
    update = {
        "finished_at": now_utc(),
        "scores_collected": score_count,
        "creators_collected": creator_count,
        "status": final_status,
        "error_message": "\n".join(errors)[:4000] if errors else None,
    }
    supabase_request(
        "PATCH",
        "collection_runs",
        params={"id": f"eq.{run_id}"},
        payload=update,
    )

    print(
        json.dumps(
            {
                "run_id": run_id,
                "status": final_status,
                "creators_collected": creator_count,
                "scores_collected": score_count,
                "errors": errors[:20],
            },
            indent=2,
        ),
        flush=True,
    )

    if creator_count == 0 or errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
