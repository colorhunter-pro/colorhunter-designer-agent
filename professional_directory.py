"""Build directory records from public Places data and earlier professional evidence."""
from collections import Counter
import re
from urllib.parse import urlsplit
from uuid import UUID

from identity import key
from geography import russian_address
from overture_source import ATTRIBUTION

INTERIOR = re.compile(r"интерьер|interiors?\b|\bintdesign", re.I)
PRACTICE = re.compile(
    r"\b(?:дизайн\w*|design)\s+[-–—]?\s*(?:студи\w*|бюро|studio|buro|bureau|workshop)|"
    r"\b(?:студи\w*|бюро|studio|buro|bureau)\s+[-–—]?\s*(?:дизайн\w*|design)|"
    r"\b(?:designstudio|architects?)\b|архитектур\w*\s+(?:бюро|студи\w*)",
    re.I,
)
NON_PRACTICE = re.compile(
    r"магазин|поставщи|шоу[\s-]*рум|\bshowroom\b|\bstore\b|"
    r"салон|текстил|мебел|деревянн|керамогранит|мрамор|паркет|"
    r"штор|обои|стекл|лестниц|лепнин|камины|потолк|вентиляц|стабилизирован|"
    r"плинтус|багет|фасад|предметы интерьера|галере|\bgallery\b|"
    r"курсы|школа|блог|альянс|союз дизайнер|телевизор|\b(?:retroff|ardefo|mirrotech)\b|valentin yudashkin", re.I,
)
GENERIC = {
    "дизайн интерьера", "дизайн интерьеров", "дизайнер интерьеров", "дизайнер интерьера",
    "студия дизайна интерьера", "студия дизайна интерьеров", "бюро интерьеров",
    "архитектурные проекты", "interior design", "design studio",
}


def public_url(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme in {"http", "https"} and parts.hostname and not parts.username:
            return value
    except ValueError:
        pass
    return None


def overture_record(lead):
    """Use the licensed place record as evidence of a named professional practice."""
    if lead.get("discovery_only"):
        return None
    name = lead.get("name")
    if not isinstance(name, str) or not key(name) or len(name) > 200:
        return None
    name = " ".join(name.split())
    if key(name) in GENERIC or NON_PRACTICE.search(name) or not (INTERIOR.search(name) or PRACTICE.search(name)):
        return None
    release = lead.get("release")
    if not isinstance(release, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        return None
    try:
        place_id = str(UUID(lead["place_id"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    source = f"https://stac.overturemaps.org/{release}/places/place/collection.json"
    record = {
        "name": name, "company": name, "_studio": True, "_source_id": place_id,
        "specialization": "Дизайн интерьеров", "source_url": source, "source_note": f"{source} | GERS: {place_id} | {ATTRIBUTION}",
    }
    addresses = lead.get("addresses") or ()
    locations = {
        russian_address(address.get("country"), address.get("locality"), address.get("region"))
        for address in addresses if isinstance(address, dict)
    }
    if len(locations) == 1 and None not in locations:
        record.update(city=locations.pop(), _geography="RU")
    sites = list(dict.fromkeys(filter(None, map(public_url, lead.get("websites") or ()))))
    if len(sites) == 1:
        record["website"] = sites[0]
    return record


def reviewed_location_only(row):
    """Recover a rejection explicitly due to geography, using the prior source note."""
    if len(row) < 9 or row[0] != "Отклонена":
        return None
    _, name, company, _, evidence, _, kind, lead, note = row[:9]
    reason = key(note)
    location_only = (
        "не подтверждена" in reason and (
            "москва" in reason or "работа в москве" in reason
        ) and any(text in reason for text in ("авторское портфолио", "публичный источник привязывает"))
    )
    source = public_url(evidence) or public_url(lead)
    if not location_only or kind not in {"studio", "directory"} or not key(name) or not source:
        return None
    return {"name": name.strip(), "source_url": source, **({"company": company.strip()} if key(company) else {})}


def prepare_public_directory(leads, review_rows=()):
    counts = Counter()
    records = []
    for row in review_rows:
        if row and row[0] == "Отклонена":
            counts["rejected_review_checked"] += 1
            if record := reviewed_location_only(row):
                records.append(record)
                counts["recovered_review"] += 1
    for lead in leads:
        counts["overture_checked"] += 1
        if record := overture_record(lead):
            records.append(record)
            counts["overture_qualified"] += 1
        else:
            counts["overture_not_qualified"] += 1
    return records, counts
