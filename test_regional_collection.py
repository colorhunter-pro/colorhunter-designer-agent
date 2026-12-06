import unittest
from unittest.mock import Mock, patch

from collector import SourceError
from regional_collection import collect_regions
from search_geography import LEGACY, MILLION_CITIES, REGIONS


class FakeCheckpoint:
    write = True

    def __init__(self):
        self.entries = {}

    def put(self, key, value):
        self.entries[key] = value

    def put_many(self, entries):
        self.entries.update(entries)

    def flush(self):
        pass


class RegionalCollectionTests(unittest.TestCase):
    def test_keeps_legacy_cursor_and_has_million_city_prefix(self):
        self.assertEqual(REGIONS[:len(LEGACY)], LEGACY)
        self.assertEqual(len(MILLION_CITIES), 16)
        self.assertGreater(len(REGIONS), 100)

    def test_hourly_limit_resumes_from_saved_page_without_new_request(self):
        state = FakeCheckpoint()
        environment = {"INSTAGRAM_ENABLE_WIKIDATA": "true", "INSTAGRAM_ENABLE_OVERTURE": "false"}
        records = [{"_source_id": "wikidata:Q" + str(i), "name": str(i)} for i in range(1, 4)]
        accepted = []

        def accept(record):
            accepted.append(record["name"])
            return True

        with patch("regional_collection.discover_page", return_value=(records, {"bindings": 3}, [1, ""])) as get:
            collect_regions(environment, state, {}, keep_going=lambda: len(accepted) < 2,
                            accept=accept, commit=lambda: None)
            self.assertEqual(accepted, ["1", "2"])
            collect_regions(environment, state, {}, keep_going=lambda: len(accepted) < 3,
                            accept=accept, commit=lambda: None)
            get.assert_called_once_with(0, "")
        self.assertEqual(accepted, ["1", "2", "3"])

    def test_failed_write_does_not_consume_saved_queue(self):
        state = FakeCheckpoint()
        environment = {"INSTAGRAM_ENABLE_WIKIDATA": "true", "INSTAGRAM_ENABLE_OVERTURE": "false"}
        failure = Mock(side_effect=RuntimeError("write_unconfirmed"))
        records = [{"_source_id": "wikidata:Q1", "name": "Example"}]
        with patch("regional_collection.discover_page", return_value=(records, {"bindings": 1}, [2, ""])):
            with self.assertRaisesRegex(RuntimeError, "write_unconfirmed"):
                collect_regions(environment, state, {}, keep_going=lambda: True, accept=lambda _: True, commit=failure)
        self.assertEqual(state.entries["regional-discovery-v1:wikidata"], [2, ""])
        self.assertNotIn("regional-queue-v1:wikidata", state.entries)

    def test_one_unavailable_source_does_not_stop_the_next(self):
        state = FakeCheckpoint()
        environment = {"INSTAGRAM_ENABLE_WIKIDATA": "true", "INSTAGRAM_ENABLE_OVERTURE": "true"}
        report = {}
        with patch("regional_collection.discover_page", side_effect=SourceError("wikidata_http_429")), \
             patch("regional_collection.discover_candidates", side_effect=SourceError("overture_unavailable")) as get:
            collect_regions(environment, state, report, keep_going=lambda: True,
                            accept=lambda _: False, commit=lambda: None)
        get.assert_called_once()
        self.assertEqual(report["wikidata"]["discovery_status"], "wikidata_http_429")
        self.assertEqual(report["overture"]["discovery_status"], "overture_unavailable")

    def test_registered_source_uses_shared_queue_and_resume(self):
        from regional_collection import PREFIX, RegionalSource, store_page

        state = FakeCheckpoint()
        cursor_key = "regional-discovery-v1:example"
        record = {"_source_id": "example:1", "name": "Example Studio", "city": "Москва"}

        def fetch():
            store_page(state, "example", [record], cursor_key, 1)

        source = RegionalSource(
            "example", "Example", cursor_key, 0, bool, fetch, PREFIX + "example:", lambda lead: lead,
        )
        accept = Mock(return_value=True)
        with patch("regional_collection.regional_sources", return_value=(source,)):
            collect_regions({}, state, {}, keep_going=lambda: True, accept=accept, commit=lambda: None)
        accept.assert_called_once_with(record)
        self.assertEqual(state.entries[cursor_key], 1)
        self.assertEqual(state.entries["regional-queue-v1:example"], 1)
