"""Spend at most one free Tavily credit and save the detailed results privately."""
from collections import Counter
import http.client
import json
import os
import urllib.error

from checkpoint import Checkpoint
from collector import SourceError
from instagram_agent import HOURLY_LIMIT, run
from sheets import SheetsError


def audit(environ):
    state_id = environ.get("INSTAGRAM_STATE_SPREADSHEET_ID", "")
    target_id = environ.get("SPREADSHEET_ID", "")
    run_id = environ["GITHUB_RUN_ID"]
    if not state_id or state_id == target_id or not run_id.isascii() or not run_id.isdecimal():
        raise SheetsError("invalid_tavily_audit_destination_or_run_id")
    state = Checkpoint(state_id, environ.get("SHEETS_ACCESS_TOKEN", ""), write=True)
    key = "tavily-audit-v1:" + run_id
    if key in state.entries:
        raise SheetsError("tavily_audit_already_saved")

    # Do not pass reviewed feeds, other discovery sources, or the evidence cache.
    config = {name: environ[name] for name in (
        "SPREADSHEET_ID", "SHEETS_ACCESS_TOKEN", "INSTAGRAM_HEADERS",
        "OTHER_INSTAGRAM_HEADER", "TAVILY_API_KEY", "INSTAGRAM_ALLOWED_HOSTS",
    ) if name in environ}
    config.update(INSTAGRAM_ENABLE_OVERTURE="false", INSTAGRAM_ENABLE_TAVILY="true")
    report = {"source_errors": Counter(), "identity_checks": Counter(),
              "verified": 0, "inserted": 0, "duplicate": 0, "invalid": 0}
    rows = []
    run(config, False, report, HOURLY_LIMIT, tavily_audit=rows)
    metrics = report.get("tavily", {})
    statuses = metrics.get("result_statuses", [])
    for index, status in enumerate(statuses):
        if status.startswith("queued_"):
            statuses[index] = "not_processed_budget" if report["source_budget_exhausted"] else "not_processed_limit"
    for row, status in zip(rows, statuses, strict=True):
        row["outcome"] = status
    if rows:
        # A separate cell per result keeps each stored value well below Sheets' cell limit.
        for row in rows:
            state.put(f"{key}:result:{row['rank']:02d}", row)
    summary = {
        "results": len(rows), "statuses": dict(Counter(statuses)),
        "reported_credits": metrics.get("reported_credits", 0), "verified": report["verified"],
    }
    if "error" in metrics or not metrics.get("completed"):
        summary["error"] = metrics.get("error") or "tavily_audit_search_not_run"
    state.put(key, summary)
    state.flush()
    return summary


def main():
    try:
        summary = audit(os.environ)
    except (SheetsError, SourceError) as error:
        summary = {"error": str(error)}
    except urllib.error.HTTPError as error:
        summary = {"error": f"sheets_http_{error.code}"}
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
        summary = {"error": "tavily_audit_failed"}
    print(json.dumps(summary, sort_keys=True))
    return int("error" in summary)


if __name__ == "__main__":
    raise SystemExit(main())
