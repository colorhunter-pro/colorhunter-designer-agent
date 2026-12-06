"""Read bounded pages of business websites from public Overture Places."""
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import hashlib
import json
import re
import subprocess
import sys
from urllib.parse import urlsplit

from collector import SourceError, read_url
from osm_source import REGIONS
from main import normalize_profile

RELEASE = "2026-11-18.0"
PAGE_SIZE = 300
MAX_QUEUE_ATTEMPTS = 50
CANDIDATE_PREFIX = "overture-candidate-v1:"
ATTRIBUTION = "Overture Maps Foundation, Places (CDLA-Permissive-2.0 / Apache-2.0): https://docs.overturemaps.org/guides/places/"


def assets(release, bounds):
    base = f"https://stac.overturemaps.org/{release}/places/place/"
    headers = {"User-Agent": "ColorHunterDirectoryProbe"}
    collection = json.loads(read_url(base + "collection.json", headers))
    items = [link["href"] for link in collection["links"] if link["rel"] == "item"]
    if not items or not all(url.startswith(base) for url in items):
        raise ValueError("invalid STAC collection")
    south, west, north, east = bounds
    prefix = f"https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/release/{release}/theme=places/type=place/"

    def match(url):
        item = json.loads(read_url(url, headers))
        xmin, ymin, xmax, ymax = item["bbox"]
        if xmin <= east and xmax >= west and ymin <= north and ymax >= south:
            href = item["assets"]["aws"]["href"]
            if not href.startswith(prefix) or not href.endswith(".parquet"):
                raise ValueError("invalid STAC asset")
            return href
        return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(filter(None, pool.map(match, items)))


def query(release, region, last_id):
    import duckdb

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise ValueError("invalid release")
    south, west, north, east = REGIONS[region]
    paths = assets(release, REGIONS[region])
    if not paths:
        return []
    with duckdb.connect() as db:
        db.execute("SET threads = 2")
        db.execute("INSTALL httpfs FROM 'https://extensions.duckdb.org'")
        db.execute("LOAD httpfs")
        db.execute("SET http_timeout = 15")
        db.execute("SET http_retries = 1")
        return db.execute("""
            SELECT id, names.primary, websites, socials
            FROM read_parquet(?, hive_partitioning = true)
            WHERE bbox.xmin >= ? AND bbox.xmax <= ?
              AND bbox.ymin >= ? AND bbox.ymax <= ?
              AND (taxonomy.primary = 'interior_design'
                   OR list_contains(taxonomy.alternates, 'interior_design'))
              AND names.primary IS NOT NULL AND id > ?
            ORDER BY id LIMIT ?
        """, [paths, west, east, south, north, last_id, PAGE_SIZE]).fetchall()


def fetch_page(release, region, last_id):
    args = [sys.executable, __file__, release, str(region), last_id]
    try:
        process = subprocess.run(
            args, capture_output=True, check=True, timeout=100,
        )
        return json.loads(process.stdout)
    except (subprocess.SubprocessError, OSError, ValueError):
        raise SourceError("overture_unavailable") from None


def approved_url(url, hosts):
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.netloc.lower() in hosts and not parts.query and not parts.fragment:
            return parts._replace(netloc=parts.netloc.lower(), path=parts.path or "/").geturl()
    except ValueError:
        pass
    return None


def public_links(values):
    links = {}
    for value in values or []:
        if not isinstance(value, str) or len(value) > 2048:
            continue
        try:
            parts = urlsplit(value)
            if parts.scheme in {"http", "https"} and parts.hostname and parts.username is None:
                links[value] = None
        except ValueError:
            continue
    return list(links)


