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

    def verify(self, collector, candidate, **options):
        evidence = json.dumps([candidate, options], sort_keys=True).encode()
        key = "evidence-v1:" + hashlib.sha256(evidence).hexdigest()
        cached = self.entries.get(key)
        if cached is not None:
            if "error" in cached:
                raise SourceError(cached["error"])
            return cached["record"]
        try:
            record = collector.verify(candidate, **options)
        except SourceError as error:
            reason = str(error)
            if reason in {
                "robots_denied", "name_not_confirmed", "profession_not_confirmed",
                "instagram_link_missing_or_ambiguous", "person_not_confirmed",
            }:
                self.put(key, {"error": reason})
            raise
        self.put(key, {"record": record})
        return record
