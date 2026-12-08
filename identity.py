"""Conservative duplicate rules for personal and studio identities."""
import re
import unicodedata
from collections import defaultdict
from urllib.parse import urlsplit

DUPLICATES = {"duplicate_instagram", "duplicate_name", "duplicate_contact"}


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


def contact_keys(phone, links):
    result = set()
    for part in re.split(r"[,;\n/]+", str(phone or "")):
        digits = re.sub(r"\D", "", part)
        if len(digits) == 10:
            digits = "7" + digits
        if len(digits) == 11 and digits.startswith("8"):
            digits = "7" + digits[1:]
        if 11 <= len(digits) <= 15:
            result.add(("phone", digits))
    for value in links:
        if not isinstance(value, str):
            continue
        for link in re.findall(r'(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|vk\.com|'
                               r'vk\.ru|instagram\.com|dzen\.ru|wa\.me|max\.ru)/[^\s;,<>"|]+', value, re.I):
            site = website_key(link)
            if site and site[1] and site[1] not in {"/share", "/joinchat", "/s"}:
                host, path = site
                host = {"telegram.me": "t.me", "vk.ru": "vk.com"}.get(host, host)
                result.add((host, path))
    return result


class Identities:
    def __init__(self, profiles=()):
        self.profiles = set(profiles)
        self.names = defaultdict(set)
        self.studios = set()
        self.websites = set()
        self.source_ids = set()
        self.contacts = set()
        self.target_count = None

    def add(self, name, company="", profile=None, *, website=None, source_id=None, phone=None, socials=()):
        name, company = name_key(name), key(company)
        self.contacts.update(contact_keys(phone, socials))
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

    def add_record(self, record):
        self.add(record["name"], record.get("company"), record.get("instagram_url"),
                 website=record.get("website"), source_id=record.get("_source_id"),
                 phone=record.get("phone"), socials=(record.get("other_links"),))

    def match(self, record):
        if record.get("instagram_url") in self.profiles:
            return "duplicate_instagram"
        if self.contacts & contact_keys(record.get("phone"), (record.get("other_links"),)):
            return "duplicate_contact"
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
