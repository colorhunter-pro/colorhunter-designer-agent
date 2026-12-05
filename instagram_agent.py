"""Verify reviewed Instagram candidates and optionally append them to Google Sheets."""
import argparse
from collections import Counter
import http.client
import json
import os
import re
import time
import urllib.error
from urllib.parse import urlsplit

from collector import Collector, SourceError, read_url
from main import normalize_profile
from sheets import DEFAULT_HEADERS, DEFAULT_OTHER_INSTAGRAM_HEADER, Sheets, SheetsError

GOAL = 50_000
HOURLY_LIMIT = 50
MAX_CANDIDATES = 200
SOURCE_BUDGET_SECONDS = 40 * 60
SOURCE_TYPES = {"studio", "directory"}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}


def reviewed_batch(environ):
    inline = environ.get("INSTAGRAM_REVIEWED_BATCH", "")
    feed = environ.get("INSTAGRAM_REVIEWED_FEED_URL", "")
    if bool(inline) == bool(feed):
        raise SourceError("configure_one_reviewed_source")
    if feed:
        url = urlsplit(feed)
        token = environ.get("INSTAGRAM_REVIEWED_FEED_TOKEN", "")
        if url.scheme != "https" or not url.hostname or url.username or not token:
            raise SourceError("invalid_reviewed_feed")
        inline = read_url(feed, {"Authorization": "Bearer " + token},
                          max_body=512_000, content_type="application/json")
    batch = json.loads(inline)
    if not isinstance(batch, list) or not 1 <= len(batch) <= MAX_CANDIDATES:
        raise SourceError("invalid_reviewed_batch_size")
    hosts = set(environ.get("INSTAGRAM_ALLOWED_HOSTS", "").lower().split())
    if not hosts or hosts & INSTAGRAM_HOSTS or any(
        not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host) for host in hosts
    ):
        raise SourceError("invalid_source_allowlist")
    return batch, Collector(hosts)


def reviewed_candidate(raw):
    if not isinstance(raw, dict):
        return None
    if raw.get("reviewed") is not True:
        return None
    source_type = raw.get("source_type")
    if not isinstance(source_type, str) or source_type not in SOURCE_TYPES:
        return None
    name = raw.get("name")
    url = raw.get("source_url")
    instagram = normalize_profile(raw.get("instagram_url"))
    if not isinstance(name, str) or not name.strip() or not isinstance(url, str) or not instagram:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.fragment:
            return None
    except ValueError:
        return None
    return {"name": name.strip(), "source_url": url, "instagram_url": instagram}


def select(batch, collector, seen, limit, report):
    seen = set(seen)
    records = []
    deadline = time.monotonic() + SOURCE_BUDGET_SECONDS
    for raw in batch:
        if len(records) >= limit or time.monotonic() >= deadline:
            break
        candidate = reviewed_candidate(raw)
        if candidate is None:
            report["invalid"] += 1
            continue
        profile = candidate["instagram_url"]
        if profile in seen:
            report["duplicate"] += 1
            continue
        try:
            records.append(collector.verify(candidate))
        except SourceError as error:
            report["source_errors"][str(error)] += 1
            continue
        seen.add(profile)
    return records


def run(environ, write, report, row_limit=HOURLY_LIMIT):
    sheets = Sheets(
        environ.get("SPREADSHEET_ID", ""),
        environ.get("SHEETS_ACCESS_TOKEN", ""),
        json.loads(environ["INSTAGRAM_HEADERS"]) if environ.get("INSTAGRAM_HEADERS") else DEFAULT_HEADERS,
        environ.get("OTHER_INSTAGRAM_HEADER") or DEFAULT_OTHER_INSTAGRAM_HEADER,
    )
    target_profiles, existing = sheets.snapshot()
    report["target_before"] = len(target_profiles)
    report["goal_reached"] = len(target_profiles) >= GOAL
    limit = min(row_limit, GOAL - len(target_profiles))
    if limit <= 0:
        return
    batch, collector = reviewed_batch(environ)
    records = select(batch, collector, existing, limit, report)
    report["verified"] = len(records)
    report["unprocessed"] = len(batch) - (
        len(records) + report["duplicate"] + report["invalid"] + sum(report["source_errors"].values())
    )
    if write and records:
        target_profiles, existing = sheets.snapshot()
        fresh = [record for record in records if record["instagram_url"] not in existing]
        report["duplicate_before_write"] = len(records) - len(fresh)
        records = fresh[:max(0, GOAL - len(target_profiles))]
        report["goal_reached"] = len(target_profiles) >= GOAL
    if write and records:
        # Never retry an append in the same run. A new run first re-reads both tabs.
        report["write_status"] = "unconfirmed"
        report["inserted"] = sheets.append_and_verify(records)
        report["write_status"] = "verified"
        report["goal_reached"] = len(target_profiles) + report["inserted"] >= GOAL


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Append and verify rows in the existing tab")
    parser.add_argument("--limit", type=int, default=HOURLY_LIMIT, help="Maximum number of verified rows")
    args = parser.parse_args()
    if not 1 <= args.limit <= HOURLY_LIMIT:
        parser.error(f"--limit must be between 1 and {HOURLY_LIMIT}")
    report = {
        "mode": "write" if args.write else "dry-run",
        "inserted": 0, "verified": 0, "invalid": 0, "duplicate": 0, "unprocessed": 0,
        "write_status": "not_attempted", "source_errors": Counter(),
    }
    try:
        run(os.environ, args.write, report, args.limit)
    except (SheetsError, SourceError) as error:
        report["error"] = str(error)
    except urllib.error.HTTPError as error:
        report["error"] = f"api_http_{error.code}"
    except (OSError, http.client.HTTPException):
        report["error"] = "network_error"
    except (ValueError, KeyError, TypeError, LookupError):
        report["error"] = "invalid_configuration_or_api_response"
    finally:
        if report["write_status"] == "unconfirmed":
            report["inserted"] = None
        print(json.dumps(report, sort_keys=True))
    return int("error" in report or bool(report["source_errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
