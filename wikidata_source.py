"""Discover Russian interior designers through the public Wikidata API."""
import http.client
import json
import re
import urllib.error
from urllib.parse import urlencode, urlsplit

from collector import SourceError, read_url
from main import normalize_profile

ENDPOINT = "https://query.wikidata.org/sparql"
USER_AGENT = (
    "ColorHunterDesignerAgent/1.0 "
    "(https://github.com/colorhunter-pro/colorhunter-designer-agent)"
)
QUERY = """
SELECT DISTINCT ?person ?name ?handle ?website WHERE {
  ?person wdt:P31 wd:Q5;
          wdt:P106 wd:Q2133309.
  OPTIONAL { ?person wdt:P2003 ?handle. }
  OPTIONAL { ?person wdt:P856 ?website. }
  { ?person wdt:P27 wd:Q159. }
  UNION
  { ?person wdt:P937/wdt:P17 wd:Q159. }
  UNION
  { ?person wdt:P937 wd:Q159. }
  OPTIONAL { ?person rdfs:label ?russianName. FILTER(LANG(?russianName) = "ru") }
  OPTIONAL { ?person rdfs:label ?englishName. FILTER(LANG(?englishName) = "en") }
  BIND(COALESCE(?russianName, ?englishName) AS ?name)
  FILTER(BOUND(?name))
}
ORDER BY ?person ?handle ?website
LIMIT 200
"""


def discover(allowed_hosts, *, public_directory=False):
    url = ENDPOINT + "?" + urlencode({"query": QUERY, "format": "json"})
    try:
        payload = read_url(url, {"User-Agent": USER_AGENT, "Accept": "application/sparql-results+json"})
        bindings = json.loads(payload)["results"]["bindings"]
        return prepare_public(bindings) if public_directory else prepare(bindings, allowed_hosts)
    except urllib.error.HTTPError as error:
        raise SourceError(f"wikidata_http_{error.code}") from error
    except (OSError, http.client.HTTPException) as error:
        raise SourceError("wikidata_network_error") from error
    except (ValueError, KeyError, TypeError, LookupError) as error:
        raise SourceError("wikidata_invalid_response") from error


def prepare(bindings, allowed_hosts):
    counts = {"bindings": len(bindings), "without_approved_website": 0, "invalid": 0}
    candidates = []
    seen = set()
    for row in bindings:
        name = row["name"]["value"].strip()
        handle = row.get("handle", {}).get("value", "").strip()
        profile = normalize_profile("https://www.instagram.com/" + handle)
        if not name or not re.fullmatch(r"[a-zA-Z0-9._]{1,30}", handle) or not profile:
            counts["invalid"] += 1
            continue
        website = row.get("website", {}).get("value", "")
        try:
            parts = urlsplit(website)
        except ValueError:
            counts["invalid"] += 1
            continue
        if parts.scheme != "https" or parts.netloc.lower() not in allowed_hosts or parts.fragment:
            counts["without_approved_website"] += 1
            continue
        if (profile, website) in seen:
            continue
        seen.add((profile, website))
        # The collector must still corroborate the name and link on this domain.
        candidates.append({"reviewed": True, "source_type": "studio", "name": name,
                           "source_url": website, "instagram_url": profile})
    counts["candidates"] = len(candidates)
    return candidates, counts


def prepare_public(bindings):
    """Use the person's public occupation statement, without asserting a social handle."""
    candidates = {}
    for row in bindings:
        name = row.get("name", {}).get("value", "").strip()
        entity = row.get("person", {}).get("value", "")
        match = re.fullmatch(r"https?://www\.wikidata\.org/entity/(Q[1-9][0-9]*)", entity)
        if not name or not match:
            continue
        item = match[1]
        record = candidates.setdefault(item, {
            "name": name, "source_url": f"https://www.wikidata.org/wiki/{item}",
            "specialization": "Дизайн интерьеров", "_open_data": True, "_source_id": f"wikidata:{item}",
        })
        website = row.get("website", {}).get("value", "")
        try:
            parts = urlsplit(website)
            if parts.scheme in {"http", "https"} and parts.hostname and not parts.username:
                record.setdefault("website", website)
        except ValueError:
            pass
    return list(candidates.values()), {"bindings": len(bindings), "candidates": len(candidates),
                                       "attribution": "Wikidata (CC0)"}


if __name__ == "__main__":
    try:
        _, summary = discover(set())
    except SourceError as error:
        print(json.dumps({"error": str(error)}))
        raise SystemExit(1)
    print(json.dumps(summary, sort_keys=True))
