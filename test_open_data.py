import json
import unittest
from unittest.mock import patch

from identity import Identities
from wikidata_source import prepare, prepare_public
from osm_source import discover_studios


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

    def test_wikidata_occupation_is_importable_without_instagram(self):
        bindings = [{"name": {"value": "Анна Пример"},
                     "person": {"value": "http://www.wikidata.org/entity/Q123"}}]
        records, metrics = prepare_public(bindings * 2)
        self.assertEqual(metrics["candidates"], 1)
        self.assertEqual(records[0]["source_url"], "https://www.wikidata.org/wiki/Q123")
        self.assertNotIn("instagram_url", records[0])
        identities = Identities()
        identities.add("Old Label", source_id="wikidata:Q123")
        self.assertEqual(identities.match(records[0]), "duplicate_name")

    def test_osm_uses_named_qualified_business_without_website(self):
        elements = [{"type": "node", "id": 123,
                     "tags": {"name": "Example Studio", "office": "interior_design"}},
                    {"type": "way", "id": 456, "tags": {"name": "Retail", "shop": "furniture"}}]
        with patch("osm_source.request_overpass", return_value=json.dumps({"elements": elements})):
            records, metrics = discover_studios(include_candidates=True, public_directory=True)
        self.assertEqual(metrics["candidates"], 1)
        self.assertEqual(records[0]["source_url"], "https://www.openstreetmap.org/node/123")
        self.assertNotIn("instagram_url", records[0])
