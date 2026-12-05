import unittest
from unittest.mock import patch

from collector import SourceError
from identity import Identities
from tavily_source import compare, pilot, profile_result, require_free_quota


class TavilyTests(unittest.TestCase):
    def test_paid_and_paygo_are_rejected(self):
        account = {"current_plan": "Researcher", "plan_limit": 1000, "plan_usage": 987,
                   "paygo_usage": 0, "paygo_limit": None}
        require_free_quota({"account": account})
        for change in ({"current_plan": "Project"}, {"paygo_limit": 10}, {"plan_usage": 991}):
            with self.assertRaises(SourceError):
                require_free_quota({"account": {**account, **change}})

    def test_only_direct_profiles_are_parsed(self):
        self.assertIsNone(profile_result({"url": "https://instagram.com/p/abc/"}))
        result = profile_result({"url": "https://instagram.com/studio/",
                                 "title": "Анна Пример (@studio) • Instagram"})
        self.assertEqual(result["name"], "Анна Пример")

    def test_deduplicates_both_tabs_and_name(self):
        profiles = {name: {"instagram_url": name, "name": label} for name, label in
                    [("target", ""), ("other", ""), ("new_link", "Анна Пример"), ("fresh", "")]}
        identities = Identities({"target", "other"})
        identities.add("Пример Анна")
        report = {}
        compare(profiles, identities, {"target"}, report)
        self.assertEqual([report[k] for k in ("duplicates_target_instagram",
                                             "duplicates_other_only_instagram",
                                             "duplicates_name", "unmatched_leads")], [1, 1, 1, 1])

    def test_pilot_uses_at_most_ten_basic_searches_and_reads_only(self):
        account = {"current_plan": "Researcher", "plan_limit": 1000, "plan_usage": 0,
                   "paygo_usage": 0, "paygo_limit": 0}
        result = {"usage": {"credits": 1}, "results": []}
        report = dict.fromkeys(("attempted", "completed", "reported_credits", "usage_responses", "results"), 0)
        with patch("tavily_source.Sheets") as sheets, patch("tavily_source.request") as request:
            sheets.return_value.snapshot.return_value = (set(), Identities())
            request.side_effect = [{"account": account}] + [result] * 10
            pilot({"TAVILY_API_KEY": "test-key"}, report)
        self.assertEqual(report["reported_credits"], 10)
        self.assertEqual(request.call_count, 11)
        for call in request.call_args_list[1:]:
            self.assertEqual(call.args[2]["search_depth"], "basic")
            self.assertFalse(call.args[2]["auto_parameters"])
        sheets.return_value.append_and_verify.assert_not_called()
