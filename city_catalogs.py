"""Read approved, public Schema.org catalogs with one request per page."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import sha256
import json
import time
from urllib.parse import urljoin, urlsplit

from collector import Collector, SourceError, source_origin, structured_nodes, words
from geography import COUNTRIES, PROFESSION
from identity import key
from professional_directory import GENERIC, NON_PRACTICE, public_url
from regional_collection import drain

PRIORITY = ("Пенза", "Саратов", "Оренбург", "Уфа")
STATE = "city-catalog-v1:"
MAX_CITIES = 8
PAGE_BUDGET = 5
RETRY_SECONDS = 1800


def parse_feeds(raw):
    try:
        feeds = json.loads(raw)
        if not isinstance(feeds, list):
            raise ValueError
        normalized = {}
        seen_urls = set()
        for feed in feeds:
            city, region, url = (feed[field].strip() for field in ("city", "region", "url"))
            if not key(city) or not key(region) or not public_url(url):
                raise ValueError
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.netloc != parts.hostname or parts.fragment:
                raise ValueError
            if url in seen_urls:
                raise ValueError
            seen_urls.add(url)
            normalized.setdefault(city, []).append((region, url))
        return sorted(normalized.items(), key=lambda item: (
            PRIORITY.index(item[0]) if item[0] in PRIORITY else len(PRIORITY)
        ))
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise SourceError("invalid_city_catalog_configuration") from error


def profile_url(origin, listing, value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        url = urljoin(listing, value)
        parts = urlsplit(url)
        if (public_url(url) and source_origin(url, {urlsplit(origin).netloc}) == origin
                and parts.path not in {"", "/", urlsplit(listing).path}):
            return parts._replace(query="", fragment="").geturl()
    except (ValueError, SourceError):
        return None
    return None


def catalog_records(page, listing, city, region):
    count = 0
    records = {}
    origin = "https://" + urlsplit(listing).netloc
    nodes = list(structured_nodes(page.structured))
    for node in list(nodes):
        items = node.get("itemListElement")
        if isinstance(items, list):
            nodes.extend(item.get("item", item) for item in items if isinstance(item, dict))
    for node in nodes:
        if not isinstance(node, dict):
            continue
        kinds = node.get("@type", ())
        if isinstance(kinds, str):
            kinds = [kinds]
        if not isinstance(kinds, list):
            continue
        studio = any(kind in ("Organization", "LocalBusiness", "ProfessionalService") for kind in kinds)
        if not studio and "Person" not in kinds:
            continue
        count += 1
        name, role = node.get("name"), node.get("jobTitle") or node.get("serviceType")
        if (not key(name) or key(name) in GENERIC or NON_PRACTICE.search(name)
                or not isinstance(role, str) or not PROFESSION.search(role)):
            continue
        address = node.get("address")
        if not isinstance(address, dict) or key(address.get("addressLocality")) != key(city):
            continue
        country = address.get("addressCountry")
        if not isinstance(country, str) or country.casefold().strip() not in COUNTRIES:
            continue
        if address.get("addressRegion") and key(address["addressRegion"]) != key(region):
            continue
        url = profile_url(origin, listing, node.get("url") or node.get("@id"))
        if not url:
            continue
        identifier = sha256(url.encode()).hexdigest()
        records[identifier] = {
            "name": " ".join(name.split()), "city": city, "_geography": "RU", "_studio": studio,
            "specialization": "Дизайн интерьеров", "source_url": url,
            "source_note": f"{url} | Регион: {region} | Directory ID: {identifier}",
            "_source_id": "directory:" + identifier, "_channel": "city_catalogs",
            **({"company": " ".join(name.split())} if studio else {}),
        }
    return count, records


def collect_city_catalogs(raw, state, report, *, keep_going, accept, commit):
    feeds = parse_feeds(raw)
    metrics = report["city_catalogs"] = {
        "pages": 0, "leads": 0, "new_candidates": 0, "qualified": 0, "verified": 0, "queued": 0,
        "statuses": Counter(), "cities": 0,
    }
    prefix = STATE + "record:"
    drain(state, "city_catalogs", prefix, dict, accept, commit, keep_going, metrics)
    if not feeds:
        return
    collectors = {}
    rotation_key = STATE + "last-city"
    cities = [city for city, _ in feeds]
    previous = state.entries.get(rotation_key)
    start = (cities.index(previous) + 1) % len(cities) if previous in cities else 0
    ordered = feeds[start:] + feeds[:start]
    visited = []
    week = int(time.time()) // (7 * 86400)
    for _ in range(PAGE_BUDGET):
        if not keep_going():
            break
        now = int(time.time())
        active = []
        for city, catalogs in ordered:
            if city not in visited and len(visited) >= MAX_CITIES:
                continue
            ready = []
            for region, seed in catalogs:
                cursor = STATE + "feed:" + sha256(seed.encode()).hexdigest()
                progress = state.entries.get(cursor, {"url": seed})
                if not progress["url"] and progress.get("week", week) < week:
                    progress = {"url": seed}
                if progress["url"] and progress.get("retry_at", 0) <= now:
                    ready.append((city, region, seed, cursor, progress))
            if ready:
                active.extend(ready)
                if city not in visited:
                    visited.append(city)
        if not active:
            break

        def fetch_group(jobs):
            results = []
            for city, region, seed, cursor, progress in jobs:
                if not keep_going():
                    break
                host = urlsplit(seed).netloc
                client = collectors[host]
                url = progress["url"]
                try:
                    page = client.page(url)
                    title = words(" ".join(page.words[:12]))
                    if any(marker in title for marker in (
                        "making sure you re not a bot", "just a moment", "подтвердите что вы не робот",
                        "проверка браузера",
                    )):
                        client.rules["https://" + host] = SourceError("source_suspended")
                        raise SourceError("source_challenge")
                    count, records = catalog_records(page, url, city, region)
                    seen = progress.get("seen", []) + [url]
                    next_urls = set()
                    for link in page.next_links:
                        try:
                            after = urlsplit(urljoin(url, link))._replace(fragment="")
                            # Never follow a next link outside the approved listing path.
                            if after._replace(query="") == urlsplit(seed)._replace(query=""):
                                next_urls.add(after.geturl())
                        except ValueError:
                            continue
                    after = next(iter(next_urls)) if len(next_urls) == 1 else None
                    if not count and not after:
                        raise SourceError("catalog_schema_missing")
                    results.append((cursor, {"url": after if after not in seen else None,
                                             "seen": seen, "week": week}, count, records, "ok"))
                except SourceError as error:
                    status = str(error)
                    retry_after = 7 * 86400 if status == "robots_denied" else RETRY_SECONDS
                    results.append((cursor, {**progress, "retry_at": now + retry_after}, 0, {}, status))
            return results

        groups = {}
        for job in active:
            host = urlsplit(job[2]).netloc
            if host not in collectors:
                collectors[host] = Collector({host})
            groups.setdefault(host, []).append(job)
        with ThreadPoolExecutor(max_workers=MAX_CITIES) as pool:
            jobs = [pool.submit(fetch_group, group) for group in groups.values()]
            for future in as_completed(jobs):
                for cursor, progress, count, records, status in future.result():
                    metrics["statuses"][status] += 1
                    if status == "ok":
                        metrics["pages"] += 1
                    metrics["leads"] += count
                    saved = {prefix + identifier: record for identifier, record in records.items()
                             if prefix + identifier not in state.entries}
                    metrics["new_candidates"] += len(saved)
                    state.put_many({**saved, cursor: progress})
        drain(state, "city_catalogs", prefix, dict, accept, commit, keep_going, metrics)
    if visited:
        state.put(rotation_key, visited[-1])
        state.flush()
    metrics["cities"] = len(visited)
