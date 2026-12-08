"""Private, append-only checkpoints in a separate Google spreadsheet."""
import hashlib
import json
from urllib.parse import quote

from collector import SourceError
from sheets import DEFAULT_HEADERS, Sheets, SheetsError, tab_range

TAB = "Collector state"


class Checkpoint:
    def __init__(self, sheet_id, token, *, write):
        self.sheet = Sheets(sheet_id, token, DEFAULT_HEADERS, "Instagram")
        self.write = write
        self.entries = {}
        self.dirty = {}
        for row in self.sheet.values(TAB, "A:B"):
            if len(row) != 2 or not isinstance(row[0], str):
                raise SheetsError("invalid_checkpoint")
            self.entries[row[0]] = json.loads(row[1])

    def put(self, key, value):
        self.entries[key] = value
        self.dirty[key] = value
        if len(self.dirty) >= 10:
            self.flush()

    def put_many(self, entries):
        self.entries.update(entries)
        self.dirty.update(entries)
        self.flush()

    def flush(self):
        if not self.write or not self.dirty:
            return
        path = "/values/" + quote(tab_range(TAB, "A:B"), safe="") + ":append"
        result = self.sheet.request(
            path, {"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            {"values": [[key, json.dumps(value, ensure_ascii=False)] for key, value in self.dirty.items()]},
        )
        if result.get("updates", {}).get("updatedRows") != len(self.dirty):
            raise SheetsError("unconfirmed_checkpoint_write")
        self.dirty.clear()

class CollectionVolume:
    """Count only scheduled batches whose writes were verified by readback."""

    PREFIX = "verified-scheduled-write-v1:"
    WINDOW = 24 * 60 * 60

    def __init__(self, state, run_id):
        self.state = state
        self.run_id = run_id
        self.batch = 0

    def record(self, count, now):
        self.batch += 1
        self.state.put(f"{self.PREFIX}{self.run_id}:{self.batch}", [now, count])
        self.state.flush()

    def last_hour(self, now):
        return self._count_since(now, 3600)

    def last_day(self, now):
        return self._count_since(now, self.WINDOW)

    def _count_since(self, now, seconds):
        total = 0
        for key, value in self.state.entries.items():
            if key.startswith(self.PREFIX):
                timestamp, count = value
                if now - seconds < timestamp <= now:
                    total += count
        return total


class CollectionContinuity:
    """Track complete working cycles separately from candidate and dry runs."""

    KEY = "collector-continuity-v1"

    def __init__(self, state, run_id, scheduled, now, hourly_target):
        self.state = state
        self.run_id = run_id
        self.scheduled = scheduled
        self.hourly_target = hourly_target
        self.hour = now // 3600
        self.previous = state.entries.get(self.KEY, {})
        same_run = self.previous.get("run_id") == run_id
        self.empty_before = self.previous.get("empty_before" if same_run else "empty_streak", 0)

    def scheduled_count(self):
        if self.previous.get("scheduled_hour") == self.hour:
            return self.previous.get("scheduled_confirmed", 0)
        return 0

    def already_completed(self):
        return self.scheduled and self.scheduled_count() >= self.hourly_target

    def finish(self, confirmed, diagnostics):
        empty_streak = self.empty_before + 1 if confirmed == 0 else 0
        self.state.put(self.KEY, {
            "run_id": self.run_id, "empty_before": self.empty_before, "empty_streak": empty_streak,
            "scheduled_hour": self.hour if self.scheduled else self.previous.get("scheduled_hour"),
            "scheduled_confirmed": (self.scheduled_count() + confirmed if self.scheduled
                                    else self.previous.get("scheduled_confirmed", 0)),
            "confirmed": confirmed, "diagnostics": diagnostics,
        })
        self.state.flush()
        return empty_streak


class EvidenceCache:
    """Reuse exact decisions within a run and, with a checkpoint, across runs."""

    def __init__(self, state=None, *, queue_review=False):
        self.state = state
        self.local = {}
        self.queue_review = queue_review
        self.metrics = dict.fromkeys(("memory_hits", "checkpoint_hits", "checks", "review_queued"), 0)

    def verify(self, collector, candidate, **options):
        evidence = json.dumps([candidate, options], sort_keys=True).encode()
        digest = hashlib.sha256(evidence).hexdigest()
        key = "evidence-v2:" + digest
        if key in self.local:
            self.metrics["memory_hits"] += 1
            cached = self.local[key]
        elif self.state and key in self.state.entries:
            self.metrics["checkpoint_hits"] += 1
            cached = self.state.entries[key]
        else:
            self.metrics["checks"] += 1
            try:
                cached = {"record": collector.verify(candidate, **options)}
            except SourceError as error:
                reason = str(error)
                cached = {"error": reason}
                if hasattr(error, "has_profile_links"):
                    cached["has_profile_links"] = error.has_profile_links
            if self.state and (
                "record" in cached or cached["error"] in {
                    "robots_denied", "name_not_confirmed", "profession_not_confirmed",
                    "instagram_link_missing_or_ambiguous", "person_not_confirmed",
                }
            ):
                self.state.put(key, cached)
        self.local[key] = cached
        if "error" in cached:
            reason = cached["error"]
            needs_review = cached.get("has_profile_links") or reason in {
                "person_not_confirmed", "profession_not_confirmed",
            }
            if self.queue_review and self.state and needs_review:
                review_key = "semantic-review-v1:" + digest
                if review_key not in self.state.entries:
                    self.state.put(review_key, {"candidate": candidate, "reason": reason, "status": "pending"})
                    self.metrics["review_queued"] += 1
            raise SourceError(reason)
        return cached["record"]
