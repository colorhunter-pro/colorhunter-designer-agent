import json
import unittest
from unittest.mock import patch

from city_catalogs import catalog_records, collect_city_catalogs
from collector import Page
from identity import Identities
from sheets import source_identity


URL = "https://example.org/catalog"
CITY = "Пенза"
REGION = "Пензенская область"


def page(*items, after=None):
    value = Page()
    value.feed('<script type="application/ld+json">' + json.dumps({
        "@type": "ItemList",
        "itemListElement": [{"@type": "ListItem", "item": item} for item in items],
    }) + '</script>')
    if after:
        value.feed(f'<a href="{after}" rel="next">Next</a>')
    return value


def person(name, path, city=CITY):
    return {"@type": "Person", "name": name, "url": path, "jobTitle": "Дизайнер интерьера",
            "address": {"addressCountry": "RU", "addressLocality": city}}


class State:
    def __init__(self):
        self.entries = {}

    def put(self, key, value):
        self.entries[key] = value

    def put_many(self, entries):
        self.entries.update(entries)

    def flush(self):
        pass


class CatalogTests(unittest.TestCase):
    def test_batch_evidence_is_tied_to_each_profile_and_city(self):
        listing = page(person("Первый дизайнер", "/profile/1?ref=catalog"),
                       person("Другой город", "/profile/2", "Самара"),
                       person("Чужая ссылка", "https://example.net/profile/3"))
        count, records = catalog_records(listing, URL, CITY, REGION)
        self.assertEqual(count, 3)
        record, = records.values()
        self.assertEqual(record["source_url"], "https://example.org/profile/1")
        self.assertEqual(source_identity(record["source_note"]), record["_source_id"])
        self.assertIn(REGION, record["source_note"])

    def test_failed_commit_replays_page_without_fetching_it_again(self):
        state = State()
        feeds = json.dumps([{"city": CITY, "region": REGION, "url": URL}])
        accepted_urls = []

        def accept(record):
            accepted_urls.append(record["source_url"])
            return True

        def fail():
            raise RuntimeError("unconfirmed append")

        with patch("city_catalogs.Collector.page", side_effect=[
            page(person("Первый дизайнер", "/profile/1"), after="?page=2"),
            page(person("Второй дизайнер", "/profile/2")),
        ]) as fetch:
            with self.assertRaises(RuntimeError):
                collect_city_catalogs(feeds, state, {}, keep_going=lambda: True, accept=accept, commit=fail)
            report = {}
            collect_city_catalogs(feeds, state, report, keep_going=lambda: True, accept=accept, commit=lambda: None)
            self.assertEqual([call.args[0] for call in fetch.call_args_list], [URL, URL + "?page=2"])
        self.assertEqual(accepted_urls, ["https://example.org/profile/1", "https://example.org/profile/1",
                                         "https://example.org/profile/2"])
        self.assertEqual(report["city_catalogs"]["verified"], 2)

    def test_identity_normalizes_numbers_and_social_accounts(self):
        index = Identities()
        index.add("Первый дизайнер", phone="8 (900) 555-23-23", socials=["https://telegram.me/studio"])
        self.assertEqual(index.match({"name": "Иное имя", "phone": "+7 900 555 2323"}), "duplicate_contact")
        self.assertEqual(index.match({"name": "Иное имя", "other_links": "https://t.me/Studio/"}), "duplicate_contact")
