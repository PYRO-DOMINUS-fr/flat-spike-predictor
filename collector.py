import json
import math
import os
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import requests

FLAT_BASE = "https://api.flat.io/v2"
TIMEOUT = 30

# Keep each hourly run comfortably below Flat's request limits.
MAX_SCORES_PER_CREATOR = int(os.getenv("MAX_SCORES_PER_CREATOR", "100"))
MAX_CREATORS_PER_RUN = int(os.getenv("MAX_CREATORS_PER_RUN", "50"))
MAX_CANDIDATES_PER_RUN = int(os.getenv("MAX_CANDIDATES_PER_RUN", "50"))
MAX_DISCOVERY_SCORES_PER_RUN = int(os.getenv("MAX_DISCOVERY_SCORES_PER_RUN", "10"))
MAX_SCORE_DETAILS_PER_RUN = int(os.getenv("MAX_SCORE_DETAILS_PER_RUN", "100"))

FLAT_MIN_REQUEST_INTERVAL = float(os.getenv("FLAT_MIN_REQUEST_INTERVAL", "0.35"))
FLAT_MAX_RETRIES = int(os.getenv("FLAT_MAX_RETRIES", "5"))
FLAT_BACKOFF_BASE = float(os.getenv("FLAT_BACKOFF_BASE", "2"))
FLAT_BACKOFF_CAP = float(os.getenv("FLAT_BACKOFF_CAP", "90"))

KNOWN_CREATOR_IDS = set()
DISCOVERED_CANDIDATE_IDS = set()
DISCOVERY_SCORES_SCANNED = 0
SCORE_DETAILS_FETCHED = 0
LAST_FLAT_REQUEST_AT = 0.0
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
    "User-Agent": "FlatPublishPredictor/0.5",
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


def _retry_after_seconds(response):
    """Read Retry-After as seconds or an HTTP date."""
    value = response.headers.get("Retry-After") if response is not None else None
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0.0, (when - now()).total_seconds())
        except Exception:
            return None


def flat_get(path, params=None):
    """GET from Flat with global pacing, Retry-After support, and backoff."""
    global LAST_FLAT_REQUEST_AT

    url = path if path.startswith("https://") else f"{FLAT_BASE}{path}"
    last_error = None

    for attempt in range(FLAT_MAX_RETRIES + 1):
        wait_for_spacing = FLAT_MIN_REQUEST_INTERVAL - (time.monotonic() - LAST_FLAT_REQUEST_AT)
        if wait_for_spacing > 0:
            time.sleep(wait_for_spacing)

        try:
            response = flat.get(url, params=params, timeout=TIMEOUT)
            LAST_FLAT_REQUEST_AT = time.monotonic()

            if response.status_code == 429 or response.status_code in (500, 502, 503, 504):
                last_error = requests.HTTPError(
                    f"{response.status_code} from Flat: {response.text[:300]}",
                    response=response,
                )
                if attempt >= FLAT_MAX_RETRIES:
                    raise last_error

                retry_after = _retry_after_seconds(response)
                backoff = min(FLAT_BACKOFF_CAP, FLAT_BACKOFF_BASE * (2 ** attempt))
                delay = max(retry_after or 0.0, backoff)
                print(
                    f"Flat returned HTTP {response.status_code}; "
                    f"retry {attempt + 1}/{FLAT_MAX_RETRIES} in {delay:.1f}s",
                    flush=True,
                )
                time.sleep(delay)
                continue

            response.raise_for_status()
            return response

        except requests.HTTPError:
            raise
        except requests.RequestException as exc:
            last_error = exc
            if attempt >= FLAT_MAX_RETRIES:
                raise
            delay = min(FLAT_BACKOFF_CAP, FLAT_BACKOFF_BASE * (2 ** attempt))
            print(
                f"Flat network error; retry {attempt + 1}/{FLAT_MAX_RETRIES} "
                f"in {delay:.1f}s: {exc}",
                flush=True,
            )
            time.sleep(delay)

    raise last_error or RuntimeError("Flat request failed without an error message.")


def sb(method, table, params=None, payload=None, prefer=None):
    headers = {}
    if prefer:
        headers["Prefer"] = prefer
    response = db.request(
        method,
        f"{SUPABASE_URL}/rest/v1/{table}",
        params=params,
        json=payload,
        headers=headers or None,
        timeout=TIMEOUT,
    )
    if not response.ok:
        raise RuntimeError(
            f"Supabase {method} {table} HTTP {response.status_code}: {response.text[:1200]}"
        )
    return response


