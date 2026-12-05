"""Count OpenStreetMap studio leads using the public Overpass API."""
from datetime import datetime, timezone
import http.client
import json
import urllib.error
from urllib.parse import urlencode

from collector import SourceError, read_url
from wikidata_source import USER_AGENT

ENDPOINT = "https://overpass-api.de/api/interpreter"
# Rotate bounded urban bounding boxes daily. Values are south, west, north, east.
REGIONS = (
    (55.55, 37.30, 55.95, 37.95),
    (59.79, 30.12, 60.07, 30.56),
    (56.71, 60.42, 56.94, 60.82),
    (55.69, 48.95, 55.92, 49.31),
    (54.90, 82.79, 55.15, 83.12),
)


def discover_studios():
    day = datetime.now(timezone.utc).date().toordinal()
    bbox = ",".join(map(str, REGIONS[day % len(REGIONS)]))
    query = (
        f'[out:json][timeout:10];(nwr["office"="interior_design"]({bbox});'
        f'nwr["craft"="interior_design"]({bbox}););out tags 100;'
    )
    try:
        payload = read_url(ENDPOINT + "?" + urlencode({"data": query}),
                           {"User-Agent": USER_AGENT, "Accept": "application/json"},
                           max_body=512_000, content_type="application/json")
        data = json.loads(payload)
        if data.get("remark"):
            raise SourceError("osm_incomplete_response")
        studios = [item["tags"] for item in data["elements"]]
        return {
            "studio_leads": len(studios),
            "with_website": sum(bool(item.get("website") or item.get("contact:website")) for item in studios),
            "attribution": "© OpenStreetMap contributors (ODbL): https://www.openstreetmap.org/copyright",
        }
    except urllib.error.HTTPError as error:
        raise SourceError(f"osm_http_{error.code}") from error
    except (OSError, http.client.HTTPException) as error:
        raise SourceError("osm_network_error") from error
    except (ValueError, KeyError, TypeError, LookupError) as error:
        raise SourceError("osm_invalid_response") from error
