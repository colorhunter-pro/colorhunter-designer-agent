"""Run a bounded read-only Tavily search and compare leads with Google Sheets."""
from datetime import datetime, timezone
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


def require_free_quota(data, credits=MAX_CREDITS):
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
    if remaining < credits:
        raise SourceError("tavily_insufficient_free_credits")


# One basic search per scheduled run is at most 744 credits in a 31-day
# month. Account and key quotas are checked even when other clients use them.
PORTFOLIO_TERMS = ('"портфолио"', '"дизайн студия"', '"обо мне"')
PORTFOLIO_TITLE = re.compile(
    r"^\s*([А-ЯЁ][а-яё-]+ [А-ЯЁ][а-яё-]+)"
    r"\s*[|—–:,-].*?(?i:дизайнер интерьер|дизайн интерьер)",
)


def search_payload(query, domains, max_results):
    payload = {
        "query": query,
        "search_depth": "basic", "auto_parameters": False, "max_results": max_results,
        "include_answer": False, "include_raw_content": False, "include_usage": True,
    }
    if domains:
        payload["include_domains"] = domains
    return payload


def check_scheduled_quota(environ, report):
    token = environ.get("TAVILY_API_KEY")
    if not token:
        raise SourceError("missing_tavily_secret")
    require_free_quota(request(token, "usage"), 1)
    report["free_plan_verified"] = True
    return token


def portfolio_candidate(row, allowed_hosts, seen):
    url = row.get("url") if isinstance(row, dict) else None
    if not isinstance(url, str) or any(char.isspace() or ord(char) < 32 for char in url):
        return "invalid_url", None
    try:
        parts = urlsplit(url)
    except ValueError:
        return "invalid_url", None
    if (parts.scheme != "https" or not parts.hostname or parts.netloc.lower() != parts.hostname.lower()):
        return "invalid_url", None
    if parts.hostname.lower() in {"instagram.com", "www.instagram.com"}:
        return "instagram_is_not_evidence", None
    if parts.query or parts.fragment:
        return "noncanonical_url", None
    if parts.hostname.lower() not in allowed_hosts:
        return "unapproved_domain", None
    if url in seen:
        return "duplicate_url", None
    seen.add(url)
    title = row.get("title")
    match = PORTFOLIO_TITLE.match(title) if isinstance(title, str) else None
    candidate = {"source_url": url}
    if match:
        candidate["name"] = match[1]
    return "queued_named" if match else "queued_structured_person", candidate


def discover_portfolios(environ, allowed_hosts, report, *, now=None, audit_rows=None):
    """Find evidence pages; the collector establishes identity using their HTML."""
    token = check_scheduled_quota(environ, report)
    hour = int((now or datetime.now(timezone.utc)).timestamp()) // 3600
    city = CITIES[hour % len(CITIES)]
    term = PORTFOLIO_TERMS[(hour // len(CITIES)) % len(PORTFOLIO_TERMS)]
    hosts = sorted(allowed_hosts)
    offset = (hour // len(CITIES) // len(PORTFOLIO_TERMS)) % max(1, len(hosts))
    domains = (hosts[offset:] + hosts[:offset])[:20]
    report["attempted"] = 1
    result = request(token, "search", search_payload(
        f'"дизайнер интерьера" {city} {term} Instagram', domains, 20,
    ))
    report["completed"] = 1
    credits = result.get("usage", {}).get("credits")
    if type(credits) is int:
        report["reported_credits"] = credits
    if type(credits) is not int or credits != 1:
        raise SourceError("tavily_credit_usage_unconfirmed")

    candidates = []
    seen = set()
    report["results"] = len(result["results"])
    statuses = report["result_statuses"] = []
    for row in result["results"]:
        status, candidate = portfolio_candidate(row, allowed_hosts, seen)
        statuses.append(status)
        if audit_rows is not None:
            row = row if isinstance(row, dict) else {}
            title, url = row.get("title"), row.get("url")
            source = ""
            if isinstance(url, str):
                try:
                    parts = urlsplit(url)
                    if parts.hostname and parts.scheme in {"http", "https"}:
                        source = f"{parts.scheme}://{parts.hostname}{parts.path}"[:2000]
                except ValueError:
                    pass
            audit_rows.append({
                "rank": len(statuses), "source": source,
                "title": title[:500] if isinstance(title, str) else "",
                "title_name_matched": bool(isinstance(title, str) and PORTFOLIO_TITLE.match(title)),
                "preselection": status,
            })
        if candidate is not None:
            candidates.append(candidate)
    report["unapproved_domain_skipped"] = statuses.count("unapproved_domain")
    report["evidence_candidates"] = len(candidates)
    return candidates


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
    if len(target_profiles) >= 50_000:
        report["goal_reached"] = True
        return
    candidates = discover(environ, report)
    compare(candidates, identities, target_profiles, report)


def discover(environ, report):
    token = environ.get("TAVILY_API_KEY")
    if not token:
        raise SourceError("missing_tavily_secret")
    require_free_quota(request(token, "usage"), 1)
    report["free_plan_verified"] = True
    candidates = {}
    for city in CITIES:
        report["attempted"] += 1
        try:
            if report["attempted"] > 1:
                require_free_quota(request(token, "usage"), 1)
            result = request(token, "search", search_payload(
                f"дизайнер интерьера {city} Россия портфолио Instagram", ["instagram.com"], 10,
            ))
        except SourceError as error:
            report["error"] = str(error)
            break
        report["completed"] += 1
        credits = result.get("usage", {}).get("credits")
        if type(credits) is int:
            report["reported_credits"] += credits
            report["usage_responses"] += 1
        if type(credits) is not int or credits != 1:
            report["error"] = "tavily_credit_usage_unconfirmed"
            break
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
