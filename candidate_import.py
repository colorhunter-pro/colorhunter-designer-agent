"""Decode private, prepared candidate batches without logging their contents."""
import csv
import io
import json
from pathlib import Path

from collector import SourceError

MAX_BYTES = 512_000
MEDIA_TYPES = {"application/json": "json", "text/csv": "csv"}


def parse_candidates(text, format):
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise SourceError("candidate_batch_too_large")
    text = text.removeprefix("\ufeff")
    try:
        if format == "json":
            rows = json.loads(text)
        elif format == "csv":
            reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
            fields = reader.fieldnames or []
            if len(fields) != len(set(fields)) or not {"reviewed", "source_url"} <= set(fields):
                raise ValueError
            rows = list(reader)
            for row in rows:
                if None in row or None in row.values():
                    raise ValueError
                row["reviewed"] = row["reviewed"].strip().casefold() == "true"
                if row.get("followers", "").isdecimal():
                    row["followers"] = int(row["followers"])
        else:
            raise ValueError
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError
        return rows
    except (ValueError, csv.Error, RecursionError):
        raise SourceError("invalid_candidate_batch") from None


def load_candidate_file(path):
    try:
        with Path(path).open("rb") as source:
            body = source.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise SourceError("candidate_batch_too_large")
        return parse_candidates(body.decode("utf-8-sig"), Path(path).suffix.lower().removeprefix("."))
    except (OSError, UnicodeError):
        raise SourceError("candidate_file_unreadable") from None
