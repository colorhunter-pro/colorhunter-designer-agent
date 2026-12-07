from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from collector import Page
from official_sites import (
    COMPLETE, REFERRAL_PREFIX, SITE_PREFIX, collect_official_sites, referrals, site_queue,
)
from overture_source import CANDIDATE_PREFIX


class OfficialSitesTests(unittest.TestCase):
    def test_referrals_queue_only_approved_independent_practices(self):
        page = Page()
        page.feed("""
        <a href="https://another.example/works"><b>Студия</b> дизайна интерьеров</a>
        <a href="https://third.example/">Архитектурное бюро</a>
        <a href="https://www.inmyroom.ru/users/a/">Студия дизайна интерьеров</a>
        <a href="/news">Архитектурное бюро</a>
        """)
        hints = referrals(page, "https://first.example/")
        self.assertEqual(set(hints), {REFERRAL_PREFIX + "another.example", REFERRAL_PREFIX + "third.example"})
        hints[CANDIDATE_PREFIX + "region"] = {
            "websites": ["http://regional.example/projects"], "name": "Студия",
        }
        queue = site_queue(SimpleNamespace(entries=hints), {"another.example", "regional.example"}, {})
        self.assertIn("https://another.example/", queue)
        self.assertIn("https://regional.example/", queue)
        self.assertNotIn("https://third.example/", queue)

    @patch("official_sites.SOURCES", ())
    @patch("official_sites.inspect_site")
    def test_checkpoints_wait_for_confirmed_write_and_prevent_replay(self, inspect):
        url = "https://regional.example/"
        state = Mock()
        state.entries = {CANDIDATE_PREFIX + "region": {"websites": [url], "name": "Студия"}}
        state.put_many.side_effect = state.entries.update
        inspect.return_value = ({"name": "Студия"}, {}, None)
        accept = Mock(return_value=True)
        args = dict(keep_going=lambda: True, accept=accept, approved_hosts={"regional.example"})
        with self.assertRaises(RuntimeError):
            collect_official_sites(state, {}, commit=Mock(side_effect=RuntimeError), **args)
        self.assertNotIn(SITE_PREFIX + url, state.entries)
        collect_official_sites(state, {}, commit=Mock(), **args)
        self.assertEqual(state.entries[SITE_PREFIX + url], {"retry_at": COMPLETE, "reason": "verified"})
        collect_official_sites(state, {}, commit=Mock(), **args)
        self.assertEqual(inspect.call_count, 2)
