import unittest
from unittest.mock import patch

from sheets import SheetsError
from tavily_audit import audit


class TavilyAuditTests(unittest.TestCase):
    def test_saves_details_only_to_separate_checkpoint(self):
        environment = {
            "INSTAGRAM_STATE_SPREADSHEET_ID": "private",
            "SPREADSHEET_ID": "production",
            "GITHUB_RUN_ID": "42",
            "SHEETS_ACCESS_TOKEN": "test-token",
            "INSTAGRAM_REVIEWED_BATCH": "not used",
        }

        def fake_run(config, write, report, row_limit, *, tavily_audit):
            self.assertFalse(write)
            self.assertNotIn("INSTAGRAM_REVIEWED_BATCH", config)
            self.assertNotIn("INSTAGRAM_STATE_SPREADSHEET_ID", config)
            tavily_audit.append({"rank": 1, "source": "https://studio.example/about",
                                 "preselection": "unapproved_domain"})
            report["tavily"] = {"result_statuses": ["unapproved_domain"], "reported_credits": 1, "completed": 1}

        with patch("tavily_audit.Checkpoint") as checkpoint, patch("tavily_audit.run", side_effect=fake_run):
            checkpoint.return_value.entries = {}
            summary = audit(environment)
        checkpoint.assert_called_once_with("private", "test-token", write=True)
        checkpoint.return_value.put.assert_any_call("tavily-audit-v1:42:result:01", {
            "rank": 1, "source": "https://studio.example/about",
            "preselection": "unapproved_domain", "outcome": "unapproved_domain",
        })
        self.assertEqual(summary, {"results": 1, "statuses": {"unapproved_domain": 1},
                                   "reported_credits": 1, "verified": 0})

    def test_rejects_production_checkpoint_before_search(self):
        with self.assertRaisesRegex(SheetsError, "invalid_tavily_audit_destination_or_run_id"):
            audit({"INSTAGRAM_STATE_SPREADSHEET_ID": "same", "SPREADSHEET_ID": "same", "GITHUB_RUN_ID": "42"})
