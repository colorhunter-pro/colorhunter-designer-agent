import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from checkpoint import EvidenceCache
from collector import SourceError


def checkpoint():
    entries = {}
    return SimpleNamespace(entries=entries, put=entries.__setitem__)


class EvidenceCacheTests(unittest.TestCase):
    def test_reuses_success_within_and_across_runs(self):
        state = checkpoint()
        candidate = {"source_url": "https://studio.example/person"}
        collector = Mock()
        collector.verify.return_value = {"name": "Example Designer"}
        first = EvidenceCache(state)
        second = EvidenceCache(state)
        for cache in (first, first, second):
            self.assertEqual(cache.verify(collector, candidate), {"name": "Example Designer"})
        collector.verify.assert_called_once_with(candidate)
        self.assertEqual(first.metrics["memory_hits"], 1)
        self.assertEqual(second.metrics["checkpoint_hits"], 1)

    def test_ownership_change_rechecks_only_legacy_attribution_failure(self):
        candidate = {"source_url": "https://studio.example/person"}
        options = {"discover_profile": True, "overture_person": True}
        digest = hashlib.sha256(json.dumps([candidate, options], sort_keys=True).encode()).hexdigest()
        legacy_key = "evidence-v2:" + digest
        collector = Mock()
        record = {"name": "Example Designer"}
        collector.verify.return_value = record
        state = checkpoint()
        state.put(legacy_key, {"record": record})
        self.assertEqual(EvidenceCache(state).verify(collector, candidate, **options), record)
        collector.verify.assert_not_called()
        state.put(legacy_key, {"error": "person_not_confirmed"})
        for _ in range(2):
            self.assertEqual(EvidenceCache(state).verify(collector, candidate, **options), record)
        collector.verify.assert_called_once_with(candidate, **options)
        self.assertIn("evidence-v3:" + digest, state.entries)

    def test_only_ambiguous_evidence_is_queued_once_and_only_in_write_mode(self):
        state = checkpoint()
        candidate = {"source_url": "https://studio.example/person"}
        ambiguous = SourceError("instagram_link_missing_or_ambiguous")
        ambiguous.has_profile_links = True
        collector = Mock()
        collector.verify.side_effect = ambiguous
        for write in (False, True, True):
            with self.assertRaisesRegex(SourceError, "instagram_link_missing_or_ambiguous"):
                EvidenceCache(state, queue_review=write).verify(collector, candidate)
            keys = [key for key in state.entries if key.startswith("semantic-review-v1:")]
            self.assertEqual(len(keys), int(write))
        collector.verify.assert_called_once()

    def test_missing_links_and_transient_errors_are_not_queued(self):
        state = checkpoint()
        collector = Mock()
        missing = SourceError("instagram_link_missing_or_ambiguous")
        missing.has_profile_links = False
        for reason in (missing, SourceError("source_http_429")):
            collector.verify.side_effect = reason
            with self.assertRaises(SourceError):
                EvidenceCache(state, queue_review=True).verify(
                    collector, {"source_url": "https://studio.example/"}, discover_profile=reason is missing
                )
        self.assertEqual(len(state.entries), 1)
        self.assertTrue(next(iter(state.entries)).startswith("evidence-v2:"))
