"""Read bounded pages of business websites from public Overture Places."""
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from functools import lru_cache
import hashlib
import http.client
import json
import re
import subprocess
import sys
from urllib.parse import urlsplit

from collector import SourceError, read_url
from search_geography import BOUNDARY, REGIONS
from main import normalize_profile

RELEASE = "2026-11-18.0"
PAGE_SIZE = 300
CANDIDATE_PREFIX = "overture-candidate-v1:"
ATTRIBUTION = "Overture Maps Foundation, Places (CDLA-Permissive-2.0 / Apache-2.0): https://docs.overturemaps.org/guides/places/"


def current_release():
    """Find a published release from the official Overture STAC catalog."""
    try:
        index = json.loads(read_url("https://stac.overturemaps.org/catalog.json",
                                    {"User-Agent": "ColorHunterDirectoryProbe"}, max_body=512_000))
        releases = []
        for link in index["links"]:
            if link.get("rel") != "child":
                continue
            match = re.fullmatch(r"https://stac\.overturemaps\.org/(\d{4}-\d{2}-\d{2}\.\d+)/catalog\.json",
                                 link.get("href", ""))
            if match:
                releases.append(match[1])
        return max(releases, key=lambda version: (version.split(".")[0], int(version.split(".")[1])),
                   default=RELEASE)
    except (OSError, http.client.HTTPException, SourceError, ValueError, TypeError, KeyError, AttributeError):
        return RELEASE


@lru_cache(maxsize=2)
def asset_index(release):
    base = f"https://stac.overturemaps.org/{release}/places/place/"
    headers = {"User-Agent": "ColorHunterDirectoryProbe"}
    collection = json.loads(read_url(base + "collection.json", headers))
    items = [link["href"] for link in collection["links"] if link["rel"] == "item"]
    if not items or not all(url.startswith(base) for url in items):
        raise ValueError("invalid STAC collection")
    prefix = f"https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/release/{release}/theme=places/type=place/"

    def read_item(url):
        item = json.loads(read_url(url, headers))
        href = item["assets"]["aws"]["href"]
        if not href.startswith(prefix) or not href.endswith(".parquet"):
            raise ValueError("invalid STAC asset")
        return item["bbox"], href

    with ThreadPoolExecutor(max_workers=4) as pool:
        return tuple(pool.map(read_item, items))


def assets(release, bounds):
    south, west, north, east = bounds
    return [href for (xmin, ymin, xmax, ymax), href in asset_index(release)
            if xmin <= east and xmax >= west and ymin <= north and ymax >= south]


def discovery_key(release, broaden=False):
    version = 2 if broaden else 1
    return f"overture-discovery-v{version}:{release}"


def query(release, region, last_id, paths=None, *, broaden=False):
    import duckdb

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise ValueError("invalid release")
    south, west, north, east = REGIONS[region]
    paths = assets(release, REGIONS[region]) if paths is None else paths
    if not paths:
        return []
    with duckdb.connect() as db:
        db.execute("SET threads = 2")
        db.execute("INSTALL httpfs FROM 'https://extensions.duckdb.org'")
        db.execute("LOAD httpfs")
        db.execute("SET http_timeout = 15")
        db.execute("SET http_retries = 1")
        db.execute("INSTALL spatial FROM 'https://extensions.duckdb.org'")
        db.execute("LOAD spatial")
        params = [paths, west, east, south, north, BOUNDARY.read_text(encoding="utf-8")]
        category = "(taxonomy.primary = 'interior_design' OR list_contains(taxonomy.alternates, 'interior_design'))"
        selection = category
        if broaden:
            # Broader name matches are leads only and need first-party evidence.
            selection += """ OR (len(websites) > 0 AND
                regexp_matches(lower(names.primary), 'дизайн[а-яё]* интерь|интерьерн[а-яё]* дизайн|interior design|design interiors'))"""
        return db.execute(f"""
            SELECT id, names.primary, websites, socials, addresses, coalesce({category}, false)
            FROM read_parquet(?, hive_partitioning = true)
            WHERE bbox.xmin >= ? AND bbox.xmax <= ?
              AND bbox.ymin >= ? AND bbox.ymax <= ?
              AND ST_Intersects(ST_GeomFromGeoJSON(?), ST_Point(bbox.xmin, bbox.ymin))
              AND ({selection})
              AND names.primary IS NOT NULL AND id > ?
            ORDER BY id LIMIT ?
        """, [*params, last_id, PAGE_SIZE]).fetchall()


