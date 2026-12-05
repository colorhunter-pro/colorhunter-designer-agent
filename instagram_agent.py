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

from checkpoint import Checkpoint
from overture_source import CANDIDATE_PREFIX, collect as collect_overture
from collector import Collector, SourceError, read_url
from main import normalize_profile
from tavily_source import check_scheduled_quota, discover_portfolios
from wikidata_source import discover
from osm_source import discover_studios
from sheets import DEFAULT_HEADERS, DEFAULT_OTHER_INSTAGRAM_HEADER, Sheets, SheetsError

GOAL = 50_000
DEFAULT_RUN_LIMIT = 50
HOURLY_LIMIT = 50
CANDIDATE_BATCH_SIZE = 50
WRITE_BATCH_SIZE = 5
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
        email, phone = raw.get("email"), raw.get("phone")
        if isinstance(email, str) and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email.strip()) and len(email) <= 254:
            candidate["email"] = email.strip()
        if isinstance(phone, str) and re.fullmatch(r"\+?[0-9][0-9 ().-]{5,30}", phone.strip()):
            digits = re.sub(r"\D", "", phone)
            if 7 <= len(digits) <= 15:
                candidate["phone"] = phone.strip()
    company = raw.get("company")
    if isinstance(company, str) and company.strip():
        candidate["company"] = company.strip()
    return candidate


def select(batch, collector, seen, limit, report, *, deadline=None, on_verified=None, verify=None, on_manual_review=None):
    verify = verify or collector.verify
    records = []
    if deadline is None:
        deadline = time.monotonic() + SOURCE_BUDGET_SECONDS
    for raw in batch:
        if len(records) >= limit or time.monotonic() >= deadline:
            break
        candidate = reviewed_candidate(raw)
        if candidate is None:
            report["invalid"] += 1
            continue
        if on_manual_review and "verified_at" in candidate:
            on_manual_review(raw.get("overture_place_id"), candidate)
        match = seen.match(candidate)
        if match in {"duplicate_instagram", "duplicate_name"}:
            report["duplicate"] += 1
            report["identity_checks"][match] += 1
            continue
        try:
            if "verified_at" in candidate:
                verified = candidate
            elif urlsplit(candidate["source_url"]).netloc.lower() in collector.allowed_hosts:
                verified = verify(candidate)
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
        if on_verified:
            on_verified(verified)
            if report["goal_reached"]:
                break
    return records



def supplement_with_tavily(environ, collector, seen, limit, report, *, on_verified=None, verify=None):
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
            verified = (verify or collector.verify)(candidate, discover_profile=True)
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
        if on_verified:
            on_verified(verified)
            if report["goal_reached"]:
                break
    return records


