from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from collector import Page, SourceError
from site_policy import audit_host, collect_policy_sites, public_address, PREFIX
from overture_source import CANDIDATE_PREFIX


def page(html):
    result = Page()
    result.feed(html)
    return result


class SitePolicyTests(unittest.TestCase):
    @patch("site_policy.socket.getaddrinfo")
    def test_declines_mixed_public_and_private_dns(self, dns):
        dns.return_value = [(None, None, None, None, (address, 443))
                            for address in ("1.1.1.1", "127.0.0.1")]
        with self.assertRaisesRegex(SourceError, "non_public_destination"):
            public_address("studio.example")

    @patch("site_policy.PublicCollector")
    def test_robots_denial_blocks_without_reading_terms(self, collector):
        collector.return_value.page.side_effect = SourceError("robots_denied")
        result, record, _ = audit_host("studio.example", set())
        self.assertEqual((result["status"], result["reason"]), ("blocked", "robots_denied"))
        self.assertIsNone(record)
        collector.return_value.page.assert_called_once()

    @patch("site_policy.PublicCollector")
    def test_homepage_license_cannot_override_conflicting_terms(self, collector):
        collector.return_value.page.side_effect = [
            page('<head><link rel="license" href="https://creativecommons.org/licenses/by/4.0/"></head>'
                 '<body><a href="/terms">Terms</a></body>'),
            page("<h1>Scraping is prohibited without written consent</h1>"),
        ]
        result, record, _ = audit_host("studio.example", set())
        self.assertEqual(result["status"], "manual_review")
        self.assertEqual(result["reason"], "policy_restriction_or_conflict")
        self.assertIsNone(record)

    @patch("site_policy.PublicCollector")
    def test_licensed_current_professional_record_is_eligible(self, collector):
        collector.return_value.page.return_value = page("""
            <head><link rel="license" href="https://creativecommons.org/licenses/by/4.0/"></head>
            <body><h1>Студия Пример — дизайн интерьеров</h1><p>Псков</p>
            <script type="application/ld+json">
            {"@type": "ProfessionalService", "name": "Студия Пример",
             "url": "https://studio.example/", "description": "Дизайн интерьеров",
             "address": {"addressCountry": "RU", "addressLocality": "Псков"}}
            </script></body>
        """)
        result, record, _ = audit_host("studio.example", {"студия пример"})
        self.assertEqual(result["status"], "admitted")
        self.assertEqual(record["city"], "Псков")
        self.assertIn("creativecommons.org/licenses/by/4.0", record["source_note"])

    @patch("site_policy.audit_host")
    def test_manual_review_is_checkpointed_and_skipped_next_run(self, audit):
        entries = {CANDIDATE_PREFIX + "one": {"websites": ["https://studio.example/"], "name": "Пример"}}
        state = SimpleNamespace(entries=entries, put_many=entries.update)
        audit.return_value = ({"status": "manual_review", "reason": "no_explicit_open_license"}, None, {})
        accept = Mock()
        for _ in range(2):
            collect_policy_sites(state, {}, keep_going=lambda: True, accept=accept, commit=Mock())
        audit.assert_called_once()
        accept.assert_not_called()
        self.assertEqual(entries[PREFIX + "studio.example"]["status"], "manual_review")
