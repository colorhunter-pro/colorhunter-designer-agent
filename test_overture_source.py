from collections import Counter
import unittest
from unittest.mock import Mock, patch

from collector import Collector
from overture_source import CANDIDATE_PREFIX, PAGE_SIZE, RELEASE, collect


class OvertureTests(unittest.TestCase):
    def test_requires_person_link_and_visible_name(self):
        collector = Collector({"studio.example"})
        html = """
        <p>Example Designer</p><a href="https://instagram.com/example_designer/">Instagram</a>
        <script type="application/ld+json">
          {"@type": "Person", "name": "Example Designer", "jobTitle": "Interior Designer",
           "sameAs": "https://instagram.com/example_designer/"}
        </script>
        """
        with patch.object(collector, "robots", return_value=(Mock(**{"crawl_delay.return_value": None, "request_rate.return_value": None}), [])):
            with patch.object(collector, "fetch", return_value=html):
                record = collector.verify({"source_url": "https://studio.example/"},
                                          discover_profile=True, overture_person=True)
        self.assertEqual(record["instagram_url"], "https://www.instagram.com/example_designer/")

    def test_resume_uses_saved_page_and_advances_after_commit(self):
        state = Mock()
        state.entries = {}
        state.put.side_effect = state.entries.__setitem__
        rows = [["001", ["https://studio.example/a"]], ["002", ["https://studio.example/b"]]]
        accept = Mock(return_value=True)
        verify = Mock(return_value={})
        report = {"source_errors": Counter()}
        commit = Mock()
        with patch("overture_source.fetch_page", return_value=rows) as fetch:
            collect({}, state, {"studio.example"}, verify, accept, report,
                    keep_going=lambda: accept.call_count < 1, commit=commit)
            collect({}, state, {"studio.example"}, verify, accept, report,
                    keep_going=lambda: True, commit=commit)
        fetch.assert_called_once_with(RELEASE, 0, "")
        self.assertEqual(verify.call_args.args[0]["source_url"], "https://studio.example/b")
        self.assertEqual(commit.call_count, 2)

    def test_discovery_persists_leads_before_cursor_and_skips_known_ids(self):
        state = Mock(write=True)
        cursor = f"overture-discovery-v1:{RELEASE}"
        persisted = {}
        state.entries = {}
        state.put.side_effect = state.entries.__setitem__
        snapshots = []
        state.flush.side_effect = lambda: snapshots.append(dict(state.entries))
        rows = [
            [f"{i:03}", "Studio", [], ["https://www.instagram.com/example/", "javascript:alert(1)"]]
            for i in range(PAGE_SIZE)
        ]
        verify = Mock()
        accept = Mock()
        report = {}
        with patch("overture_source.fetch_page", side_effect=[rows, [rows[0]]]) as fetch:
            collect({}, state, set(), verify, accept, report, keep_going=lambda: True, commit=Mock())
            self.assertEqual(report["overture"]["new_candidates"], PAGE_SIZE)
            persisted.update(snapshots[-1])
            state.entries = persisted
            collect({}, state, set(), verify, accept, report, keep_going=lambda: True, commit=Mock())
        self.assertNotIn(cursor, snapshots[0])
        self.assertEqual(snapshots[1][cursor], [0, rows[-1][0]])
        fetch.assert_called_with(RELEASE, 0, rows[-1][0], discovery=True)
        self.assertEqual(report["overture"]["new_candidates"], 0)
        self.assertEqual(report["overture"]["existing_candidates"], 1)
        self.assertEqual(report["overture"]["candidates_total"], PAGE_SIZE)
        lead = state.entries[CANDIDATE_PREFIX + "000"]
        self.assertEqual(lead["socials"], ["https://www.instagram.com/example/"])
        self.assertEqual(lead["verification_status"], "pending")
        verify.assert_not_called()
        accept.assert_not_called()


if __name__ == "__main__":
    unittest.main()
