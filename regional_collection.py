"""Resumable, round-robin collection from three public regional sources."""
from collections import Counter
import re
import time

from collector import SourceError
from osm_source import discover_studios
from overture_source import ATTRIBUTION, CANDIDATE_PREFIX, RELEASE, discover_candidates
from professional_directory import overture_record
from search_geography import REGIONS
from wikidata_source import discover_page

PREFIX = "regional-record-v1:"


def drain(state, source, prefix, convert, accept, commit, keep_going, metrics):
    queue = [entry for key, entry in state.entries.items() if key.startswith(prefix)]
    cursor_key = f"regional-queue-v1:{source}"
    cursor = state.entries.get(cursor_key, 0)
    start = cursor
    while cursor < len(queue) and keep_going():
        lead = queue[cursor]
        cursor += 1
        if record := convert(lead):
            metrics["qualified"] += 1
            if accept(record):
                metrics["verified"] += 1
    if cursor != start:
        # A failed or unconfirmed write must leave the saved queue position intact.
        commit()
        state.put(cursor_key, cursor)
        state.flush()
    metrics["queued"] = len(queue) - cursor


def store_page(state, source, records, cursor_key, cursor):
    prefix = f"{PREFIX}{source}:"
    saved = {
        prefix + record["_source_id"]: record for record in records
        if prefix + record["_source_id"] not in state.entries
        or (record.get("city") and not state.entries[prefix + record["_source_id"]].get("city"))
    }
    if any(key in state.entries for key in saved):
        state.put(f"regional-queue-v1:{source}", 0)
    state.put_many(saved)
    state.put(cursor_key, cursor)
    state.flush()
    return len(saved)


def collect_regions(environ, state, report, *, keep_going, accept, commit):
    release = environ.get("INSTAGRAM_OVERTURE_RELEASE") or RELEASE
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise SourceError("overture_invalid_release")

    def get_wikidata():
        key = "regional-discovery-v1:wikidata"
        phase, after = state.entries.get(key, [0, ""])
        if phase >= 2:
            return False
        records, page, cursor = discover_page(phase, after)
        stats = report["wikidata"]
        stats["leads"] += page["bindings"]
        stats["new_candidates"] += store_page(state, "wikidata", records, key, cursor)
        return True

    def get_osm():
        key = "regional-discovery-v1:openstreetmap"
        region = state.entries.get(key, 0)
        if region >= len(REGIONS):
            return False
        records, page = discover_studios(include_candidates=True, public_directory=True, region_index=region)
        stats = report["openstreetmap"]
        stats["leads"] += page["studio_leads"]
        stats["new_candidates"] += store_page(state, "openstreetmap", records, key, region + 1)
        return True

    def get_overture():
        key = f"overture-discovery-v1:{release}"
        if state.entries.get(key, [0, ""])[0] >= len(REGIONS):
            return False
        discover_candidates(state, release, report)
        return True

    sources = {}
    if environ.get("INSTAGRAM_ENABLE_WIKIDATA") == "true":
        sources["wikidata"] = (get_wikidata, "Wikidata (CC0)")
    if environ.get("INSTAGRAM_ENABLE_OSM") == "true":
        sources["openstreetmap"] = (get_osm, "© OpenStreetMap contributors (ODbL): https://www.openstreetmap.org/copyright")
    if environ.get("INSTAGRAM_ENABLE_OVERTURE", "true") == "true":
        sources["overture"] = (get_overture, ATTRIBUTION)
    for source, (_, attribution) in sources.items():
        report[source] = {
            "attribution": attribution, "cycles": 0, "leads": 0, "new_candidates": 0,
            "existing_candidates": 0, "qualified": 0, "verified": 0,
            "discovery_status": "active", "cursor_advanced": False, "queued": 0,
        }

    def process_queue(source):
        prefix = CANDIDATE_PREFIX if source == "overture" else f"{PREFIX}{source}:"
        convert = overture_record if source == "overture" else lambda record: record
        drain(state, source, prefix, convert, accept, commit, keep_going, report[source])

    # Work off the cached pages and alternate sources so a slow source cannot
    # consume the entire run while the others have fresh results.
    pending = set(sources)
    week = int(time.time() // (7 * 86400))
    for source in sources:
        repeat_key = f"regional-rescan-v1:{source}:{release if source == 'overture' else ''}"
        if source == "overture":
            discovery_key = f"overture-discovery-v1:{release}"
            exhausted = state.entries.get(discovery_key, [0, ""])[0] >= len(REGIONS)
            initial = [0, ""]
        elif source == "openstreetmap":
            discovery_key = "regional-discovery-v1:openstreetmap"
            exhausted = state.entries.get(discovery_key, 0) >= len(REGIONS)
            initial = 0
        else:
            discovery_key = "regional-discovery-v1:wikidata"
            exhausted = state.entries.get(discovery_key, [0, ""])[0] >= 2
            initial = [0, ""]
        if exhausted and state.entries.get(repeat_key) != week:
            state.put(discovery_key, initial)
            state.put(f"regional-queue-v1:{source}", 0)
            state.put(repeat_key, week)
    state.flush()
    next_osm_request = 0
    while pending and keep_going():
        report["regional_rounds"] = report.get("regional_rounds", 0) + 1
        for source, (fetch, _) in sources.items():
            if source not in pending or not keep_going():
                continue
            process_queue(source)
            if not keep_going():
                break
            metrics = report[source]
            if source == "openstreetmap":
                remaining = next_osm_request - time.monotonic()
                if remaining > 0 and len(pending) > 1:
                    continue
                if remaining > 0:
                    time.sleep(remaining)
                    if not keep_going():
                        break
                next_osm_request = time.monotonic() + 10
            try:
                if not fetch():
                    metrics["discovery_status"] = "exhausted"
                    pending.remove(source)
                    continue
                metrics["cycles"] += 1
            except SourceError as error:
                metrics["discovery_status"] = str(error)
                pending.remove(source)
                continue
            process_queue(source)
