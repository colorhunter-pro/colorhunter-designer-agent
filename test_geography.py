import json
import unittest
from unittest.mock import patch

from collector import Collector
from geography import publishable
from instagram_agent import reviewed_candidate
from osm_source import discover_studios
from professional_directory import overture_record
from wikidata_source import QUERY, prepare_public


class GeographyTests(unittest.TestCase):
    def test_manual_review_requires_location_and_profession(self):
        candidate = {
            "reviewed": True, "verification": "manual_external", "name": "Example Studio",
            "source_url": "https://studio.example/about", "specialization": "Дизайн интерьеров",
            "city": "Москва",
        }
        for change in ({}, {"country": "IT"}, {"country": "RU", "city": ""},
                       {"country": "RU", "specialization": "Продажа мебели"}):
            self.assertFalse(publishable(reviewed_candidate({**candidate, **change})))
        self.assertTrue(publishable(reviewed_candidate({**candidate, "country": "RU"})))

    def test_html_requires_address_linked_to_named_subject(self):
        page = '<h1>Example Designer</h1><p>Interior designer</p>'
        candidate = {"name": "Example Designer", "source_url": "https://studio.example/about"}
        for label, country, expected in [
            ("Different Designer", "RU", False), ("Example Designer", "IT", False),
            ("Example Designer", "RU", True),
        ]:
            example = {"@type": "Person", "name": label,
                       "address": {"addressCountry": country, "addressLocality": "Moscow"}}
            body = page + f'<script type="application/ld+json">{json.dumps(example)}</script>'
            collector = Collector({"studio.example"})
            with patch.object(collector, "fetch", side_effect=["User-agent: *", body]):
                record = collector.verify(candidate)
            self.assertEqual(publishable(record), expected)
            if expected:
                self.assertEqual(record["city"], "Москва")

    def test_legacy_osm_has_country_scope_and_rejects_foreign_address(self):
        payload = {"elements": [{"type": "node", "id": 1, "tags": {
            "name": "Example", "office": "interior_design", "addr:country": "BY", "addr:city": "Минск",
        }}]}
        with patch("osm_source.request_overpass", return_value=json.dumps(payload)) as request:
            records, _ = discover_studios(include_candidates=True, public_directory=True)
        self.assertIn('ISO3166-1"="RU', request.call_args.args[0])
        self.assertEqual(request.call_args.args[0].count("(area.country)"), 2)
        self.assertFalse(publishable(records[0]))

    def test_overture_requires_non_conflicting_russian_address(self):
        lead = {"name": "Example Design Studio", "release": "2026-01-01.0",
                "place_id": "00000000-0000-0000-0000-000000000001"}
        ru = {"country": "RU", "locality": "Москва"}
        self.assertFalse(publishable(overture_record(lead)))
        self.assertTrue(publishable(overture_record({**lead, "addresses": [ru]})))
        self.assertFalse(publishable(overture_record({
            **lead, "addresses": [ru, {"country": "IT", "locality": "Rome"}],
        })))

    def test_wikidata_requires_russian_work_location_not_citizenship(self):
        self.assertIn("wdt:P937", QUERY)
        self.assertNotIn("wdt:P27", QUERY)
        row = {"name": {"value": "Example"}, "person": {"value": "https://www.wikidata.org/entity/Q1"}}
        self.assertFalse(publishable(prepare_public([row])[0][0]))
        row["cityLabel"] = {"value": "Москва"}
        self.assertTrue(publishable(prepare_public([row])[0][0]))
