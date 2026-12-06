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
        if options.get("overture_person"):
            legacy = self.state.entries.get(key, {}) if self.state else {}
            # Only old attribution failures need the new ownership rules.
            # Keep completed records and unrelated exclusions in the existing cache.
            if not legacy or legacy.get("error") == "person_not_confirmed" or (
                legacy.get("error") == "instagram_link_missing_or_ambiguous"
                and legacy.get("has_profile_links")
            ):
                key = "evidence-v3:" + digest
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