def rows(response):
    try:
        data = response.json()
    except ValueError:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("data", "results", "items"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


def next_link(header):
    for part in (header or "").split(","):
        if 'rel="next"' in part:
            match = re.search(r"<([^>]+)>", part)
            if match:
                return match.group(1)
    return None


def get_scores(user_id):
    url = f"{FLAT_BASE}/users/{quote(str(user_id), safe='')}/scores"
    result, params = [], None
    while url and len(result) < MAX_SCORES_PER_CREATOR:
        response = flat_get(url, params)
        result.extend(rows(response))
        url, params = next_link(response.headers.get("Link")), None
    return result[:MAX_SCORES_PER_CREATOR]


def val(obj, *keys):
    for key in keys:
        if isinstance(obj, dict) and obj.get(key) is not None:
            return obj[key]
    return None


def stat(score, name, period="total"):
    value = score.get(name)
    if isinstance(value, dict):
        return value.get(period)
    if isinstance(value, (int, float)) and period == "total":
        return value
    return None


def upsert(table, payload, conflict):
    sb(
        "POST",
        table,
        {"on_conflict": conflict},
        payload,
        "resolution=merge-duplicates,return=minimal",
    )


def is_transient_error(exc):
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return (
        status == 429
        or (status is not None and status >= 500)
        or isinstance(exc, requests.RequestException)
    )


def register_candidate(identifier, source, username=None, source_url=None):
    """Queue a creator once without resetting an existing candidate's status."""
    identifier = str(identifier or "").strip()
    if (
        not identifier
        or identifier in KNOWN_CREATOR_IDS
        or identifier in DISCOVERED_CANDIDATE_IDS
    ):
        return False

    payload = {
        "creator_id": identifier,
        "username": str(username or identifier).strip(),
        "source": source,
        "source_url": source_url,
        "last_seen": iso(),
        "status": "pending",
    }
    sb(
        "POST",
        "discovery_candidates",
        {"on_conflict": "creator_id"},
        payload,
        "resolution=ignore-duplicates,return=minimal",
    )
    DISCOVERED_CANDIDATE_IDS.add(identifier)
    return True


def _person_records(value):
    if isinstance(value, dict):
        if isinstance(value.get("user"), dict):
            return [value["user"]]
        if value.get("id"):
            return [value]
        return []
    if isinstance(value, list):
        people = []
        for item in value:
            people.extend(_person_records(item))
        return people
    return []


def discover_score_people(score, score_id, owning_creator_id):
    possible_fields = ("user", "owner", "creator", "collaborators", "users")
    found = 0
    for field in possible_fields:
        for person in _person_records(score.get(field)):
            person_id = person.get("id") or person.get("_id")
            if not person_id or str(person_id) == str(owning_creator_id):
                continue
            username = person.get("username") or person.get("name") or str(person_id)
            if register_candidate(
                person_id,
                f"score_metadata:{score_id}",
                username=username,
                source_url=f"https://flat.io/score/{score_id}",
            ):
                found += 1
    return found


def discover_score_collaborators(score_id, owning_creator_id):
    try:
        response = flat_get(f"/scores/{quote(str(score_id), safe='')}/collaborators")
        found = 0
        for person in _person_records(rows(response)):
            person_id = person.get("id") or person.get("_id")
            if not person_id or str(person_id) == str(owning_creator_id):
                continue
            username = person.get("username") or person.get("name") or str(person_id)
            if register_candidate(
                person_id,
                f"score_collaborator:{score_id}",
                username=username,
                source_url=f"https://flat.io/score/{score_id}",
            ):
                found += 1
        return found
    except requests.HTTPError as exc:
        status = getattr(exc.response, "status_code", None)
        if status not in (401, 403, 404):
            print(f"Collaborator discovery deferred for {score_id}: {exc}", flush=True)
        return 0
    except Exception as exc:
        print(f"Collaborator discovery skipped for {score_id}: {exc}", flush=True)
        return 0


def save_creator(profile, source="authenticated_account"):
    creator_id = str(profile["id"])
    upsert("creators", {
        "id": creator_id,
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
    return creator_id


def resolve_profile(identifier):
    response = flat_get(f"/users/{quote(str(identifier), safe='')}")
    return response.json()


def score_needs_details(score):
    """Only spend a detail request when the score-list result lacks useful fields."""
    metric_names = ("views", "likes", "plays", "comments")
    has_any_metric = any(stat(score, name, "total") is not None for name in metric_names)
    has_title = val(score, "title", "name") is not None
    return not has_any_metric or not has_title


def save_score(score, creator_id, warnings):
    global SCORE_DETAILS_FETCHED

    score_id = score.get("id")
    if not score_id:
        return False

    full = dict(score)

    # The user-score listing already contains much of the useful data. Avoid
    # a detail request for every score; enrich only a limited number per run.
    if score_needs_details(score) and SCORE_DETAILS_FETCHED < MAX_SCORE_DETAILS_PER_RUN:
        try:
            details = flat_get(f"/scores/{quote(str(score_id), safe='')}")
            SCORE_DETAILS_FETCHED += 1
            detail_data = details.json()
            if isinstance(detail_data, dict):
                full.update(detail_data)
        except Exception as exc:
            warnings.append(f"Score detail deferred {score_id}: {exc}")

    discover_score_people(full, score_id, creator_id)

    upsert("scores", {
        "id": str(score_id),
        "creator_id": creator_id,
        "title": val(full, "title", "name"),
        "description": full.get("description"),
        "genre": val(full, "genre", "category"),
        "created_at": val(full, "creationDate", "createdAt", "created_at"),
        "last_updated": iso(),
    }, "id")

    snapshot = {
        "score_id": str(score_id),
        "collected_at": iso(),
        "views_total": stat(full, "views", "total"),
        "views_weekly": stat(full, "views", "weekly"),
        "views_monthly": stat(full, "views", "monthly"),
        "likes_total": stat(full, "likes", "total"),
        "plays_total": stat(full, "plays", "total"),
        "comments_total": stat(full, "comments", "total"),
    }

    # Do not create empty snapshots that could be mistaken for zero activity.
    metric_values = [
        snapshot["views_total"],
        snapshot["likes_total"],
        snapshot["plays_total"],
        snapshot["comments_total"],
    ]
    if any(value is not None for value in metric_values):
        sb("POST", "score_snapshots", payload=snapshot)

    return True


def load_registered_creators():
    response = sb("GET", "creators", {
        "select": "id,username,is_active",
        "is_active": "eq.true",
        "order": "last_updated.asc",
        "limit": str(MAX_CREATORS_PER_RUN),
    })
    return rows(response)


def process_discovery_candidates(warnings):
    candidates = rows(sb("GET", "discovery_candidates", {
        "select": "creator_id,username,source,status",
        "status": "eq.pending",
        "order": "first_seen.asc",
        "limit": str(MAX_CANDIDATES_PER_RUN),
    }))

    accepted = 0
    for candidate in candidates:
        identifier = candidate.get("creator_id") or candidate.get("username")
        try:
            profile = resolve_profile(identifier)
            if not profile.get("id"):
                raise RuntimeError("User lookup returned no ID")

            creator_id = save_creator(profile, candidate.get("source") or "discovery_candidate")
            sb(
                "PATCH",
                "discovery_candidates",
                {"creator_id": f"eq.{candidate['creator_id']}"},
                {"status": "accepted", "processed_at": iso()},
            )
            accepted += 1
            print(f"Registered discovered creator {creator_id}", flush=True)

        except Exception as exc:
            if is_transient_error(exc):
                warnings.append(f"Candidate temporarily deferred {identifier}: {exc}")
                update = {"status": "pending", "notes": str(exc)[:500]}
                print(f"Discovery candidate {identifier} will retry: {exc}", flush=True)
            else:
                update = {
                    "status": "failed",
                    "processed_at": iso(),
                    "notes": str(exc)[:500],
                }
                print(f"Discovery candidate {identifier} failed: {exc}", flush=True)

            sb(
                "PATCH",
                "discovery_candidates",
                {"creator_id": f"eq.{candidate['creator_id']}"},
                update,
            )

    return accepted


def add_configured_candidates():
    for name in DISCOVERY_USERNAMES:
        register_candidate(name, "config.json")


def aggregate_community():
    scores = rows(sb("GET", "scores", {
        "select": "id,creator_id",
        "limit": "5000",
    }))

    view_deltas, like_deltas, play_deltas, comment_deltas = [], [], [], []

    for score in scores:
        score_id = score["id"]
        snapshots = rows(sb("GET", "score_snapshots", {
            "select": "collected_at,views_total,likes_total,plays_total,comments_total",
            "score_id": f"eq.{score_id}",
            "order": "collected_at.desc",
            "limit": "2",
        }))
        if len(snapshots) < 2:
            continue

        newer, older = snapshots[0], snapshots[1]
        for field, target in (
            ("views_total", view_deltas),
            ("likes_total", like_deltas),
            ("plays_total", play_deltas),
            ("comments_total", comment_deltas),
        ):
            current, previous = newer.get(field), older.get(field)
            if current is not None and previous is not None:
                target.append(max(0, int(current) - int(previous)))

    if not view_deltas:
        print("Community aggregate skipped: not enough paired view snapshots yet.", flush=True)
        return

    ordered = sorted(view_deltas)
    median = statistics.median(ordered)
    p90 = ordered[min(len(ordered) - 1, math.ceil(0.9 * len(ordered)) - 1)]
    hour = now().replace(minute=0, second=0, microsecond=0)

    payload = {
        "hour": iso(hour),
        "creators_sampled": len({
            score.get("creator_id") for score in scores if score.get("creator_id")
        }),
        "scores_sampled": len(view_deltas),
        "views_delta": sum(view_deltas),
        "likes_delta": sum(like_deltas),
        "plays_delta": sum(play_deltas),
        "comments_delta": sum(comment_deltas),
        "median_view_growth": float(median),
        "p90_view_growth": float(p90),
    }

    upsert("hourly_community_stats", payload, "hour")
    print(
        f"Community sample: {len(view_deltas)} scores, "
        f"{sum(view_deltas)} views gained.",
        flush=True,
    )


def main():
    global DISCOVERY_SCORES_SCANNED

    print("Starting Flat community collection v0.5", flush=True)
    print(
        f"Limits: creators={MAX_CREATORS_PER_RUN}, "
        f"candidates={MAX_CANDIDATES_PER_RUN}, "
        f"score_details={MAX_SCORE_DETAILS_PER_RUN}, "
        f"request_spacing={FLAT_MIN_REQUEST_INTERVAL:.2f}s",
        flush=True,
    )

    run_response = db.post(
        f"{SUPABASE_URL}/rest/v1/collection_runs",
        params={"select": "id"},
        json={
            "started_at": iso(),
            "status": "running",
            "scores_collected": 0,
            "creators_collected": 0,
        },
        headers={"Prefer": "return=representation"},
        timeout=TIMEOUT,
    )
    if not run_response.ok:
        raise RuntimeError(
            f"Cannot create collection run: HTTP {run_response.status_code}: "
            f"{run_response.text[:1000]}"
        )

    run_id = run_response.json()[0]["id"]
    warnings = []
    fatal_errors = []
    creators_count = 0
    score_count = 0
    discovered = 0

    try:
        me = flat_get("/me").json()
        save_creator(me, "authenticated_account")
        creators_count += 1

        registered = load_registered_creators()
        KNOWN_CREATOR_IDS.update(
            str(item["id"]) for item in registered if item.get("id")
        )
        KNOWN_CREATOR_IDS.add(str(me["id"]))

        add_configured_candidates()
        discovered = process_discovery_candidates(warnings)
        print(f"New creators registered from candidate queue: {discovered}", flush=True)

        registered = load_registered_creators()
        creator_ids = list(dict.fromkeys(
            str(item["id"]) for item in registered if item.get("id")
        ))
        if str(me["id"]) not in creator_ids:
            creator_ids.insert(0, str(me["id"]))

        for creator_id in creator_ids[:MAX_CREATORS_PER_RUN]:
            try:
                profile = me if creator_id == str(me["id"]) else resolve_profile(creator_id)
                save_creator(profile, "registered_creator")
                creators_count += 1

                score_list = get_scores(creator_id)
                print(f"{creator_id}: {len(score_list)} public scores", flush=True)

                # Collaborator discovery is intentionally sampled, not run for
                # every score on every hourly collection.
                for score in score_list:
                    score_id = score.get("id")
                    if score_id and DISCOVERY_SCORES_SCANNED < MAX_DISCOVERY_SCORES_PER_RUN:
                        discover_score_collaborators(score_id, creator_id)
                        DISCOVERY_SCORES_SCANNED += 1

                for score in score_list:
                    try:
                        if save_score(score, creator_id, warnings):
                            score_count += 1
                    except Exception as exc:
                        if is_transient_error(exc):
                            warnings.append(f"Score deferred {score.get('id')}: {exc}")
                        else:
                            warnings.append(f"Score skipped {score.get('id')}: {exc}")

            except Exception as exc:
                if is_transient_error(exc):
                    warnings.append(f"Creator temporarily deferred {creator_id}: {exc}")
                else:
                    warnings.append(f"Creator skipped {creator_id}: {exc}")

        aggregate_community()

        # Partial collection is still a successful run. The warning list is
        # saved and printed, while the workflow continues to analytics.
        final_status = "completed_with_warnings" if warnings else "completed"
        sb("PATCH", "collection_runs", {"id": f"eq.{run_id}"}, {
            "finished_at": iso(),
            "scores_collected": score_count,
            "creators_collected": creators_count,
            "status": final_status,
            "error_message": "\n".join(warnings)[:4000] if warnings else None,
        })

        print(json.dumps({
            "run_id": run_id,
            "status": final_status,
            "creators_collected": creators_count,
            "scores_collected": score_count,
            "new_creators_registered": discovered,
            "collaborator_scores_scanned": DISCOVERY_SCORES_SCANNED,
            "score_details_fetched": SCORE_DETAILS_FETCHED,
            "warnings_count": len(warnings),
            "warnings": warnings[:20],
        }, indent=2), flush=True)

        if fatal_errors:
            sys.exit(1)

    except Exception as exc:
        sb("PATCH", "collection_runs", {"id": f"eq.{run_id}"}, {
            "finished_at": iso(),
            "status": "failed",
            "error_message": str(exc)[:4000],
        })
        raise


if __name__ == "__main__":
    main()
