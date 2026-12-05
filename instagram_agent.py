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
from tavily_source import check_scheduled_quota, discover_portfolios
from wikidata_source import discover
from sheets import DEFAULT_HEADERS, DEFAULT_OTHER_INSTAGRAM_HEADER, Sheets, SheetsError

GOAL = 50_000
HOURLY_LIMIT = 50
MAX_CANDIDATES = 200
SOURCE_BUDGET_SECONDS = 40 * 60
SOURCE_TYPES = {"studio", "directory"}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}


def reviewed_batch(environ, report=None):
    inline = environ.get("INSTAGRAM_REVIEWED_BATCH", "")
    feed = environ.get("INSTAGRAM_REVIEWED_FEED_URL", "")
    wikidata = environ.get("INSTAGRAM_ENABLE_WIKIDATA") == "true"
    tavily = environ.get("INSTAGRAM_ENABLE_TAVILY") == "true"
    if (inline and feed) or (not inline and not feed and not wikidata and not tavily):
        raise SourceError("configure_one_reviewed_source")
    if feed:
        url = urlsplit(feed)
        token = environ.get("INSTAGRAM_REVIEWED_FEED_TOKEN", "")
        if url.scheme != "https" or not url.hostname or url.username or not token:
            raise SourceError("invalid_reviewed_feed")
        inline = read_url(feed, {"Authorization": "Bearer " + token},
                          max_body=512_000, content_type="application/json")
    batch = json.loads(inline) if inline else []
    if not isinstance(batch, list) or len(batch) > MAX_CANDIDATES or (not batch and not wikidata and not tavily):
        raise SourceError("invalid_reviewed_batch_size")
    hosts = set(environ.get("INSTAGRAM_ALLOWED_HOSTS", "").lower().split())
    if not hosts or hosts & INSTAGRAM_HOSTS or any(
        not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host) for host in hosts
    ):
        raise SourceError("invalid_source_allowlist")
    if wikidata:
        try:
            discovered, counts = discover(hosts)
        except SourceError as error:
            if report is None or (not batch and not tavily):
                raise
            report["source_errors"][str(error)] += 1
        else:
            if report is not None:
                report["wikidata"] = counts
            # Reserve part of a mixed batch for open-data candidates.
            take = min(len(discovered), MAX_CANDIDATES // 2 if batch else MAX_CANDIDATES)
            batch = discovered[:take] + batch[:MAX_CANDIDATES - take]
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
    candidate = {"name": name.strip(), "source_url": url, "instagram_url": instagram}
    company = raw.get("company")
    if isinstance(company, str) and company.strip():
        candidate["company"] = company.strip()
    return candidate


def select(batch, collector, seen, limit, report):
    records = []
    deadline = time.monotonic() + SOURCE_BUDGET_SECONDS
    for raw in batch:
        if len(records) >= limit or time.monotonic() >= deadline:
            break
        candidate = reviewed_candidate(raw)
        if candidate is None:
            report["invalid"] += 1
            continue
        match = seen.match(candidate)
        if match in {"duplicate_instagram", "duplicate_name"}:
            report["duplicate"] += 1
            report["identity_checks"][match] += 1
            continue
        try:
            verified = collector.verify(candidate)
        except SourceError as error:
            report["source_errors"][str(error)] += 1
            continue
        match = seen.match(verified)
        if match == "duplicate_name":
            report["duplicate"] += 1
            report["identity_checks"][match] += 1
            continue
        if match == "studio_match":
            report["identity_checks"][match] += 1
        records.append(verified)
        seen.add(verified["name"], verified.get("company"), verified["instagram_url"])
    return records



def supplement_with_tavily(environ, collector, seen, limit, report):
    metrics = dict.fromkeys(("attempted", "completed", "reported_credits", "evidence_candidates", "verified"), 0)
    report["tavily"] = metrics
    try:
        batch = discover_portfolios(environ, collector.allowed_hosts, metrics)
    except SourceError as error:
        metrics["error"] = str(error)
        return []
    except (ValueError, KeyError, TypeError, LookupError):
        metrics["error"] = "tavily_invalid_response"
        return []
    records = []
    deadline = time.monotonic() + 8 * 60
    for candidate in batch:
        if len(records) >= limit or time.monotonic() >= deadline:
            break
        try:
            verified = collector.verify(candidate, discover_profile=True)
        except SourceError as error:
            report["source_errors"][str(error)] += 1
            continue
        match = seen.match(verified)
        if match in {"duplicate_instagram", "duplicate_name"}:
            report["duplicate"] += 1
            report["identity_checks"][match] += 1
            continue
        records.append(verified)
        seen.add(verified["name"], None, verified["instagram_url"])
    metrics["verified"] = len(records)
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
    try:
        batch, collector = reviewed_batch(environ, report)
    except SourceError as error:
        if str(error) == "invalid_source_allowlist" and environ.get("INSTAGRAM_ENABLE_TAVILY") == "true":
            metrics = {"attempted": 0, "completed": 0, "reported_credits": 0}
            report["tavily"] = metrics
            try:
                check_scheduled_quota(environ, metrics)
            except SourceError as quota_error:
                metrics["error"] = str(quota_error)
            except (ValueError, KeyError, TypeError, LookupError):
                metrics["error"] = "tavily_invalid_response"
        raise
    discovery_errors = sum(report["source_errors"].values())
    records = select(batch, collector, existing, limit, report)
    report["unprocessed"] = len(batch) - (
        len(records) + report["duplicate"] + report["invalid"] + sum(report["source_errors"].values())
    ) + discovery_errors
    if environ.get("INSTAGRAM_ENABLE_TAVILY") == "true" and len(records) < limit:
        records.extend(supplement_with_tavily(environ, collector, existing, limit - len(records), report))
    report["verified"] = len(records)
    if write and records:
        target_profiles, existing = sheets.snapshot()
        fresh = [record for record in records if existing.match(record) not in {"duplicate_instagram", "duplicate_name"}]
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
        "write_status": "not_attempted", "source_errors": Counter(), "identity_checks": Counter(),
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
