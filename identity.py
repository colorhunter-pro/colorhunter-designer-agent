"""Conservative duplicate rules for personal and studio identities."""
import re
import unicodedata
from collections import defaultdict
from urllib.parse import urlsplit


def key(value):
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(re.findall(r"[^\W_]+", text))


def name_key(value):
    # The legacy register may put the surname first.
    return " ".join(sorted(key(value).split()))


def website_key(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        raw = value.strip()
        parts = urlsplit(raw if "://" in raw else "https://" + raw)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
            return None
        return parts.hostname.lower().removeprefix("www."), parts.path.rstrip("/").lower()
    except ValueError:
        return None


class Identities:
    def __init__(self, profiles=()):
        self.profiles = set(profiles)
        self.names = defaultdict(set)
        self.studios = set()
        self.websites = set()
        self.source_ids = set()
        self.target_count = None

    def add(self, name, company="", profile=None, *, website=None, source_id=None):
        name, company = name_key(name), key(company)
        if site := website_key(website):
            self.websites.add(site)
        if source_id:
            self.source_ids.add(source_id)
        if profile:
            self.profiles.add(profile)
        if company:
            self.studios.add(company)
        if name:
            self.names[name].add(company)

    def match(self, record):
        if record.get("instagram_url") in self.profiles:
            return "duplicate_instagram"
        if record.get("_source_id") in self.source_ids:
            return "duplicate_name"
        name, company = name_key(record["name"]), key(record.get("company"))
        if record.get("_studio") and (
            key(record["name"]) in self.studios or website_key(record.get("website")) in self.websites
        ):
            return "duplicate_name"
        matches = self.names.get(name, set())
        if matches and (not company or "" in matches or company in matches):
            return "duplicate_name"
        if company and company in self.studios:
            return "studio_match"
        return None
