"""Run a bounded read-only Tavily search and compare leads with Google Sheets."""
import json
import os
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from collector import SourceError, opener
from main import normalize_profile
from sheets import DEFAULT_HEADERS, DEFAULT_OTHER_INSTAGRAM_HEADER, Sheets, SheetsError

CITIES = (
    "Москва", "Санкт-Петербург", "Екатеринбург", "Казань", "Новосибирск",
    "Краснодар", "Ростов-на-Дону", "Самара", "Нижний Новгород", "Владивосток",
)
MAX_CREDITS = len(CITIES)


def request(token, endpoint, payload=None):
    req = urllib.request.Request(
        "https://api.tavily.com/" + endpoint,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    try:
        with opener.open(req, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise SourceError(f"tavily_{endpoint}_http_{error.code}") from error
    except (OSError, ValueError):
        raise SourceError(f"tavily_{endpoint}_failed") from None


def require_free_quota(data):
    account = data["account"]
    if (str(account["current_plan"]).casefold() not in {"researcher", "free"}
            or account["plan_limit"] != 1000
            or account["paygo_usage"] != 0
            or account.get("paygo_limit") not in {None, 0}):
        raise SourceError("tavily_free_plan_unconfirmed")
    remaining = account["plan_limit"] - account["plan_usage"]
    key = data.get("key", {})
    if key.get("limit") is not None:
        remaining = min(remaining, key["limit"] - key["usage"])
    if remaining < MAX_CREDITS:
        raise SourceError("tavily_insufficient_free_credits")


def profile_result(result):
    url = result.get("url")
    profile = normalize_profile(url)
    if not profile:
        return None
    handle = urlsplit(profile).path.strip("/")
    title = str(result.get("title", ""))
    match = re.match(r"^\s*([А-ЯЁа-яё -]{3,70})\s*\(@" + re.escape(handle) + r"\)", title, re.I)
    name = match[1].strip() if match and len(match[1].split()) >= 2 else ""
    return {"instagram_url": profile, "name": name}


def compare(candidates, identities, target_profiles, report):
    report["unique_profiles"] = len(candidates)
    report["with_name_from_title"] = sum(bool(record["name"]) for record in candidates.values())
    report["duplicates_target_instagram"] = 0
    report["duplicates_other_only_instagram"] = 0
    report["duplicates_name"] = 0
    report["unmatched_leads"] = 0
    for profile, record in candidates.items():
        match = identities.match(record)
        if profile in target_profiles:
            report["duplicates_target_instagram"] += 1
        elif match == "duplicate_instagram":
            report["duplicates_other_only_instagram"] += 1
        elif match == "duplicate_name":
            report["duplicates_name"] += 1
        else:
            report["unmatched_leads"] += 1


def pilot(environ, report):
    sheets = Sheets(
        environ.get("SPREADSHEET_ID", ""),
        environ.get("SHEETS_ACCESS_TOKEN", ""),
        json.loads(environ["INSTAGRAM_HEADERS"]) if environ.get("INSTAGRAM_HEADERS") else DEFAULT_HEADERS,
        environ.get("OTHER_INSTAGRAM_HEADER") or DEFAULT_OTHER_INSTAGRAM_HEADER,
    )
    target_profiles, identities = sheets.snapshot()
    report["checked_both_tabs"] = True
    candidates = discover(environ, report)
    compare(candidates, identities, target_profiles, report)


def discover(environ, report):
    token = environ.get("TAVILY_API_KEY")
    if not token:
        raise SourceError("missing_tavily_secret")
    require_free_quota(request(token, "usage"))
    report["free_plan_verified"] = True
    candidates = {}
    for city in CITIES:
        report["attempted"] += 1
        try:
            result = request(token, "search", {
                "query": f"дизайнер интерьера {city} Россия портфолио Instagram",
                "include_domains": ["instagram.com"],
                "search_depth": "basic", "auto_parameters": False, "max_results": 10,
                "include_answer": False, "include_raw_content": False, "include_usage": True,
            })
        except SourceError as error:
            report["error"] = str(error)
            break
        report["completed"] += 1
        credits = result.get("usage", {}).get("credits")
        if type(credits) is int:
            report["reported_credits"] += credits
            report["usage_responses"] += 1
        rows = result["results"]
        report["results"] += len(rows)
        for row in rows:
            record = profile_result(row)
            if record:
                profile = record["instagram_url"]
                if profile not in candidates or record["name"]:
                    candidates[profile] = record
    return candidates


def main():
    report = {
        "attempted": 0, "completed": 0, "reported_credits": 0, "usage_responses": 0,
        "results": 0, "inserted": 0, "verified_profiles": 0, "checked_both_tabs": False,
    }
    try:
        pilot(os.environ, report)
    except (SheetsError, SourceError) as error:
        report["error"] = str(error)
    except urllib.error.HTTPError as error:
        report["error"] = f"sheets_http_{error.code}"
    except (OSError, KeyError, TypeError, ValueError):
        report["error"] = "invalid_configuration_or_response"
    print(json.dumps(report, sort_keys=True))
    return int("error" in report)


if __name__ == "__main__":
    raise SystemExit(main())
