"""Count OpenStreetMap studio leads using the public Overpass API."""
from datetime import datetime, timezone
import http.client
import json
import time
import urllib.error
from urllib.parse import urlencode

from geography import locality, russian_address
from collector import SourceError, read_url
from wikidata_source import USER_AGENT
from search_geography import LEGACY, REGIONS
from urllib.parse import urlsplit

ENDPOINT = "https://ovp.dresel.systems/api/interpreter"
ASIA_ENDPOINT = "https://ovp.dresel.systems/api-as/interpreter"
ALTERNATE_ENDPOINT = "https://overpass.private.coffee/api/interpreter"



def request_overpass(query, endpoint):
    suffix = "?" + urlencode({"data": query})
    attempts = ((endpoint, 0), (endpoint, 2), (ALTERNATE_ENDPOINT, 5))
    for index, (server, delay) in enumerate(attempts):
        if delay:
            time.sleep(delay)
        try:
            return read_url(server + suffix, {"User-Agent": USER_AGENT, "Accept": "application/json"},
                            max_body=512_000, content_type="application/json")
        except urllib.error.HTTPError as error:
            if error.code != 502 or index == len(attempts) - 1:
                raise SourceError(f"osm_http_{error.code}") from error


def discover_studios(*, include_candidates=False, public_directory=False, region_index=None):
    day = datetime.now(timezone.utc).date().toordinal()
    region = REGIONS[region_index] if region_index is not None else LEGACY[day % len(LEGACY)]
    endpoint = ASIA_ENDPOINT if region[1] >= 60 else ENDPOINT
    bbox = ",".join(map(str, region))
    scope = '(area.country)'
    country = 'area["ISO3166-1"="RU"][admin_level=2]->.country;'
    output = "out tags;" if region_index is not None else "out tags 100;"
    query = (
        f'[out:json][timeout:10];{country}(nwr["office"="interior_design"]({bbox}){scope};'
        f'nwr["craft"="interior_design"]({bbox}){scope};);{output}'
    )
    try:
        payload = request_overpass(query, endpoint)
        data = json.loads(payload)
        if data.get("remark"):
            raise SourceError("osm_incomplete_response")
        studios = [item["tags"] for item in data["elements"]]
        metrics = {
            "studio_leads": len(studios),
            "with_website": sum(bool(item.get("website") or item.get("contact:website")) for item in studios),
            "attribution": "© OpenStreetMap contributors (ODbL): https://www.openstreetmap.org/copyright",
        }
        if not include_candidates:
            return metrics
        candidates = []
        for item, studio in zip(data["elements"], studios):
            if public_directory:
                name, kind, object_id = studio.get("name"), item.get("type"), item.get("id")
                if (isinstance(name, str) and name.strip() and kind in {"node", "way", "relation"}
                        and type(object_id) is int and object_id > 0
                        and any(studio.get(tag) == "interior_design" for tag in ("office", "craft"))):
                    url = f"https://www.openstreetmap.org/{kind}/{object_id}"
                    record = {
                        "name": name.strip(), "company": name.strip(), "source_url": url,
                        "source_note": url + " | " + metrics["attribution"],
                        "specialization": "Дизайн интерьеров", "_studio": True, "_open_data": True,
                        "_source_id": f"osm:{kind}/{object_id}",
                    }
                    country_tag = studio.get("addr:country")
                    city = (
                        russian_address(country_tag, studio.get("addr:city"), studio.get("addr:region"))
                        if country_tag else locality(studio.get("addr:city")) or locality(studio.get("addr:region"))
                    )
                    if city:
                        record.update(city=city, _geography="RU")
                    website = studio.get("website") or studio.get("contact:website")
                    if isinstance(website, str):
                        try:
                            parts = urlsplit(website)
                            if parts.scheme in {"http", "https"} and parts.hostname and not parts.username:
                                record["website"] = website
                        except ValueError:
                            pass
                    candidates.append(record)
                continue
            url = studio.get("website") or studio.get("contact:website")
            if not isinstance(url, str):
                continue
            try:
                parts = urlsplit(url)
                if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.fragment:
                    continue
            except ValueError:
                continue
            name = studio.get("name")
            candidates.append({"source_url": url, "company": name if isinstance(name, str) else ""})
        metrics["candidates"] = len(candidates)
        return candidates, metrics
    except (OSError, http.client.HTTPException) as error:
        raise SourceError("osm_network_error") from error
    except (ValueError, KeyError, TypeError, LookupError) as error:
        raise SourceError("osm_invalid_response") from error
