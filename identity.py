"""Conservative duplicate rules for personal and studio identities."""
import re
import unicodedata
from collections import defaultdict


def key(value):
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(re.findall(r"[^\W_]+", text))


def name_key(value):
    # The legacy register may put the surname first.
    return " ".join(sorted(key(value).split()))


class Identities:
    def __init__(self, profiles=()):
        self.profiles = set(profiles)
        self.names = defaultdict(set)
        self.studios = set()

    def add(self, name, company="", profile=None):
        name, company = name_key(name), key(company)
        if profile:
            self.profiles.add(profile)
        if company:
            self.studios.add(company)
        if name:
            self.names[name].add(company)

    def match(self, record):
        if record["instagram_url"] in self.profiles:
            return "duplicate_instagram"
        name, company = name_key(record["name"]), key(record.get("company"))
        matches = self.names.get(name, set())
        if matches and (not company or "" in matches or company in matches):
            return "duplicate_name"
        if company and company in self.studios:
            return "studio_match"
        return None
