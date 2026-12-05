"""Verify reviewed Instagram candidates and optionally append them to Google Sheets."""
import argparse
from collections import Counter
from datetime import date, datetime, timezone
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
from osm_source import discover_studios
from sheets import DEFAULT_HEADERS, DEFAULT_OTHER_INSTAGRAM_HEADER, Sheets, SheetsError

GOAL = 50_000
HOURLY_LIMIT = 50
MAX_CANDIDATES = 200
SOURCE_BUDGET_SECONDS = 40 * 60
SOURCE_TYPES = {"studio", "directory"}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}


def load_reviewed_queue(environ):
    inline = environ.get("INSTAGRAM_REVIEWED_BATCH", "")
    feed = environ.get("INSTAGRAM_REVIEWED_FEED_URL", "")
    if inline and feed:
        raise SourceError("configure_one_reviewed_source")
    if feed:
        url = urlsplit(feed)
        token = environ.get("INSTAGRAM_REVIEWED_FEED_TOKEN", "")
        if url.scheme != "https" or not url.hostname or url.username or not token:
            raise SourceError("invalid_reviewed_feed")
        inline = read_url(feed, {"Authorization": "Bearer " + token},
                          max_body=512_000, content_type="application/json")
    batch = json.loads(inline) if inline else []
    if not isinstance(batch, list) or len(batch) > MAX_CANDIDATES:
        raise SourceError("invalid_reviewed_batch_size")
    return batch


def reviewed_batch(environ, report=None):
    if report is None:
        report = {"source_errors": Counter()}
    hosts = set(environ.get("INSTAGRAM_ALLOWED_HOSTS", "").lower().split())
    approved_hosts = {
        host for host in hosts - INSTAGRAM_HOSTS
        if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
    }
    report["source_policy"] = {"approved_hosts": len(approved_hosts), "ignored_entries": len(hosts - approved_hosts)}
    try:
        batch = load_reviewed_queue(environ)
    except SourceError as error:
        report["source_errors"][str(error)] += 1
        batch = []
    except (OSError, ValueError, http.client.HTTPException):
        report["source_errors"]["reviewed_queue_unavailable"] += 1
        batch = []
    report["reviewed_queue"] = len(batch)

    if environ.get("INSTAGRAM_ENABLE_WIKIDATA") == "true":
        try:
            discovered, report["wikidata"] = discover(approved_hosts)
        except SourceError as error:
            report["source_errors"][str(error)] += 1
        else:
            batch.extend(discovered[:MAX_CANDIDATES - len(batch)])

    if environ.get("INSTAGRAM_ENABLE_OSM") == "true":
        try:
            report["openstreetmap"] = discover_studios()
        except SourceError as error:
            report["source_errors"][str(error)] += 1
    return batch, Collector(approved_hosts)


def evidence_date(raw):
    value = raw.get("verified_at")
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        verified = date.fromisoformat(value)
    except ValueError:
        return None
    return value if verified <= datetime.now(timezone.utc).date() else None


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
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.fragment
                or parts.hostname.lower() in INSTAGRAM_HOSTS):
            return None
    except ValueError:
        return None
    candidate = {"name": name.strip(), "source_url": url, "instagram_url": instagram}
    if raw.get("verification") == "manual_external":
        verified_at = evidence_date(raw)
        if not verified_at:
            return None
        candidate["verified_at"] = verified_at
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
            if "verified_at" in candidate:
                verified = candidate
            elif urlsplit(candidate["source_url"]).netloc.lower() in collector.allowed_hosts:
                verified = collector.verify(candidate)
            else:
                report["unapproved_domain_skipped"] = report.get("unapproved_domain_skipped", 0) + 1
                continue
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
        if not collector.allowed_hosts:
            check_scheduled_quota(environ, metrics)
            metrics["search_skipped"] = "no_approved_domains"
            return []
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
    batch, collector = reviewed_batch(environ, report)
    discovery_errors = sum(report["source_errors"].values())
    records = select(batch, collector, existing, limit, report)
    report["unprocessed"] = len(batch) - (
        len(records) + report["duplicate"] + report["invalid"] + sum(report["source_errors"].values())
    ) + discovery_errors - report.get("unapproved_domain_skipped", 0)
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
