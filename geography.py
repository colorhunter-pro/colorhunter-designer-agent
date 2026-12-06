"""Location evidence shared by source adapters and the publication gate."""
import re

from search_geography import MILLION_CITIES

COUNTRIES = {"ru", "rus", "russia", "russian federation", "россия", "российская федерация"}
PROFESSION = re.compile(
    r"\b(?:interior design(?:er|ers)?|дизайнер\w* интерьер\w*|дизайн\w* интерьер\w*)\b", re.I
)
CITIES = {name.casefold(): name for name, _, _ in MILLION_CITIES}
CITIES.update({"moscow": "Москва", "st petersburg": "Санкт-Петербург",
               "saint petersburg": "Санкт-Петербург"})
GENERIC = COUNTRIES | {"рф", "онлайн", "удалённо", "remote", "worldwide", "-", "—"}


def locality(value):
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    if not 2 <= len(value) <= 100 or not any(c.isalpha() for c in value) or value.casefold() in GENERIC:
        return None
    return CITIES.get(value.casefold(), value)


def russian_address(country, city, region=None):
    if isinstance(country, str) and country.strip().casefold() in COUNTRIES:
        return locality(city) or locality(region)
    return None


def publishable(record):
    return (
        record.get("_geography") == "RU"
        and bool(locality(record.get("city")))
        and bool(PROFESSION.search(record.get("specialization") or ""))
    )
