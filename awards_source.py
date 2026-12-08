"""Read the public ADD AWARDS professional lists and retain profile leads."""
from collections import Counter
from hashlib import sha256
import re
import time
from urllib.parse import urljoin
from urllib.request import Request

from collector import AGENT, Collector, SourceError, opener
from geography import PROFESSION
from identity import key
from official_sites import REFERRAL_PREFIX, domain
from regional_collection import drain
from site_policy import CHALLENGE

HOST = "addawards.ru"
ROOT = f"https://{HOST}/"
TERMS = "agreement.pdf"
# Reviewed agreement, in particular §§7.2 and 12.5. Recheck changes before using it.
TERMS_SHA256 = "0e1b8fa709702e4fc20fc75f2a660a2b42ca614d6a76ecea5b9ba4e2808f3c62"
LISTS = ("ambassadors/", "jury/", "experts/")
PROFILE = re.compile(r"/(?:ambassadors|jury|experts)/[0-9]+/")
PREFIX = "add-awards-profile-v1:"
RECORD = "add-awards-record-v1:"
REGIONS = {
    "Москвы": ("Москва", "Москва"), "Петербурга": ("Санкт-Петербург", "Санкт-Петербург"),
    "Санкт-Петербурга": ("Санкт-Петербург", "Санкт-Петербург"),
    "Калининграда": ("Калининград", "Калининградская область"),
    "Новосибирска": ("Новосибирск", "Новосибирская область"),
    "Пензы": ("Пенза", "Пензенская область"), "Саратова": ("Саратов", "Саратовская область"),
    "Оренбурга": ("Оренбург", "Оренбургская область"), "Уфы": ("Уфа", "Республика Башкортостан"),
    "Казани": ("Казань", "Республика Татарстан"),
}
PLACE = re.compile(r"(?:^|[.!?] )Команда из (" + "|".join(REGIONS) + r"), (?:проектирующ|работающ)")


def verify_terms(client):
    url = ROOT + TERMS
    rules, denials = client.robots(ROOT.rstrip("/"))
    if not rules.can_fetch(AGENT, url) or any(pattern.match("/" + TERMS) for pattern in denials):
        raise SourceError("awards_terms_robots_denied")
    rate = rules.request_rate(AGENT)
    delay = max(2, rules.crawl_delay(AGENT) or 0, rate.seconds / rate.requests if rate and rate.requests else 0)
    if delay > 60:
        raise SourceError("awards_terms_rate_exceeds_budget")
    origin = ROOT.rstrip("/")
    last = client.last_request.get(origin)
    if last is not None:
        time.sleep(max(0, last + delay - time.monotonic()))
    client.last_request[origin] = time.monotonic()
    try:
        with opener.open(Request(url, headers={"User-Agent": AGENT}), timeout=15) as response:
            digest = sha256(response.read(2_000_001)).hexdigest()
    except OSError:
        raise SourceError("awards_terms_unavailable") from None
    if digest != TERMS_SHA256:
        raise SourceError("awards_terms_changed")


def visible(page):
    body = " ".join(" ".join(page.words).split())
    if CHALLENGE.search(body[:2500]):
        raise SourceError("awards_access_challenge")
    return body


def profile_evidence(page, url):
    body = visible(page)
    head, sep, biography = body.partition(" Должность: ")
    biography = biography.partition(" Онлайн-платформа")[0]
    if not sep or " Страна: Россия " not in biography:
        return None, set()
    name = next((part.strip() for part in page.words if part.strip() and
                 head.endswith(part.strip() + " " + part.strip())), None)
    if not key(name) or not 4 <= len(name) <= 120:
        return None, set()
    role, _, company = biography.split(" Страна:", 1)[0].partition(" Компания: ")
    linked = {host for href, label in page.anchors if (host := domain(href)) and
              label.strip().lower().removeprefix("www.").rstrip("/") == host.removeprefix("www.") and
              host not in {HOST, "addapro.ru"}}
    # A project location, an exhibition venue or an unverified referral cannot
    # establish the professional's current base.
    places = set(PLACE.findall(biography))
    if len(places) != 1 or not PROFESSION.search(role):
        return None, linked
    city, region = REGIONS[places.pop()]
    return {
        "name": name, "company": company.strip(), "city": city, "_geography": "RU",
        "specialization": "Дизайн интерьеров", "source_url": url,
        "source_note": f"{url} | Регион: {region}", "_channel": "add_awards",
    }, linked


def collect_awards(state, report, *, keep_going, accept, commit):
    metrics = report["add_awards"] = Counter(qualified=0, verified=0, queued=0)
    client = Collector({HOST})
    verify_terms(client)
    drain(state, "add_awards", RECORD, dict, accept, commit, keep_going, metrics)
    week = int(time.time()) // (7 * 86400)
    for section in LISTS:
        if not keep_going():
            break
        marker = "add-awards-list-v1:" + section
        if state.entries.get(marker) == week:
            continue
        page = client.page(ROOT + section)
        visible(page)
        paths = {href for href in page.links if PROFILE.fullmatch(href)}
        if not paths:
            raise SourceError("awards_profile_links_missing")
        new = {PREFIX + path: -1 for path in sorted(paths) if PREFIX + path not in state.entries}
        state.put_many({**new, marker: week})
        metrics["new_profile_links"] += len(new)
    due = [item for item, last in state.entries.items() if item.startswith(PREFIX) and last < week]
    for item in due[:16]:
        if not keep_going():
            break
        path = item.removeprefix(PREFIX)
        if not PROFILE.fullmatch(path):
            raise SourceError("invalid_awards_profile_path")
        url = urljoin(ROOT, path)
        try:
            record, hosts = profile_evidence(client.page(url), url)
        except SourceError as error:
            if str(error) not in {"robots_denied", "source_http_404", "source_http_410"}:
                raise
            record, hosts = None, set()
        metrics["profiles_read"] += 1
        additions = {REFERRAL_PREFIX + host: {"website": f"https://{host}/", "referrer": url}
                     for host in sorted(hosts) if REFERRAL_PREFIX + host not in state.entries}
        if record:
            additions[RECORD + path] = record
        state.put_many({**additions, item: week})
    metrics["pending_profiles"] = sum(state.entries[item] < week for item in due)
    drain(state, "add_awards", RECORD, dict, accept, commit, keep_going, metrics)
