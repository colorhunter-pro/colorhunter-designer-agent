"""Validate an authorized JSON export without writing personal data to logs."""
import argparse
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

def normalize_profile(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value.strip())
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc.lower() not in ("instagram.com", "www.instagram.com"):
        return None
    name = url.path.strip("/").lower()
    if not re.fullmatch(r"[a-z0-9._]{1,30}", name) or name in {"p", "reel", "reels", "explore", "accounts", "stories", "direct"}:
        return None
    return "https://www.instagram.com/" + name + "/"

def validate(records, existing=()):
    seen = {normalize_profile(v) for v in existing}
    accepted = []
    counts = {"accepted": 0, "duplicate": 0, "invalid": 0}
    for record in records:
        if not isinstance(record, dict):
            counts["invalid"] += 1
            continue
        profile = normalize_profile(record.get("instagram_url"))
        if not profile or not record.get("name") or not record.get("source_url"):
            counts["invalid"] += 1
            continue
        if profile in seen:
            counts["duplicate"] += 1
            continue
        seen.add(profile)
        accepted.append({**record, "instagram_url": profile})
        counts["accepted"] += 1
    return accepted, counts

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Authorized JSON array of professional profiles")
    args = parser.parse_args()
    records = json.loads(args.input.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        parser.error("Expected a JSON array")
    _, counts = validate(records)
    print(json.dumps({"mode": "dry-run", "inserted": 0, **counts}))

if __name__ == "__main__":
    main()
