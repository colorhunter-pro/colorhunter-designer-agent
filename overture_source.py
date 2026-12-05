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

RELEASE = "2026-11-18.0"
PAGE_SIZE = 12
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
            SELECT id, websites
            FROM read_parquet(?, hive_partitioning = true)
            WHERE bbox.xmin >= ? AND bbox.xmax <= ?
              AND bbox.ymin >= ? AND bbox.ymax <= ?
              AND (taxonomy.primary = 'interior_design'
                   OR list_contains(taxonomy.alternates, 'interior_design'))
              AND len(websites) > 0 AND id > ?
            ORDER BY id LIMIT ?
        """, [paths, west, east, south, north, last_id, PAGE_SIZE]).fetchall()


def fetch_page(release, region, last_id):
    try:
        process = subprocess.run(
            [sys.executable, __file__, release, str(region), last_id],
            capture_output=True, check=True, timeout=100,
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


def collect(environ, state, hosts, verify, accept, report, *, keep_going, commit):
    release = environ.get("INSTAGRAM_OVERTURE_RELEASE") or RELEASE
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise SourceError("overture_invalid_release")
    policy = hashlib.sha256(" ".join(sorted(hosts)).encode()).hexdigest()
    cursor_key = f"overture-v1:{release}:{policy}"
    region, last_id = state.entries.get(cursor_key, [0, ""])
    metrics = report["overture"] = {"attribution": ATTRIBUTION, "leads": 0, "verified": 0, "rejected": Counter()}
    if not hosts or region >= len(REGIONS):
        metrics["status"] = "no_approved_domains" if not hosts else "exhausted"
        return
    page_key = cursor_key + ":page"
    saved = state.entries.get(page_key)
    if saved and saved[0] == region and saved[1] == last_id:
        rows, is_last_page = saved[2:]
    else:
        rows = [
            [place_id, [url for site in websites[:4] if isinstance(site, str)
                        and len(site) <= 400 and (url := approved_url(site, hosts))]]
            for place_id, websites in fetch_page(release, region, last_id)
        ]
        is_last_page = len(rows) < PAGE_SIZE
        state.put(page_key, [region, last_id, rows, is_last_page])
        state.flush()
    metrics["leads"] = len(rows)
    next_cursor = [region, last_id]
    for place_id, websites in rows:
        if not keep_going():
            break
        for url in dict.fromkeys(websites):
            try:
                record = verify({"source_url": url}, discover_profile=True, overture_person=True)
            except SourceError as error:
                reason = str(error)
                metrics["rejected"][reason] += 1
                if reason in {"source_transport", "source_http_429", "source_http_503", "source_suspended"}:
                    retry_key = "overture-retry:" + hashlib.sha256(url.encode()).hexdigest()
                    attempts = state.entries.get(retry_key, 0) + 1
                    state.put(retry_key, attempts)
                    if attempts < 3:
                        # Keep this place available on the next scheduled run.
                        commit()
                        state.flush()
                        return
                continue
            if accept(record):
                metrics["verified"] += 1
            if not keep_going():
                break
        else:
            next_cursor = [region, place_id]
            continue
        break
    else:
        if is_last_page:
            next_cursor = [region + 1, ""]
    commit()
    if next_cursor != [region, last_id]:
        state.put(cursor_key, next_cursor)
        if next_cursor[0] == region and next_cursor[1] != rows[-1][0]:
            remaining = [row for row in rows if row[0] > next_cursor[1]]
            state.put(page_key, [region, next_cursor[1], remaining, is_last_page])
    state.flush()


if __name__ == "__main__":
    print(json.dumps(query(sys.argv[1], int(sys.argv[2]), sys.argv[3])))
