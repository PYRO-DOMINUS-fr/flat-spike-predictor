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
# Supabase's newer sb_secret_* keys are API gateway keys, not user JWTs.
# Send the key as apikey and let the gateway apply its secret-key privileges.
db.headers.update({
    "apikey": supabase_key,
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