def fetch_page(release, region, last_id, *, broaden=False):
    try:
        paths = assets(release, REGIONS[region])
        if not paths:
            return []
        args = [sys.executable, __file__, release, str(region), last_id, json.dumps(paths)]
        if broaden:
            args.append("--broaden")
        process = subprocess.run(
            args, capture_output=True, check=True, timeout=100,
        )
        rows = json.loads(process.stdout)
        if not isinstance(rows, list) or any(
            not isinstance(row, list) or len(row) != 6
            or not isinstance(row[0], str) or not isinstance(row[1], str)
            or any(value is not None and not isinstance(value, list) for value in row[2:5])
            or not isinstance(row[5], bool)
            for row in rows
        ):
            raise SourceError("overture_invalid_page")
        return rows
    except (subprocess.SubprocessError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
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


def discover_candidates(state, release, report, *, broaden=False):
    cursor_key = discovery_key(release, broaden)
    region, last_id = state.entries.get(cursor_key, [0, ""])
    metrics = report["overture"]
    if region >= len(REGIONS):
        metrics["discovery_status"] = "exhausted"
    else:
        rows = (fetch_page(release, region, last_id, broaden=True) if broaden
                else fetch_page(release, region, last_id))
        metrics["leads"] += len(rows)
        entries = {}
        for place_id, name, websites, socials, *extra in rows:
            key = CANDIDATE_PREFIX + place_id
            previous = state.entries.get(key)
            if previous is not None and not previous.get("addresses") and extra and extra[0]:
                key = CANDIDATE_PREFIX + "geo:" + place_id
            if key in state.entries or key in entries:
                metrics["existing_candidates"] += 1
                continue
            entries[key] = {
                "place_id": place_id, "release": release, "name": name,
                "websites": public_links(websites), "socials": public_links(socials),
                "verification_status": "pending", "addresses": extra[0] if extra else [],
                "discovery_only": len(extra) > 1 and not extra[1],
            }
            metrics["new_candidates"] += 1
        # Persist every candidate before moving the cursor. A replay skips stored IDs.
        state.put_many(entries)
        next_cursor = [region + 1, ""] if len(rows) < PAGE_SIZE else [region, rows[-1][0]]
        state.put(cursor_key, next_cursor)
        state.flush()
        metrics["cursor_advanced"] = state.write


def collect(environ, state, hosts, verify, accept, report, *, keep_going, commit, public_places=False, discover=True):
    release = environ.get("INSTAGRAM_OVERTURE_RELEASE") or RELEASE
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise SourceError("overture_invalid_release")
    metrics = report["overture"] = {
        "attribution": ATTRIBUTION, "discovery_status": "active", "leads": 0,
        "new_candidates": 0, "existing_candidates": 0, "cursor_advanced": False,
        "queue_checks": 0, "verified": 0, "rejected": Counter(),
    }
    try:
        if discover and keep_going():
            discover_candidates(state, release, report)
    except SourceError as error:
        # A failed download does not prevent processing the persisted queue.
        metrics["discovery_status"] = str(error)

    candidates = {
        key: value for key, value in state.entries.items()
        if key.startswith(CANDIDATE_PREFIX)
        and (not key.startswith(CANDIDATE_PREFIX + "geo:") or public_places)
    }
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
        if not keep_going():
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
    paths = json.loads(sys.argv[4]) if len(sys.argv) > 4 else None
    print(json.dumps(query(sys.argv[1], int(sys.argv[2]), sys.argv[3], paths,
                           broaden="--broaden" in sys.argv[5:])))
