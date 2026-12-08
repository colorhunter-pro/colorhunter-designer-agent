from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from checkpoint import CollectionContinuity, CollectionVolume, EvidenceCache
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


class CollectionVolumeTests(unittest.TestCase):
    def test_counts_only_confirmed_batches_in_rolling_window(self):
        state = checkpoint()
        state.flush = Mock()
        now = 100_000
        earlier = CollectionVolume(state, "11")
        earlier.record(50, now - CollectionVolume.WINDOW)
        earlier.record(49, now - CollectionVolume.WINDOW + 1)
        recent = CollectionVolume(state, "12")
        recent.record(50, now - 60)
        recent.record(30, now)
        state.entries["other"] = [now, 1000]
        self.assertEqual(recent.last_day(now), 129)
        self.assertEqual(state.flush.call_count, 4)

class CollectionContinuityTests(unittest.TestCase):
    def test_hourly_fallback_and_streak_use_confirmed_working_cycles(self):
        state = checkpoint()
        state.flush = Mock()
        first = CollectionContinuity(state, "1", True, 100_000, 50)
        self.assertFalse(first.already_completed())
        self.assertEqual(first.finish(0, None), 1)
        backup = CollectionContinuity(state, "2", True, 100_010, 50)
        self.assertFalse(backup.already_completed())
        second = CollectionContinuity(state, "3", True, 104_000, 50)
        self.assertEqual(second.empty_before, 1)
        self.assertEqual(second.finish(0, {"expansion": "run"}), 2)
        replay = CollectionContinuity(state, "3", False, 104_001, 50)
        self.assertEqual(replay.empty_before, 1)
        recovered = CollectionContinuity(state, "4", False, 104_010, 50)
        self.assertEqual(recovered.finish(1, None), 0)
        self.assertFalse(CollectionContinuity(state, "5", True, 104_020, 50).already_completed())
        CollectionContinuity(state, "5", True, 104_020, 50).finish(30, None)
        fallback = CollectionContinuity(state, "6", True, 104_021, 50)
        self.assertFalse(fallback.already_completed())
        fallback.finish(21, None)
        self.assertTrue(CollectionContinuity(state, "7", True, 104_022, 50).already_completed())
