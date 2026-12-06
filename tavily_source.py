"""Find external evidence pages with one free Tavily search."""
from datetime import datetime, timezone
import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from collector import SourceError, opener

CITIES = (
    "Москва", "Санкт-Петербург", "Екатеринбург", "Казань", "Новосибирск",
    "Краснодар", "Ростов-на-Дону", "Самара", "Нижний Новгород", "Владивосток",
)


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
    if remaining < 1:
        raise SourceError("tavily_insufficient_free_credits")


# One basic search per scheduled run is at most 744 credits in a 31-day
# month. Account and key quotas are checked even when other clients use them.
EVIDENCE_QUERIES = (
    "дизайнер интерьера {city} официальный сайт дизайнера портфолио и ссылка на Instagram",
    "дизайн интерьера {city} официальный сайт студии команда дизайнеров и ссылка на Instagram",
    "дизайнер интерьера {city} профессиональный каталог персональная анкета со ссылкой на Instagram",
)
INSTAGRAM_DOMAINS = ("instagram.com", "www.instagram.com")
PORTFOLIO_TITLE = re.compile(
    r"^\s*([А-ЯЁ][а-яё-]+ [А-ЯЁ][а-яё-]+)"
    r"\s*[|—–:,-].*?(?i:дизайнер интерьер|дизайн интерьер)",
)


def search_payload(query, domains, max_results):
    payload = {
        "query": query,
        "search_depth": "basic", "auto_parameters": False, "max_results": max_results,
        "include_answer": False, "include_raw_content": False, "include_usage": True,
        "exclude_domains": list(INSTAGRAM_DOMAINS),
    }
    if domains:
        payload["include_domains"] = domains
    return payload


def check_scheduled_quota(environ, report):
    token = environ.get("TAVILY_API_KEY")
    if not token:
        raise SourceError("missing_tavily_secret")
    require_free_quota(request(token, "usage"))
    report["free_plan_verified"] = True
    return token


def is_instagram_host(host):
    return host == "instagram.com" or host.endswith(".instagram.com")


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
    if is_instagram_host(parts.hostname.lower()):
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
    query = EVIDENCE_QUERIES[(hour // len(CITIES)) % len(EVIDENCE_QUERIES)].format(city=city)
    hosts = sorted(host for host in allowed_hosts if not is_instagram_host(host))
    offset = (hour // len(CITIES) // len(EVIDENCE_QUERIES)) % max(1, len(hosts))
    domains = (hosts[offset:] + hosts[:offset])[:20]
    report["attempted"] = 1
    result = request(token, "search", search_payload(query, domains, 20))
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
