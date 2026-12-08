"""Verify reviewed Instagram candidates and optionally append them to Google Sheets."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
import http.client
import json
import os
import re
import time
import urllib.error
from urllib.parse import unquote, urlsplit

from awards_source import collect_awards
from candidate_import import MEDIA_TYPES, load_candidate_file, parse_candidates
from checkpoint import Checkpoint, CollectionContinuity, CollectionVolume, EvidenceCache
from overture_source import CANDIDATE_PREFIX, collect as collect_overture, current_release
from city_catalogs import collect_city_catalogs
from identity import DUPLICATES
from geography import PROFESSION, publishable, russian_address
from collector import Collector, SourceError, read_url
from main import normalize_profile
from official_sites import blocked_policy_hosts, collect_official_sites
from site_policy import collect_policy_sites
from professional_directory import public_url
from regional_collection import collect_open_channels, collect_regions
from tavily_source import collect_city_leads, discover_portfolios
from wikidata_source import discover
from osm_source import discover_studios
from sheets import DEFAULT_HEADERS, DEFAULT_OTHER_INSTAGRAM_HEADER, Sheets, SheetsError

FIRST_MILESTONE = 50_000
HOURLY_TARGET = 50
DAILY_TARGET = 1200
CANDIDATE_BATCH_SIZE = 50
WRITE_BATCH_SIZE = 50
SOURCE_BUDGET_SECONDS = 40 * 60
SOURCE_TYPES = {"studio", "directory"}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}


def load_reviewed_queue(environ, candidates_path=None):
    inline = environ.get("INSTAGRAM_REVIEWED_BATCH", "")
    feed = environ.get("INSTAGRAM_REVIEWED_FEED_URL", "")
    if sum(bool(value) for value in (inline, feed, candidates_path)) > 1:
        raise SourceError("configure_one_reviewed_source")
    if candidates_path:
        return load_candidate_file(candidates_path)
    media_type = environ.get("INSTAGRAM_REVIEWED_FEED_MEDIA_TYPE") or "application/json"
    if feed:
        url = urlsplit(feed)
        token = environ.get("INSTAGRAM_REVIEWED_FEED_TOKEN", "")
        if url.scheme != "https" or not url.hostname or url.username or not token:
            raise SourceError("invalid_reviewed_feed")
        if media_type not in MEDIA_TYPES:
            raise SourceError("invalid_reviewed_feed_format")
        body = read_url(feed, {"Authorization": "Bearer " + token},
                        max_body=512_000, content_type=media_type)
        return parse_candidates(body, MEDIA_TYPES[media_type])
    return parse_candidates(inline, "json") if inline else []


def reviewed_batch(environ, report=None, *, tavily_audit=None, regional=False):
    if report is None:
        report = {"source_errors": Counter()}
    hosts = set(environ.get("INSTAGRAM_ALLOWED_HOSTS", "").lower().split())
    approved_hosts = {
        host for host in hosts - INSTAGRAM_HOSTS
        if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
    }
    report["source_policy"] = {"approved_hosts": len(approved_hosts), "ignored_entries": len(hosts - approved_hosts)}
    jobs = {"reviewed_queue": (load_reviewed_queue, (environ,))}
    if not regional and environ.get("INSTAGRAM_ENABLE_WIKIDATA") == "true":
        jobs["wikidata"] = lambda: discover(approved_hosts, public_directory=True), ()
    if not regional and environ.get("INSTAGRAM_ENABLE_OSM") == "true":
        jobs["openstreetmap"] = lambda: discover_studios(include_candidates=True, public_directory=True), ()
    if environ.get("GITHUB_EVENT_NAME") != "schedule" and environ.get("INSTAGRAM_ENABLE_TAVILY") == "true":
        jobs["tavily"] = tavily_candidates, (environ, approved_hosts, tavily_audit)

    batch = []
    automatic = {}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(function, *args) for name, (function, args) in jobs.items()}
        for name, future in futures.items():
            try:
                result = future.result()
            except SourceError as error:
                report["source_errors"][str(error)] += 1
                continue
            except (OSError, ValueError, http.client.HTTPException):
                report["source_errors"][name + "_unavailable"] += 1
                continue
            if name == "reviewed_queue":
                batch.extend(result)
                report[name] = len(result)
            else:
                candidates, report[name] = result
                automatic[name] = candidates
    return batch, Collector(approved_hosts), automatic


def tavily_candidates(environ, hosts, audit_rows=None):
    metrics = dict.fromkeys(("attempted", "completed", "reported_credits", "evidence_candidates", "verified"), 0)
    try:
        if audit_rows is not None:
            return discover_portfolios(environ, hosts, metrics, audit_rows=audit_rows), metrics
        return discover_portfolios(environ, hosts, metrics), metrics
    except SourceError as error:
        metrics["error"] = str(error)
    except (ValueError, KeyError, TypeError, LookupError):
        metrics["error"] = "tavily_invalid_response"
    return [], metrics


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
    source_type = raw.get("source_type") or "directory"
    if not isinstance(source_type, str) or source_type not in SOURCE_TYPES:
        return None
    name = raw.get("name")
    company = raw.get("company")
    studio_only = (not isinstance(name, str) or not name.strip()) and isinstance(company, str) and bool(company.strip())
    if studio_only:
        name = company
    url = raw.get("source_url")
    instagram = normalize_profile(raw.get("instagram_url"))
    if not isinstance(name, str) or not name.strip() or not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.fragment
                or parts.hostname.lower() in INSTAGRAM_HOSTS):
            return None
    except ValueError:
        return None
    candidate = {"name": name.strip(), "source_url": url}
    if studio_only:
        candidate["_studio"] = True
    if instagram:
        candidate["instagram_url"] = instagram
    if raw.get("verification") == "manual_external":
        city = russian_address(raw.get("country"), raw.get("city"), raw.get("region"))
        specialization = raw.get("specialization")
        if city and isinstance(specialization, str) and PROFESSION.search(specialization):
            candidate.update(city=city, _geography="RU", specialization=specialization)
            region = raw.get("region")
            if isinstance(region, str) and region.strip():
                candidate["source_note"] = url + " | Регион: " + " ".join(region.split())
        if raw.get("verified_at") and not evidence_date(raw):
            return None
        if verified_at := evidence_date(raw):
            candidate["verified_at"] = verified_at
        else:
            candidate["_already_verified"] = True
        contacts = {field: raw[field] for field in ("email", "phone") if isinstance(raw.get(field), str)}
        if contacts:
            candidate["_reviewed_contacts"] = contacts
        followers = raw.get("followers")
        if type(followers) is int and 0 <= followers <= 10**12:
            candidate["followers"] = followers
    if isinstance(company, str) and company.strip():
        candidate["company"] = company.strip()
    if website := public_url(raw.get("website")):
        candidate["website"] = website
    return candidate


REVIEW_QUEUE_HEADERS = [
    "Статус", "Имя и фамилия", "Студия", "Instagram", "URL доказательства",
    "Дата проверки", "Тип источника", "URL зацепки", "Заметка проверки",
]


def load_sheet_review_queue(state_id, token):
    queue = Sheets(state_id, token, DEFAULT_HEADERS, DEFAULT_OTHER_INSTAGRAM_HEADER)
    rows = queue.values("Ручная проверка", "A1:N")
    if not rows or rows[0][:9] != REVIEW_QUEUE_HEADERS:
        raise SheetsError("invalid_manual_review_queue_headers")
    batch = []
    for row in rows[1:]:
        if not row:
            continue
        if row[0] != "Подтверждена":
            continue
        padded = row + [""] * (len(REVIEW_QUEUE_HEADERS) - len(row))
        _, name, company, profile, source, verified_at, source_type, _, note = padded[:9]
        candidate = {
            "reviewed": True, "verification": "manual_external", "name": name,
            "company": company, "instagram_url": profile, "source_url": source,
            "verified_at": verified_at, "source_type": source_type,
        }
        if isinstance(note, str) and note.startswith("Регион: "):
            candidate["region"] = note.removeprefix("Регион: ").partition(" | ")[0].strip()
        for label, field in (("Страна", "country"), ("Город или регион", "city"), ("Специализация", "specialization")):
            if label in rows[0]:
                idx = rows[0].index(label)
                if idx < len(row):
                    candidate[field] = row[idx]
        if reviewed_candidate(candidate) is None:
            raise SheetsError("invalid_approved_queue_row")
        batch.append(candidate)
    return batch


def select(batch, collector, seen, limit, report, *, deadline=None, on_verified=None, verify=None, on_manual_review=None, qualify=None):
    verify = verify or collector.verify
    records = []
    if deadline is None:
        deadline = time.monotonic() + SOURCE_BUDGET_SECONDS
    for raw in batch:
        if (limit is not None and len(records) >= limit) or time.monotonic() >= deadline:
            break
        report["reviewed_processed"] = report.get("reviewed_processed", 0) + 1
        candidate = reviewed_candidate(raw)
        if candidate is None:
            report["invalid"] += 1
            continue
        match = seen.match(candidate)
        if match in DUPLICATES:
            report["duplicate"] += 1
            report["identity_checks"][match] += 1
            continue
        try:
            if candidate.get("_already_verified") or "verified_at" in candidate:
                verified = candidate
            elif urlsplit(candidate["source_url"]).netloc.lower() in collector.allowed_hosts:
                verified = verify(candidate, optional_profile=True)
            else:
                report["unapproved_domain_skipped"] = report.get("unapproved_domain_skipped", 0) + 1
                continue
        except SourceError as error:
            report["source_errors"][str(error)] += 1
            continue
        if qualify and not qualify(verified):
            continue
        if on_manual_review and "verified_at" in candidate:
            on_manual_review(raw.get("overture_place_id"), verified)
        verified = {**verified, **enrich_contacts(verified)}
        match = seen.match(verified)
        if match in DUPLICATES:
            report["duplicate"] += 1
            report["identity_checks"][match] += 1
            continue
        if match == "studio_match":
            report["identity_checks"][match] += 1
        records.append(verified)
        seen.add_record(verified)
        if on_verified:
            on_verified(verified)
    return records



def enrich_contacts(record):
    """Second pass over evidence already collected for a verified profile."""
    result = {field: value for field, value in record.items() if not field.startswith("_")}
    options = {"email": set(), "phone": set()}
    for field, value in record.get("_reviewed_contacts", {}).items():
        options[field].add(value.strip())
    for link in record.get("_contact_links", ()):
        scheme, _, value = link.partition(":")
        field = "email" if scheme.lower() == "mailto" else "phone"
        options[field].add(unquote(value.partition("?")[0]).strip())
    for field, values in options.items():
        if len(values) != 1:
            continue
        value = next(iter(values))
        if field == "email" and len(value) <= 254 and re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", value):
            result[field] = value
        elif (field == "phone" and re.fullmatch(r"\+?[0-9][0-9 ().-]{5,30}", value)
              and 7 <= len(re.sub(r"\D", "", value)) <= 15):
            result[field] = value
    return result


def run(environ, write, report, row_limit=None, *, tavily_audit=None, candidates_path=None):
    budget = int(environ.get("INSTAGRAM_SOURCE_BUDGET_SECONDS") or SOURCE_BUDGET_SECONDS)
    if not 30 <= budget <= SOURCE_BUDGET_SECONDS:
        raise SourceError("invalid_source_budget_seconds")
    report["source_budget_seconds"] = budget
    deadline = time.monotonic() + budget
    sheets = Sheets(
        environ.get("SPREADSHEET_ID", ""),
        environ.get("SHEETS_ACCESS_TOKEN", ""),
        json.loads(environ["INSTAGRAM_HEADERS"]) if environ.get("INSTAGRAM_HEADERS") else DEFAULT_HEADERS,
        environ.get("OTHER_INSTAGRAM_HEADER") or DEFAULT_OTHER_INSTAGRAM_HEADER,
    )
    target_profiles, existing = sheets.snapshot()
    target_count = existing.target_count if existing.target_count is not None else len(target_profiles)
    report["target_before"] = target_count
    report["first_milestone_reached"] = target_count >= FIRST_MILESTONE
    report["run_target"] = HOURLY_TARGET
    if row_limit is not None:
        report["diagnostic_limit"] = row_limit
    state_id = environ.get("INSTAGRAM_STATE_SPREADSHEET_ID")
    if state_id and state_id == environ.get("SPREADSHEET_ID"):
        raise SheetsError("checkpoint_requires_separate_spreadsheet")
    queue_only = environ.get("INSTAGRAM_IMPORT_REVIEW_QUEUE") == "true"
    scheduled = environ.get("GITHUB_EVENT_NAME") == "schedule"
    run_id = environ.get("GITHUB_RUN_ID")
    continuity = None
    if candidates_path:
        if queue_only:
            raise SourceError("configure_one_reviewed_source")
        batch = load_reviewed_queue(environ, candidates_path)
        collector, automatic, state = Collector(set()), {}, None
        queue_only = True
        report["reviewed_queue"] = len(batch)
    elif queue_only:
        if not state_id:
            raise SheetsError("manual_review_queue_requires_state_spreadsheet")
        batch = load_sheet_review_queue(state_id, sheets.token)
        collector, automatic, state = Collector(set()), {}, None
    else:
        state = Checkpoint(state_id, sheets.token, write=write) if state_id else None
        if (state and write and run_id and environ.get("GITHUB_EVENT_NAME") in {"schedule", "workflow_dispatch"}
                and environ.get("INSTAGRAM_ENABLE_TAVILY") != "true"):
            continuity = CollectionContinuity(state, run_id, scheduled, int(time.time()), HOURLY_TARGET)
            if continuity.already_completed():
                report["schedule_skipped"] = True
                return
        batch, collector, automatic = reviewed_batch(
            environ, report, tavily_audit=tavily_audit, regional=state is not None
        )
        if state and write and environ.get("INSTAGRAM_ENABLE_APPROVED_QUEUE") == "true":
            batch.extend(load_sheet_review_queue(state_id, sheets.token))
            report["reviewed_queue"] = len(batch)
        blockers = blocked_policy_hosts(state)
        collector.allowed_hosts = {
            host for host in collector.allowed_hosts if host.removeprefix("www.") not in blockers
        }

    if (state and environ.get("INSTAGRAM_ENABLE_OVERTURE", "true") == "true"
            and environ.get("INSTAGRAM_OVERTURE_RELEASE") == "auto"):
        environ = {**environ, "INSTAGRAM_OVERTURE_RELEASE": current_release()}
        report["overture_release"] = environ["INSTAGRAM_OVERTURE_RELEASE"]

    volume = None
    if state and write and scheduled and run_id:
        volume = CollectionVolume(state, run_id)

    def report_volume():
        if volume:
            now = int(time.time())
            report["confirmed_scheduled_60m"] = volume.last_hour(now)
            report["confirmed_scheduled_24h"] = volume.last_day(now)
            report["daily_shortfall"] = max(0, DAILY_TARGET - report["confirmed_scheduled_24h"])
            report["daily_target_met"] = report["daily_shortfall"] == 0

    report_volume()
    evidence_cache = EvidenceCache(state, queue_review=write)
    report["evidence_cache"] = evidence_cache.metrics
    report["source_http_requests"] = collector.requests

    def verify(candidate, **options):
        return evidence_cache.verify(collector, candidate, **options)

    pending = []
    last_flush = time.monotonic()

    def flush():
        nonlocal last_flush
        if not pending:
            return
        if state:
            state.flush()
        target_profiles, live_index = sheets.snapshot()
        target_count = live_index.target_count if live_index.target_count is not None else len(target_profiles)
        fresh = []
        for record in pending:
            if live_index.match(record) not in DUPLICATES:
                fresh.append(record)
                live_index.add_record(record)
        report["duplicate_before_write"] = report.get("duplicate_before_write", 0) + len(pending) - len(fresh)
        rows = [enrich_contacts(record) for record in fresh]
        if rows:
            # An ambiguous append stops this cycle; the next one re-reads both tabs.
            report["write_status"] = "unconfirmed"
            confirmed = sheets.append_and_verify(rows)
            report["inserted"] += confirmed
            for record in fresh:
                if channel := record.get("_channel"):
                    by_channel = report.setdefault("confirmed_by_channel", Counter())
                    by_channel[channel] += 1
                    if channel in report.get("open_channels", {}):
                        report["open_channels"][channel]["inserted"] += 1
            report["write_status"] = "verified"
            if volume:
                volume.record(confirmed, int(time.time()))
                report_volume()
            report["target_after_confirmed"] = target_count + len(rows)
        report["first_milestone_reached"] = target_count + len(rows) >= FIRST_MILESTONE
        pending.clear()
        last_flush = time.monotonic()

    def on_verified(record):
        report["verified"] += 1
        if write:
            pending.append(record)
            if len(pending) >= WRITE_BATCH_SIZE or time.monotonic() - last_flush >= 20:
                flush()

    def remaining():
        if row_limit is None:
            return None
        used = report["inserted"] + len(pending) if write else report["verified"]
        return row_limit - used

    def keep_going():
        left = remaining()
        return (left is None or left > 0) and time.monotonic() < deadline

    def qualify(record):
        if publishable(record):
            return True
        report["source_errors"]["geography_or_specialization_unconfirmed"] += 1
        return False

    def accept(record):
        if not qualify(record):
            return False
        record = {**record, **enrich_contacts(record)}
        match = existing.match(record)
        if match in DUPLICATES:
            report["duplicate"] += 1
            report["identity_checks"][match] += 1
            return False
        if match == "studio_match":
            report["identity_checks"][match] += 1
        existing.add_record(record)
        on_verified(record)
        return True

    reviews = {}

    def record_manual_review(place_id, candidate):
        if isinstance(place_id, str):
            reviews[CANDIDATE_PREFIX + place_id] = candidate

    for start in range(0, len(batch), CANDIDATE_BATCH_SIZE):
        if not keep_going():
            break
        select(batch[start:start+CANDIDATE_BATCH_SIZE], collector, existing, remaining(), report,
               deadline=deadline, on_verified=on_verified, verify=verify,
               on_manual_review=record_manual_review if state else None, qualify=qualify)
        flush()
    report["unprocessed"] = len(batch) - report.get("reviewed_processed", 0)
    if state:
        for key, candidate in reviews.items():
            lead = state.entries.get(key)
            if lead and lead["verification_status"] != "confirmed":
                state.put(key, {**lead, "verification_status": "confirmed",
                                "verification_evidence": enrich_contacts(candidate)})
    for source in ("wikidata", "openstreetmap"):
        for record in automatic.pop(source, []):
            if not keep_going():
                break
            if record.get("_open_data") and accept(record):
                report[source]["verified"] = report[source].get("verified", 0) + 1
    flush()
    def guarded(label, collect, *args, **kwargs):
        try:
            collect(*args, **kwargs)
        except SourceError as error:
            report["source_errors"][f"{label}:{error}"] += 1

    recovery = continuity is not None and continuity.empty_before >= 2
    approved_hosts = environ.get("INSTAGRAM_OFFICIAL_ALLOWED_HOSTS", "").lower().split()
    controls = dict(keep_going=keep_going, accept=accept, commit=flush)
    if not queue_only and write and state and environ.get("INSTAGRAM_ENABLE_TAVILY_CITIES") == "true":
        metrics = report["tavily_city_search"] = {}
        guarded("tavily_city_search", collect_city_leads, environ, state, metrics)
    if not queue_only and state and environ.get("INSTAGRAM_ENABLE_ADD_AWARDS") == "true":
        guarded("add_awards", collect_awards, state, report, **controls)
    if not queue_only and (catalogs := environ.get("INSTAGRAM_CATALOG_FEEDS")):
        if state:
            guarded("city_catalogs", collect_city_catalogs, catalogs, state, report, **controls)
        else:
            report["source_errors"]["city_catalogs:missing_checkpoint"] += 1
    if not queue_only and state and environ.get("INSTAGRAM_ENABLE_OPEN_CHANNELS") == "true":
        guarded("open_channels", collect_open_channels, state, report, **controls,
                **({"pages": 4} if recovery else {}))
    if not queue_only and environ.get("INSTAGRAM_ENABLE_OFFICIAL_POLICY") == "true":
        guarded("official_policy", collect_policy_sites, state, report, **controls,
                approved_hosts=approved_hosts, **({"expanded": True} if recovery else {}))
    if not queue_only and environ.get("INSTAGRAM_ENABLE_OFFICIAL_SITES") == "true":
        guarded("official_sites", collect_official_sites, state, report, **controls, approved_hosts=approved_hosts)
    if not queue_only and state:
        guarded("regional", collect_regions, environ, state, report, **controls,
                **({"expanded": True} if recovery else {}))
        if keep_going() and collector.allowed_hosts and "overture" in report:
            evidence_report = {}
            guarded("overture_evidence", collect_overture, environ, state, collector.allowed_hosts,
                    verify, accept, evidence_report, **controls, discover=False)
            if "overture" in evidence_report:
                report["overture"]["website_verification"] = evidence_report["overture"]
    elif not queue_only and environ.get("INSTAGRAM_ENABLE_OVERTURE", "true") == "true":
        report["overture"] = {"discovery_status": "missing_checkpoint"}


    for source, candidates in automatic.items():
        metrics = report[source]
        statuses = metrics.get("result_statuses", [])
        positions = iter(index for index, status in enumerate(statuses) if status.startswith("queued_"))
        for candidate in candidates:
            if not keep_going():
                break
            position = next(positions, None)
            if urlsplit(candidate["source_url"]).netloc.lower() not in collector.allowed_hosts:
                metrics["unapproved_domain_skipped"] = metrics.get("unapproved_domain_skipped", 0) + 1
                if position is not None:
                    statuses[position] = "unapproved_domain"
                continue
            try:
                verified = verify(candidate, discover_profile=True, overture_person=("name" not in candidate))
            except SourceError as error:
                rejected = metrics.setdefault("rejected", Counter())
                rejected[str(error)] += 1
                if position is not None:
                    statuses[position] = str(error)
                continue
            accepted = accept(verified)
            if position is not None:
                statuses[position] = "verified" if accepted else "duplicate_identity"
            if accepted:
                metrics["verified"] = metrics.get("verified", 0) + 1
    flush()
    if continuity:
        if scheduled:
            report["confirmed_scheduled_hour"] = continuity.scheduled_count() + report["inserted"]
        diagnostics = None
        if report["inserted"] == 0 and continuity.empty_before >= 1:
            diagnostics = {
                "trigger": "two_cycles_without_confirmed_rows",
                "duplicates": report.get("duplicate", 0) + report.get("duplicate_before_write", 0),
                "source_errors": dict(report["source_errors"]),
                "open_channels": {
                    name: metrics["status"] for name, metrics in report.get("open_channels", {}).items()
                },
                "overture": report.get("overture", {}).get("discovery_status", "disabled"),
                "pending_domain_audits": report.get("official_site_policy", {}).get("pending_after", 0),
                "expansion": "active" if recovery else "deferred_to_next_cycle",
            }
            report["stalled_collection"] = diagnostics
            if not recovery and keep_going():
                expanded = report["expanded_search"] = {}
                if diagnostics["overture"] == "page_budget_reached":
                    overture_only = {
                        **environ, "INSTAGRAM_ENABLE_WIKIDATA": "false", "INSTAGRAM_ENABLE_OSM": "false",
                    }
                    guarded("expanded_regions", collect_regions, overture_only, state, expanded,
                            **controls, expanded=True)
                if (keep_going() and diagnostics["pending_domain_audits"]
                        and environ.get("INSTAGRAM_ENABLE_OFFICIAL_POLICY") == "true"):
                    guarded("expanded_policy", collect_policy_sites, state, expanded, **controls,
                            approved_hosts=approved_hosts, expanded=True)
                flush()
                if expanded:
                    diagnostics["expansion"] = "run"
                    diagnostics["confirmed_after_expansion"] = report["inserted"]
        report["expanded_search_mode"] = recovery
        report["cycles_without_confirmed_rows"] = continuity.finish(report["inserted"], diagnostics)
    report["source_budget_exhausted"] = time.monotonic() >= deadline
    if state:
        state.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Append and verify rows in the existing tab")
    parser.add_argument("--candidates", help="Import only this private .csv or .json file")
    parser.add_argument("--limit", type=int, help="Optional maximum for a read-only diagnostic")
    args = parser.parse_args()
    if args.limit is not None and (args.limit < 1 or args.write):
        parser.error("--limit requires a positive integer and read-only mode")
    report = {
        "mode": "write" if args.write else "dry-run",
        "inserted": 0, "verified": 0, "invalid": 0, "duplicate": 0, "unprocessed": 0,
        "write_status": "not_attempted", "source_errors": Counter(), "identity_checks": Counter(),
    }
    started = time.monotonic()
    cpu_started = time.process_time()
    try:
        run(os.environ, args.write, report, args.limit, candidates_path=args.candidates)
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
        report["cpu_seconds"] = round(time.process_time() - cpu_started, 3)
        report["codex_calls"] = 0
        report["verified_per_runtime_hour"] = round(report["verified"] * 3600 / elapsed, 2)
        report["inserted_per_runtime_hour"] = round(report["inserted"] * 3600 / elapsed, 2)
        if "tavily" in report:
            tavily = report["tavily"]
            if "result_statuses" in tavily:
                tavily["result_status_counts"] = dict(Counter(tavily.pop("result_statuses")))
            tavily["verified_per_query"] = round(tavily["verified"] / tavily["completed"], 3) if tavily["completed"] else None
        if report["write_status"] == "unconfirmed":
            report["confirmed_before_unverified_write"] = report["inserted"]
            report["inserted"] = None
        confirmed = report["inserted"]
        report["hourly_target"] = HOURLY_TARGET
        report["daily_target"] = DAILY_TARGET
        report["first_milestone"] = FIRST_MILESTONE
        measured = confirmed if args.write else report["verified"]
        report["run_shortfall"] = None if measured is None else max(0, HOURLY_TARGET - measured)
        hourly_total = report.get("confirmed_scheduled_hour", confirmed)
        report["hourly_shortfall"] = (max(0, HOURLY_TARGET - hourly_total)
                                      if args.write and hourly_total is not None else None)
        report["hourly_target_met"] = (hourly_total >= HOURLY_TARGET
                                       if args.write and hourly_total is not None else None)
        if "error" in report:
            report["outcome"] = "error"
        elif report.get("schedule_skipped"):
            report["outcome"] = "scheduled_hour_already_completed"
            report["run_shortfall"] = report["hourly_shortfall"] = report["hourly_target_met"] = None
        elif report.get("source_budget_exhausted"):
            report["outcome"] = "source_budget_exhausted"
        elif args.limit is not None and report["verified"] >= args.limit:
            report["outcome"] = "diagnostic_limit_reached"
        elif (measured == 0 and report.get("official_sites", {}).get("hosts_waiting_for_approval")
              and not report["official_sites"]["ready"]):
            report["outcome"] = "awaiting_official_site_approval"
        else:
            report["outcome"] = "available_candidates_processed"
        print(json.dumps(report, sort_keys=True))
    return int("error" in report)


if __name__ == "__main__":
    raise SystemExit(main())
