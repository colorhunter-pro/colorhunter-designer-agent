"""Resumable, round-robin collection from three public regional sources."""
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import re
import time

from collector import SourceError
from osm_source import discover_studios
from overture_source import ATTRIBUTION, CANDIDATE_PREFIX, RELEASE, discover_candidates, discovery_key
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
    saved = {}
    for record in records:
        key = prefix + record["_source_id"]
        previous = state.entries.get(key)
        if previous is not None and record.get("city") and not previous.get("city"):
            key = prefix + "geo:" + record["_source_id"]
        if key not in state.entries:
            saved[key] = record
    state.put_many(saved)
    state.put(cursor_key, cursor)
    state.flush()
    return len(saved)


@dataclass(frozen=True)
class RegionalSource:
    name: str
    attribution: str
    discovery_key: str
    initial_cursor: object
    exhausted: Callable[[object], bool]
    fetch: Callable[[], None]
    prefix: str
    convert: Callable[[dict], dict | None]
    interval: int = 0
    max_pages: int | None = None


def regional_sources(environ, state, report, *, expanded=False):
    release = environ.get("INSTAGRAM_OVERTURE_RELEASE") or RELEASE
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise SourceError("overture_invalid_release")

    def get_wikidata():
        key = "regional-discovery-v1:wikidata"
        phase, after = state.entries.get(key, [0, ""])
        records, page, cursor = discover_page(phase, after)
        stats = report["wikidata"]
        stats["leads"] += page["bindings"]
        stats["new_candidates"] += store_page(state, "wikidata", records, key, cursor)

    def get_osm():
        key = "regional-discovery-v1:openstreetmap"
        region = state.entries.get(key, 0)
        records, page = discover_studios(include_candidates=True, public_directory=True, region_index=region)
        stats = report["openstreetmap"]
        stats["leads"] += page["studio_leads"]
        stats["new_candidates"] += store_page(state, "openstreetmap", records, key, region + 1)

    def get_overture():
        discover_candidates(state, release, report, broaden=True)

    def as_record(record):
        return record

    if environ.get("INSTAGRAM_ENABLE_WIKIDATA") == "true":
        yield RegionalSource(
            "wikidata", "Wikidata (CC0)", "regional-discovery-v1:wikidata", [0, ""],
            lambda cursor: cursor[0] >= 2, get_wikidata, PREFIX + "wikidata:", as_record, max_pages=4,
        )
    if environ.get("INSTAGRAM_ENABLE_OSM") == "true":
        yield RegionalSource(
            "openstreetmap", "© OpenStreetMap contributors (ODbL): https://www.openstreetmap.org/copyright",
            "regional-discovery-v1:openstreetmap", 0, lambda cursor: cursor >= len(REGIONS),
            get_osm, PREFIX + "openstreetmap:", as_record, interval=10, max_pages=12,
        )
    if environ.get("INSTAGRAM_ENABLE_OVERTURE", "true") == "true":
        yield RegionalSource(
            "overture", ATTRIBUTION, discovery_key(release, True), [0, ""],
            lambda cursor: cursor[0] >= len(REGIONS), get_overture, CANDIDATE_PREFIX, overture_record,
            max_pages=24 if expanded else 12,
        )


