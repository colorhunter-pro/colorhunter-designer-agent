import unittest

from identity import Identities
from wikidata_source import prepare


class IdentityTests(unittest.TestCase):
    def test_normalizes_reordered_russian_names_and_studio(self):
        identities = Identities()
        identities.add("Семёнова Мария", "Студия «Пример»", "first")
        record = {"name": "Мария Семенова", "company": "студия пример", "instagram_url": "second"}
        self.assertEqual(identities.match(record), "duplicate_name")
        self.assertIsNone(identities.match({**record, "company": "Студия Восток"}))
        self.assertEqual(identities.match({**record, "company": ""}), "duplicate_name")
        self.assertEqual(identities.match({**record, "name": "Елена Орлова"}), "studio_match")
        self.assertEqual(identities.match({**record, "instagram_url": "first"}), "duplicate_instagram")


class DiscoveryTests(unittest.TestCase):
    def test_wikidata_sends_only_candidates_with_approved_https_source(self):
        base = {"name": {"value": "Анна Пример"}, "handle": {"value": "example_designer"}}
        allowed = {**base, "website": {"value": "https://studio.example/about"}}
        blocked = {**base, "website": {"value": "https://unapproved.example/"}}
        malformed = {**base, "handle": {"value": "bad?url"}}
        candidates, counts = prepare([allowed, allowed, blocked, malformed, base], {"studio.example"})
        self.assertEqual(counts, {"bindings": 5, "without_approved_website": 2, "invalid": 1, "candidates": 1})
        self.assertEqual(candidates[0]["instagram_url"], "https://www.instagram.com/example_designer/")