def run(environ, write, report, row_limit=DEFAULT_RUN_LIMIT):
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
    state_id = environ.get("INSTAGRAM_STATE_SPREADSHEET_ID")
    if state_id and state_id == environ.get("SPREADSHEET_ID"):
        raise SheetsError("checkpoint_requires_separate_spreadsheet")
    state = Checkpoint(state_id, sheets.token, write=write) if state_id else None
    batch, collector = reviewed_batch(environ, report)

    def verify(candidate, **options):
        if state:
            return state.verify(collector, candidate, **options)
        return collector.verify(candidate, **options)

    pending = []
    last_flush = time.monotonic()

    def flush():
        nonlocal last_flush
        if not pending or report["goal_reached"]:
            return
        if state:
            state.flush()
        target_profiles, live_index = sheets.snapshot()
        fresh = [
            record for record in pending
            if live_index.match(record) not in {"duplicate_instagram", "duplicate_name"}
        ]
        report["duplicate_before_write"] = report.get("duplicate_before_write", 0) + len(pending) - len(fresh)
        rows = fresh[:max(0, GOAL - len(target_profiles))]
        if rows:
            # An ambiguous append stops this cycle; the next one re-reads both tabs.
            report["write_status"] = "unconfirmed"
            report["inserted"] += sheets.append_and_verify(rows)
            report["write_status"] = "verified"
        report["goal_reached"] = len(target_profiles) + len(rows) >= GOAL
        pending.clear()
        last_flush = time.monotonic()

    def on_verified(record):
        report["verified"] += 1
        if write:
            pending.append(record)
            if report["verified"] == 1 or len(pending) >= WRITE_BATCH_SIZE or time.monotonic() - last_flush >= 20:
                flush()

    deadline = time.monotonic() + SOURCE_BUDGET_SECONDS
    if state and environ.get("INSTAGRAM_ENABLE_OVERTURE", "true") == "true":
        def accept_overture(record):
            match = existing.match(record)
            if match in {"duplicate_instagram", "duplicate_name"}:
                report["duplicate"] += 1
                report["identity_checks"][match] += 1
                return False
            if match == "studio_match":
                report["identity_checks"][match] += 1
            existing.add(record["name"], record.get("company"), record["instagram_url"])
            on_verified(record)
            return True

        try:
            collect_overture(environ, state, collector.allowed_hosts, verify, accept_overture, report,
                            keep_going=lambda: report["verified"] < limit and not report["goal_reached"]
                            and time.monotonic() < deadline, commit=flush)
        except SourceError as error:
            report["source_errors"][str(error)] += 1
    def record_manual_review(place_id, candidate):
        if not isinstance(place_id, str):
            return
        key = CANDIDATE_PREFIX + place_id
        lead = state.entries.get(key)
        if lead is None or lead["verification_status"] == "confirmed":
            return
        state.put(key, {**lead, "verification_status": "confirmed",
                        "verification_evidence": candidate})
        metrics = report.get("overture", {})
        if "candidates_confirmed" in metrics:
            metrics["candidates_confirmed"] += 1

    before_batch = report["verified"], report["duplicate"]
    discovery_errors = sum(report["source_errors"].values())
    for start in range(0, len(batch), CANDIDATE_BATCH_SIZE):
        if report["goal_reached"] or report["verified"] >= limit or time.monotonic() >= deadline:
            break
        select(batch[start:start+CANDIDATE_BATCH_SIZE], collector, existing, limit - report["verified"], report,
               deadline=deadline, on_verified=on_verified, verify=verify,
               on_manual_review=record_manual_review if state else None)
        flush()
    report["unprocessed"] = len(batch) - (
        report["verified"] - before_batch[0] + report["duplicate"] - before_batch[1] + report["invalid"] + sum(report["source_errors"].values())
    ) + discovery_errors - report.get("unapproved_domain_skipped", 0)
    if environ.get("INSTAGRAM_ENABLE_TAVILY") == "true" and report["verified"] < limit and not report["goal_reached"]:
        supplement_with_tavily(environ, collector, existing, limit - report["verified"], report,
                               on_verified=on_verified, verify=verify)
        flush()
    if state:
        state.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Append and verify rows in the existing tab")
    parser.add_argument("--limit", type=int, default=DEFAULT_RUN_LIMIT, help="Maximum number of verified rows")
    args = parser.parse_args()
    if not 1 <= args.limit <= HOURLY_LIMIT:
        parser.error(f"--limit must be between 1 and {HOURLY_LIMIT}")
    report = {
        "mode": "write" if args.write else "dry-run",
        "inserted": 0, "verified": 0, "invalid": 0, "duplicate": 0, "unprocessed": 0,
        "write_status": "not_attempted", "source_errors": Counter(), "identity_checks": Counter(),
    }
    started = time.monotonic()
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
        elapsed = max(time.monotonic() - started, 0.001)
        report["elapsed_seconds"] = round(elapsed, 2)
        report["verified_per_runtime_hour"] = round(report["verified"] * 3600 / elapsed, 2)
        if "tavily" in report:
            tavily = report["tavily"]
            tavily["verified_per_query"] = round(tavily["verified"] / tavily["completed"], 3) if tavily["completed"] else None
        if report["write_status"] == "unconfirmed":
            report["confirmed_before_unverified_write"] = report["inserted"]
            report["inserted"] = None
        print(json.dumps(report, sort_keys=True))
    return int("error" in report or bool(report["source_errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