def collect_regions(environ, state, report, *, keep_going, accept, commit, expanded=False):
    sources = tuple(regional_sources(environ, state, report, expanded=True) if expanded
                    else regional_sources(environ, state, report))
    for source in sources:
        report[source.name] = {
            "attribution": source.attribution, "cycles": 0, "leads": 0, "new_candidates": 0,
            "existing_candidates": 0, "qualified": 0, "verified": 0,
            "discovery_status": "active", "cursor_advanced": False, "queued": 0,
        }

    def process_queue(source):
        drain(state, source.name, source.prefix, source.convert, accept, commit, keep_going, report[source.name])

    def exhausted(source):
        return source.exhausted(state.entries.get(source.discovery_key, source.initial_cursor))

    # Work off the cached pages and alternate sources so a slow source cannot
    # consume the entire run while the others have fresh results.
    pending = {source.name for source in sources}
    week = int(time.time() // (7 * 86400))
    for source in sources:
        version = source.discovery_key.rsplit(":", 1)[-1] if source.name == "overture" else ""
        repeat_key = f"regional-rescan-v1:{source.name}:{version}"
        if source.name != "overture" and exhausted(source) and state.entries.get(repeat_key) != week:
            state.put(source.discovery_key, source.initial_cursor)
            state.put(f"regional-queue-v1:{source.name}", 0)
            state.put(repeat_key, week)
    state.flush()
    next_request = {}
    while pending and keep_going():
        report["regional_rounds"] = report.get("regional_rounds", 0) + 1
        for source in sources:
            if source.name not in pending or not keep_going():
                continue
            process_queue(source)
            if not keep_going():
                break
            metrics = report[source.name]
            if exhausted(source):
                metrics["discovery_status"] = "exhausted"
                pending.remove(source.name)
                continue
            if source.max_pages and metrics["cycles"] >= source.max_pages:
                metrics["discovery_status"] = "page_budget_reached"
                pending.remove(source.name)
                continue
            remaining = next_request.get(source.name, 0) - time.monotonic()
            if remaining > 0 and len(pending) > 1:
                continue
            if remaining > 0:
                time.sleep(remaining)
                if not keep_going():
                    break
            next_request[source.name] = time.monotonic() + source.interval
            try:
                source.fetch()
                metrics["cycles"] += 1
            except SourceError as error:
                metrics["discovery_status"] = str(error)
                pending.remove(source.name)
                continue
            process_queue(source)

def collect_open_channels(state, report, *, keep_going, accept, commit, pages=2):
    """Fetch independent public sources in parallel and write through one verifier."""
    channels = report["open_channels"] = {}

    def fetch_osm(cursor):
        records, page = discover_studios(
            include_candidates=True, public_directory=True, region_index=cursor, named=True,
        )
        return records, page["studio_leads"], cursor + 1

    def fetch_wikidata(cursor):
        records, page, after = discover_page(*cursor, studios=True)
        return records, page["bindings"], after

    sources = {
        "osm_named_practices": (fetch_osm, 0, lambda cursor: cursor >= len(REGIONS)),
        "wikidata_studios": (fetch_wikidata, [0, ""], lambda cursor: cursor[0] >= 2),
    }
    active = {}
    next_osm_request = 0
    week = int(time.time() // (7 * 86400))
    for name, (fetch, initial, exhausted) in sources.items():
        key = f"open-channel-discovery-v1:{name}"
        marker = f"open-channel-rescan-v1:{name}"
        cursor = state.entries.get(key, initial)
        if exhausted(cursor) and state.entries.get(marker) != week:
            state.put(key, initial)
            state.put(marker, week)
        channels[name] = {
            "status": "active", "pages": 0, "leads": 0, "new_candidates": 0,
            "qualified": 0, "verified": 0, "inserted": 0, "queued": 0,
        }
        active[name] = (fetch, key, initial, exhausted)

    def publish(name):
        def accept_source(record):
            return accept({**record, "_channel": name})

        drain(state, name, PREFIX + name + ":", lambda record: record,
              accept_source, commit, keep_going, channels[name])

    state.flush()
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        for _ in range(pages):
            if not active or not keep_going():
                break
            jobs = {}
            for name, (fetch, key, initial, exhausted) in active.items():
                publish(name)
                cursor = state.entries.get(key, initial)
                if exhausted(cursor):
                    channels[name]["status"] = "exhausted"
                elif keep_going():
                    if name == "osm_named_practices":
                        time.sleep(max(0, next_osm_request - time.monotonic()))
                        if not keep_going():
                            continue
                        next_osm_request = time.monotonic() + 10
                    jobs[pool.submit(fetch, cursor)] = (name, key)
            for future in as_completed(jobs):
                name, key = jobs[future]
                stats = channels[name]
                try:
                    records, leads, after = future.result()
                except SourceError as error:
                    stats["status"] = str(error)
                    active.pop(name)
                    continue
                stats["pages"] += 1
                stats["leads"] += leads
                stats["new_candidates"] += store_page(state, name, records, key, after)
                publish(name)
            active = {name: config for name, config in active.items() if channels[name]["status"] == "active"}
    if next_osm_request and keep_going():
        time.sleep(max(0, next_osm_request - time.monotonic()))
