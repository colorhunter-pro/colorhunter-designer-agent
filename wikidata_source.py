"""Discover Russian interior designers through the public Wikidata API."""
import http.client
import json
import re
import urllib.error
from urllib.parse import urlencode, urlsplit

from geography import locality
from collector import SourceError, read_url
from main import normalize_profile
from search_geography import MILLION_CITIES

ENDPOINT = "https://query.wikidata.org/sparql"
USER_AGENT = (
    "ColorHunterDesignerAgent/1.0 "
    "(https://github.com/colorhunter-pro/colorhunter-designer-agent)"
)
QUERY = """
SELECT DISTINCT ?person ?name ?handle ?website ?cityLabel WHERE {
  ?person wdt:P31 wd:Q5;
          wdt:P106 wd:Q2133309.
  OPTIONAL { ?person wdt:P2003 ?handle. }
  OPTIONAL { ?person wdt:P856 ?website. }
  ?person wdt:P937 ?city.
  ?city wdt:P17 wd:Q159; rdfs:label ?cityLabel.
  FILTER(LANG(?cityLabel) = "ru")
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
        city = locality(row.get("cityLabel", {}).get("value"))
        if city:
            record.update(city=city, _geography="RU")
        website = row.get("website", {}).get("value", "")
        try:
            parts = urlsplit(website)
            if parts.scheme in {"http", "https"} and parts.hostname and not parts.username:
                record.setdefault("website", website)
        except ValueError:
            pass
    return list(candidates.values()), {"bindings": len(bindings), "candidates": len(candidates),
                                       "attribution": "Wikidata (CC0)"}


REGIONAL_PAGE = 100


PRACTICE_DESCRIPTION = re.compile(
    r"студи[яию] дизайна интерьер|interior design (?:studio|firm|bureau)", re.I
)


def confirmed_studio_ids(records):
    """Check organization descriptions and types through the bounded entity API."""
    allowed = set()
    ids = [record["_source_id"].split(":", 1)[1] for record in records]
    for offset in range(0, len(ids), 50):
        group = ids[offset:offset + 50]
        query = urlencode({
            "action": "wbgetentities", "ids": "|".join(group), "languages": "ru|en",
            "props": "claims|descriptions", "format": "json",
        })
        payload = read_url("https://www.wikidata.org/w/api.php?" + query,
                           {"User-Agent": USER_AGENT, "Accept": "application/json"})
        entities = json.loads(payload)["entities"]
        for item, entity in entities.items():
            types = entity.get("claims", {}).get("P31", ())
            descriptions = entity.get("descriptions", {}).values()
            if any(
                claim.get("rank") != "deprecated"
                and claim.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id") == "Q4387609"
                for claim in types
            ) or any(PRACTICE_DESCRIPTION.search(label["value"]) for label in descriptions):
                allowed.add(item)
    return allowed


def discover_page(phase, after, *, studios=False):
    """Page by item URI through metro work locations, then the national result."""
    if phase not in (0, 1) or after and not re.fullmatch(r"https?://www\.wikidata\.org/entity/Q[1-9]\d*", after):
        raise SourceError("wikidata_invalid_cursor")
    if phase == 0:
        labels = " ".join(json.dumps(name, ensure_ascii=False) + "@ru" for name, _, _ in MILLION_CITIES)
        geography = f"""
            VALUES ?locationLabel {{ {labels} }}
            ?city rdfs:label ?locationLabel; wdt:P17 wd:Q159.
            ?person wdt:P937 ?city.
        """
    else:
        geography = """
            ?person wdt:P937 ?city.
            ?city wdt:P17 wd:Q159; rdfs:label ?locationLabel.
            FILTER(LANG(?locationLabel) = "ru")
        """
    classification = "?person wdt:P31 wd:Q5; wdt:P106 wd:Q2133309."
    if studios:
        geography = geography.replace("wdt:P937", "wdt:P159")
        classification = """
            ?person wdt:P101 wd:Q179232; wdt:P31/wdt:P279* wd:Q43229.
            FILTER NOT EXISTS { ?person wdt:P576 ?closed. }

        """
    query = f"""
        SELECT ?person (SAMPLE(?label) AS ?name) (SAMPLE(?site) AS ?website) (SAMPLE(?locationLabel) AS ?cityLabel) WHERE {{
            {classification}
            {geography}
            FILTER(STR(?person) > {json.dumps(after)})
            OPTIONAL {{ ?person wdt:P856 ?site. }}
            ?person rdfs:label ?label.
            FILTER(LANG(?label) = "ru" || LANG(?label) = "en")
        }}
        GROUP BY ?person ORDER BY STR(?person) LIMIT {REGIONAL_PAGE}
    """
    url = ENDPOINT + "?" + urlencode({"query": query, "format": "json"})
    try:
        payload = read_url(url, {"User-Agent": USER_AGENT, "Accept": "application/sparql-results+json"})
        bindings = json.loads(payload)["results"]["bindings"]
        records, metrics = prepare_public(bindings)
        if studios:
            confirmed = confirmed_studio_ids(records)
            records = [record for record in records if record["_source_id"].split(":", 1)[1] in confirmed]
            metrics["candidates"] = len(records)
            for record in records:
                record.update(company=record["name"], _studio=True)
        if len(bindings) < REGIONAL_PAGE:
            return records, metrics, [phase + 1, ""]
        last = bindings[-1]["person"]["value"]
        if not re.fullmatch(r"https?://www\.wikidata\.org/entity/Q[1-9]\d*", last) or last <= after:
            raise SourceError("wikidata_invalid_page")
        return records, metrics, [phase, last]
    except urllib.error.HTTPError as error:
        raise SourceError(f"wikidata_http_{error.code}") from error
    except (OSError, http.client.HTTPException) as error:
        raise SourceError("wikidata_network_error") from error
    except (ValueError, KeyError, TypeError, LookupError) as error:
        raise SourceError("wikidata_invalid_response") from error


if __name__ == "__main__":
    try:
        _, summary = discover(set())
    except SourceError as error:
        print(json.dumps({"error": str(error)}))
        raise SystemExit(1)
    print(json.dumps(summary, sort_keys=True))
