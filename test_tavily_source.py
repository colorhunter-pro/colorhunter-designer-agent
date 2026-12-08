from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from collector import SourceError
from tavily_source import discover_portfolios, require_free_quota


class TavilyTests(unittest.TestCase):
    def test_paid_and_paygo_are_rejected(self):
        account = {"current_plan": "Researcher", "plan_limit": 1000, "plan_usage": 987,
                   "paygo_usage": 0, "paygo_limit": None}
        require_free_quota({"account": account})
        for change in ({"current_plan": "Project"}, {"paygo_limit": 10}, {"plan_usage": 1000}):
            with self.assertRaises(SourceError):
                require_free_quota({"account": {**account, **change}})

    def test_scheduled_search_only_returns_approved_evidence_pages(self):
        account = {"current_plan": "Researcher", "plan_limit": 1000, "plan_usage": 999,
                   "paygo_usage": 0, "paygo_limit": 0}
        title = "Анна Пример — дизайнер интерьера"
        result = {"usage": {"credits": 1}, "results": [
            {"url": "https://studio.example/anna", "title": title},
            {"url": "https://studio.example/anna", "title": title},
            {"url": "https://instagram.com/anna", "title": title},
            {"url": "https://m.instagram.com/anna", "title": title},
            {"url": "https://studio.example@unapproved.example/anna", "title": title},
            {"url": "https://studio.example/about", "title": "About the studio"},
            {"url": "https://studio.example/about?ref=search", "title": title},
            {"url": "https://unapproved.example/anna", "title": title},
            None,
        ]}
        report = {}
        with patch("tavily_source.request", side_effect=[{"account": account}, result]) as request:
            candidates = discover_portfolios({"TAVILY_API_KEY": "test-key"}, {"studio.example", "m.instagram.com"}, report)
        self.assertEqual(candidates, [
            {"name": "Анна Пример", "source_url": "https://studio.example/anna"},
            {"source_url": "https://studio.example/about"},
        ])
        self.assertEqual(report["result_statuses"], [
            "queued_named", "duplicate_url", "instagram_is_not_evidence", "instagram_is_not_evidence", "invalid_url",
            "queued_structured_person", "noncanonical_url", "unapproved_domain", "invalid_url",
        ])
        self.assertEqual(report["reported_credits"], 1)
        self.assertEqual(request.call_count, 2)
        payload = request.call_args.args[2]
        self.assertEqual((payload["search_depth"], payload["max_results"]), ("basic", 20))
        self.assertFalse(payload["auto_parameters"])
        self.assertEqual(payload["exclude_domains"], ["instagram.com", "www.instagram.com"])
        self.assertEqual(payload["include_domains"], ["studio.example"])


    def test_empty_allowlist_uses_basic_open_discovery(self):
        account = {"current_plan": "Researcher", "plan_limit": 1000, "plan_usage": 999,
                   "paygo_usage": 0, "paygo_limit": 0}
        result = {"usage": {"credits": 1}, "results": [
            {"url": "https://studio.example/anna", "title": "Анна Пример — дизайнер интерьера"},
        ]}
        report = {}
        with patch("tavily_source.request", side_effect=[{"account": account}, result]) as request:
            candidates = discover_portfolios({"TAVILY_API_KEY": "test-key"}, set(), report)
        self.assertEqual(candidates, [])
        self.assertEqual(report["result_statuses"], ["unapproved_domain"])
        self.assertNotIn("include_domains", request.call_args.args[2])
        self.assertIn("instagram.com", request.call_args.args[2]["exclude_domains"])

    def test_evidence_search_rotates_source_types_and_keeps_instagram_as_a_link_hint(self):
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        account = {"current_plan": "Researcher", "plan_limit": 1000, "plan_usage": 999,
                   "paygo_usage": 0, "paygo_limit": 0}
        result = {"usage": {"credits": 1}, "results": []}
        for hour, phrase in enumerate(("официальный сайт дизайнера",
                                       "официальный сайт студии",
                                       "профессиональный каталог")):
            with self.subTest(phrase=phrase), patch(
                "tavily_source.request", side_effect=[{"account": account}, result]
            ) as request:
                discover_portfolios({"TAVILY_API_KEY": "test-key"}, set(), {},
                                    now=epoch + timedelta(hours=hour * 10))
                self.assertEqual(request.call_count, 2)
                query = request.call_args.args[2]["query"]
                self.assertIn("Москва", query)
                self.assertIn(phrase, query)
                self.assertIn("Instagram", query)

    def test_city_leads_reserve_hour_and_queue_hosts_for_policy_review(self):
        from tavily_source import CITY_CURSOR, CITY_SEARCH_MARKER, collect_city_leads

        class State:
            def __init__(self):
                self.entries = {}

            def put(self, key, value):
                self.entries[key] = value

            def put_many(self, entries):
                self.entries.update(entries)

            def flush(self):
                pass

        state = State()
        account = {"current_plan": "Researcher", "plan_limit": 1000, "plan_usage": 93,
                   "paygo_usage": 0, "paygo_limit": 0}
        result = {"usage": {"credits": 1}, "results": [
            {"url": "https://studio.example.com/anna"},
            {"url": "https://studio.example.com/about"},
            {"url": "https://instagram.com/anna"},
        ]}
        report = {}
        with patch("tavily_source.request", side_effect=[{"account": account}, result]) as call:
            collect_city_leads({"TAVILY_API_KEY": "test-key"}, state, report, hour=0)
            collect_city_leads({"TAVILY_API_KEY": "test-key"}, state, {}, hour=0)
        self.assertEqual(call.call_count, 2)
        self.assertIn("дизайнер интерьера Пенза", call.call_args.args[2]["query"])
        self.assertEqual(state.entries[CITY_SEARCH_MARKER], 0)
        self.assertEqual(report["new_domains"], 1)
        self.assertIn("official-referral-v1:studio.example.com", state.entries)
        self.assertEqual(state.entries[CITY_CURSOR], 1)
        with patch("tavily_source.request", side_effect=[{"account": account}, result]) as call:
            collect_city_leads({"TAVILY_API_KEY": "test-key"}, state, {}, hour=2)
        self.assertIn("дизайнер интерьера Саратов", call.call_args.args[2]["query"])
        self.assertEqual(state.entries[CITY_CURSOR], 2)

    def test_nationwide_rotation_distinguishes_cities_with_same_name(self):
        from tavily_source import CITY_ROTATION

        self.assertEqual(len(CITY_ROTATION), 1126)
        self.assertEqual(len({query_city for _, query_city in CITY_ROTATION}), len(CITY_ROTATION))
        self.assertEqual(sum(name == "Киров" and query != name for name, query in CITY_ROTATION), 2)