def discover_candidates(state, release, report):
    cursor_key = f"overture-discovery-v1:{release}"
    region, last_id = state.entries.get(cursor_key, [0, ""])
    metrics = report["overture"]
    if region >= len(REGIONS):
        metrics["discovery_status"] = "exhausted"
    else:
        rows = fetch_page(release, region, last_id)
        metrics["leads"] = len(rows)
        for place_id, name, websites, socials in rows:
            key = CANDIDATE_PREFIX + place_id
            if key in state.entries:
                metrics["existing_candidates"] += 1
                continue
            state.put(key, {
                "place_id": place_id, "release": release, "name": name,
                "websites": public_links(websites), "socials": public_links(socials),
                "verification_status": "pending",
            })
            metrics["new_candidates"] += 1
        # Persist every candidate before moving the cursor. A replay skips stored IDs.
        state.flush()
        next_cursor = [region + 1, ""] if len(rows) < PAGE_SIZE else [region, rows[-1][0]]
        state.put(cursor_key, next_cursor)
        state.flush()
        metrics["cursor_advanced"] = state.write


def collect(environ, state, hosts, verify, accept, report, *, keep_going, commit, public_places=False):
    release = environ.get("INSTAGRAM_OVERTURE_RELEASE") or RELEASE
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise SourceError("overture_invalid_release")
    metrics = report["overture"] = {
        "attribution": ATTRIBUTION, "discovery_status": "active", "leads": 0,
        "new_candidates": 0, "existing_candidates": 0, "cursor_advanced": False,
        "queue_checks": 0, "verified": 0, "rejected": Counter(),
    }
    try:
        if keep_going():
            discover_candidates(state, release, report)
    except SourceError as error:
        # A failed download does not prevent processing the persisted queue.
        metrics["discovery_status"] = str(error)

    candidates = {key: value for key, value in state.entries.items() if key.startswith(CANDIDATE_PREFIX)}
    metrics["candidates_total"] = len(candidates)
    if public_places:
        from professional_directory import overture_record

        metrics["public_directory_qualified"] = 0
        for lead in candidates.values():
            if not keep_going():
                break
            if lead.get("verification_status") == "confirmed":
                continue
            if record := overture_record(lead):
                metrics["public_directory_qualified"] += 1
                if accept(record):
                    metrics["verified"] += 1
        commit()
    pending = {}
    for key, lead in candidates.items():
        if lead["verification_status"] == "confirmed":
            continue
        urls = list(dict.fromkeys(filter(None, (approved_url(site, hosts) for site in lead["websites"]))))[:4]
        if urls:
            pending[key] = urls
        else:
            metrics["rejected"]["no_approved_website"] += 1

    policy = hashlib.sha256(" ".join(sorted(hosts)).encode()).hexdigest()
    cursor_key = "overture-queue-v1:" + policy
    cursor = state.entries.get(cursor_key, "")
    confirmed = {}
    last_key = None
    for key in sorted(pending, key=lambda key: (key <= cursor, key)):
        if not keep_going() or metrics["queue_checks"] >= MAX_QUEUE_ATTEMPTS:
            break
        last_key = key
        metrics["queue_checks"] += 1
        lead = candidates[key]
        socials = {profile for url in lead["socials"] if (profile := normalize_profile(url))}
        for url in pending[key]:
            if not keep_going():
                # Revisit a partially processed place in the next cycle.
                last_key = None
                break
            try:
                record = verify({"source_url": url, "company": lead.get("name") or ""},
                                discover_profile=True, overture_person=True)
            except SourceError as error:
                metrics["rejected"][str(error)] += 1
                continue
            if socials and record["instagram_url"] not in socials:
                metrics["rejected"]["overture_social_mismatch"] += 1
                continue
            if accept(record):
                metrics["verified"] += 1
            confirmed[key] = {**lead, "verification_status": "confirmed",
                              "verification_evidence": record}
            break
    commit()
    for key, lead in confirmed.items():
        state.put(key, lead)
    if last_key:
        state.put(cursor_key, last_key)
    metrics["candidates_confirmed"] = sum(
        state.entries[key]["verification_status"] == "confirmed" for key in candidates
    )
    state.flush()


if __name__ == "__main__":
    print(json.dumps(query(sys.argv[1], int(sys.argv[2]), sys.argv[3])))
