"""Verify minimal professional facts on approved, first-party websites."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import time
from urllib.parse import urljoin, urlsplit

from collector import Collector, SourceError, structured_nodes, words
from geography import PROFESSION, russian_address
from identity import key as identity_key
from overture_source import CANDIDATE_PREFIX

# These independent websites were found in Overture Places. Each homepage was
# checked for robots rules and applicable usage restrictions before admission.
# Selectors bind the identity to a first-party title or introduction and the
# city to an office/contact statement, rather than to a project or a client.
@dataclass(frozen=True)
class Site:
    url: str
    identity: str
    office: str
    city: str = "Москва"
    studio: bool = True
    profession: str | None = None
    office_url: str | None = None


SOURCES = (
    Site(
        "https://marionstudio.ru/",
        r"^(?P<name>[\w .®&'-]+?)\s*[—–-]\s*дизайн интерьеров",
        r"\bг\s+москва\s+ул\s+мосфильмовская\b",
    ),
    Site(
        "https://designmira.ru/",
        r"\bмы\s+(?P<name>[\w -]+?)\s*,\s*студия дизайна интерьеров",
        r"\bадрес\s+105120\s+москва\s+ул\b",
    ),
    Site(
        "https://tkachukdesign.ru/",
        r"^дизайнер интерьеров\s*[—–-]\s*(?P<name>[\w-]+ [\w-]+)",
        r"\btkachukdesign\s+ru\s+москва\b",
        studio=False,
    ),
    Site(
        "https://interno-spb.ru/",
        r"\b(?P<name>[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+)\s+дизайн\s+интерьеров\s+дизайн-студия",
        r"\bконтакты г санкт петербург ул жукова\b",
        "Санкт-Петербург",
        studio=False,
    ),
    Site(
        "https://dial-ekb.ru/",
        r"\b(?P<name>DIAL) студия архитектуры и дизайна интерьера\b",
        r"\bконтакты адрес г екатеринбург улица\b",
        "Екатеринбург",
    ),
    Site(
        "https://35studio.ru/",
        r"\bdesign interior\s+\"(?P<name>studio 35)\"",
        r"\bг новосибирск пл карла маркса\b",
        "Новосибирск",
        profession=r"\bdesign interior studio 35\b",
    ),
    Site(
        "https://prostranstvo74.ru/",
        r"\b(?P<name>пространство дизайна)\s*[-–—]\s*дизайн пространств(?:а)?\s+услуги",
        r"\bконтакты г челябинск ул кислицина\b",
        "Челябинск",
        profession=r"\bо нас студия дизайна интерьера в челябинске\b",
    ),
    Site(
        "https://galkinstudio.ru/",
        r"^(?P<name>[\w-]+) \| архитектурно-дизайнерское бюро",
        r"\bадрес г тюмень ул\b",
        "Тюмень",
        profession=r"\bсоздании частных и общественных интерьеров предоставляем полный спектр услуг\b",
    ),
    Site(
        "https://www.distver.ru/",
        r"^дизайн интерьера квартиры в твери\s*[—–-]\s*студия дизайна «(?P<name>[^»]+)»",
        r"\bроссия г тверь ул крылова\b",
        "Тверь",
    ),
    Site(
        "https://decart-ufa.ru/",
        r"\bпредставиться,\s*(?P<name>[\w-]+)\s+это школа дизайна и студия\s+дизайна интерьера",
        r"\bадрес г уфа ул коммунистическая\b",
        "Уфа",
    ),
    Site(
        "https://elit58.ru/",
        r"^(?P<name>[\w -]+?)\s*\|\s*дизайн интерьера в пензе",
        r"\bнаши контакты пенза ул калинина\b",
        "Пенза",
    ),
    Site(
        "https://daodecor.ru/",
        r"(?P<name>[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+)\s+дизайнер интерьера, хозяйка бюро",
        r"\bдоговоренности г москва саввинская набережная\b",
        studio=False,
    ),
    Site(
        "https://www.grani-s.ru/",
        r"^дизайн интерьера в сочи и москве:\s*студия\s+(?P<name>[\w-]+)\s*[—–-]",
        r"\bг сочи ул невская\b",
        "Сочи",
    ),
    Site(
        "https://khamitovfamily.ru/",
        r"^студия интерьеров (?P<name>[\w ]+)",
        r"\bсанкт петербург ул малая посадская\b",
        "Санкт-Петербург",
        profession=r"\bопыта в дизайне интерьеров\b",
    ),
    Site(
        "https://shilova.studio/",
        r"^дизайн интерьера в москве\s*[—–-]\s*студия (?P<name>[\w-]+)",
        r"\bсергиев посад пер пожарный\b",
        "Сергиев Посад",
    ),
    Site(
        "https://design43.ru/",
        r"дизайн-студия\s*«(?P<name>[^»]{2,100})»",
        r"\bадрес студии г киров ул московская\b",
        "Киров",
        profession=r"\bуслуги и цены дизайн интерьера\b",
    ),
    Site(
        "https://www.studio-may.com/",
        r"^студия дизайна интерьера в хабаровске\s*\|\s*(?P<name>[\w-]+)",
        r"\bхабаровск ул московская д 9\b",
        "Хабаровск",
    ),
    Site(
        "https://www.beformstudio.com/",
        r"(?P<name>beformstudio)\s+all rights reserved",
        r"\bсанкт петербург галерная ул\b",
        "Санкт-Петербург",
        profession=r"\bмы создаем дизайн интерьера\b",
    ),
    Site(
        "https://susekova.ru/",
        r"^(?P<name>[А-ЯЁ][а-яё-]+ [А-ЯЁ][а-яё-]+)\s*[—–-]\s*официальный сайт дизайнера интерьеров",
        r"\bнаш адрес г москва волоколамское\b",
        studio=False,
        office_url="https://susekova.ru/contacts/",
    ),
    Site(
        "https://design.spb.ru/",
        r"^дизайн интерьера под ключ спб\s*[—–-]\s*студия (?P<name>дизайн спб)",
        r"\bсанкт петербург гражданский пр\b",
        "Санкт-Петербург",
        office_url="https://design.spb.ru/kontakty/",
    ),
    Site(
        "https://komanda-r.ru/",
        r"строительное бюро\s*«(?P<name>[^»]{2,100})»",
        r"\bадрес г краснодар ул пашковская\b",
        "Краснодар",
        profession=r"\bнаши услуги\b.*\bдизайн интерьера\b",
        office_url="https://komanda-r.ru/contakts",
    ),
    Site(
        "https://designburo.sclassic.ru/",
        r"дизайн-бюро\s+(?P<name>S-Classic)\s+Авторские дизайн-проекты",
        r"\bиркутск ул октябрьской революции\b",
        "Иркутск",
        profession=r"\bавторский дизайн проектирование реализация и полная комплектация частных интерьеров\b",
    ),
    Site(
        "https://cartelledesign.com/",
        r"^главная\s*\|\s*(?P<name>Cartelle Design)",
        r"\bсанкт петербург наб обводного канала\b",
        "Санкт-Петербург",
        profession=r"\bстудия дизайна интерьера\b",
        office_url="https://cartelledesign.com/contacts",
    ),
)
TERMINAL_ERRORS = {
    "robots_denied", "invalid_robots", "source_delay_exceeds_budget",
    "source_http_301", "source_http_302", "source_http_307", "source_http_308",
    "source_http_401", "source_http_403", "source_http_404", "source_http_410", "source_http_451",
    "source_suspended", "name_or_specialization_unconfirmed", "office_unconfirmed", "invalid_official_page",
}
RETRY_AFTER = 7 * 86400


def verify_site(collector, source, page=None):
    page = page if page is not None else collector.page(source.url)
    # The first word chunks include the title. Keep separators so a name
    # selector cannot run into the navigation or a neighboring heading.
    text = " \n ".join(" ".join(part.split()) for part in page.words if part.strip())
    match = re.search(source.identity, text, re.I)
    page_words = words(text)
    if not match:
        raise SourceError("name_or_specialization_unconfirmed")
    evidence = (
        re.search(source.profession, page_words) if source.profession
        else PROFESSION.search(words(match[0]))
    )
    if not evidence:
        raise SourceError("name_or_specialization_unconfirmed")
    name = " ".join(match["name"].split())
    if not 2 <= len(name) <= 150:
        raise SourceError("name_or_specialization_unconfirmed")
    office_words = page_words
    if source.office_url:
        office_words = words(" ".join(collector.page(source.office_url).words))
    if not re.search(source.office, office_words):
        raise SourceError("office_unconfirmed")
    record = {
        "name": name, "website": source.url, "source_url": source.url,
        "city": source.city, "_geography": "RU", "specialization": "Дизайн интерьеров",
        "verified_at": datetime.now(timezone.utc).date().isoformat(),
    }
    if source.office_url:
        record["source_note"] = f"{source.url} | {source.office_url}"
    if source.studio:
        record.update(company=name, _studio=True)
    return record



SITE_PREFIX = "official-sites-v1:"
POLICY_LEGACY = "official-policy-v1:"
POLICY_QUEUES = {
    "admitted": "official-policy-admitted-v2:",
    "blocked": "official-policy-blocked-v2:",
    "manual_review": "official-policy-review-v2:",
    "deferred": "official-policy-deferred-v2:",
}


SITE_BLOCK_REASONS = {
    "robots_denied", "source_http_401", "source_http_403", "source_http_451",
    "access_challenge", "non_public_destination", "automated_collection_prohibited",
}


def blocked_policy_hosts(state):
    if state is None:
        return set()
    prefixes = (POLICY_LEGACY, POLICY_QUEUES["blocked"])
    blocked = set()
    for key, result in state.entries.items():
        if not isinstance(result, dict):
            continue
        if key.startswith(prefixes) and result.get("status") == "blocked":
            blocked.add(key.split(":", 1)[1].removeprefix("www."))
        elif key.startswith(SITE_PREFIX) and result.get("reason") in SITE_BLOCK_REASONS:
            host = domain(key[len(SITE_PREFIX):])
            if host:
                blocked.add(host.removeprefix("www."))
    return blocked


REFERRAL_PREFIX = "official-referral-v1:"
COMPLETE = 2**53 - 1
WORKERS = 8
EXCLUDED_DOMAINS = {
    "inmyroom.ru", "addawards.ru", "design-mate.ru", "luxe-design.ru",
    "lovi-insight.ru", "loviinsight.ru", "pinwin.su", "houzz.ru", "houzz.com",
    "profi.ru", "avito.ru", "fordecor.ru", "salon.ru", "interior.ru",
    "prorusdesign.ru", "addapro.ru", "clubcomplect.ru", "instagram.com",
    "vk.com", "t.me", "behance.net", "2gis.ru", "yandex.ru", "taplink.cc",
}
PRACTICE_LINK = re.compile(
    r"студи\w* дизайн\w* интерьер|интерьерн\w* (?:бюро|студи)|архитектурн\w* бюро"
    r"|interior design (?:studio|bureau)|дизайнер\w* интерьер", re.I
)


def domain(raw):
    try:
        parts = urlsplit(raw)
        host = parts.hostname or ""
        if parts.scheme not in {"http", "https"} or parts.netloc.lower() != host:
            return None
        if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z][a-z0-9-]*", host):
            return None
        if any(host == blocked or host.endswith("." + blocked) for blocked in EXCLUDED_DOMAINS):
            return None
        return host
    except (ValueError, AttributeError):
        return None


def referrals(page, origin):
    urls = {}
    for href, label in page.anchors:
        if not PRACTICE_LINK.search(words(label)):
            continue
        try:
            url = urljoin(origin, href)
        except ValueError:
            continue
        host = domain(url)
        if host and host.removeprefix("www.") != domain(origin).removeprefix("www."):
            urls.setdefault(REFERRAL_PREFIX + host, {"website": f"https://{host}/", "referrer": origin})
        if len(urls) >= 20:
            break
    return urls


def verify_structured(page, url, expected_names):
    records = {}
    ambiguous = False
    visible = " " + words(" ".join(page.words)) + " "
    for node in structured_nodes(page.structured):
        kind = node.get("@type")
        if kind not in ("Organization", "LocalBusiness", "ProfessionalService", "Person"):
            continue
        name, page_url = node.get("name"), node.get("url")
        if not isinstance(name, str) or not 2 <= len(name.strip()) <= 150:
            continue
        normal = identity_key(name)
        if not normal or not isinstance(page_url, str) or domain(page_url) != domain(url):
            continue
        if expected_names and normal not in expected_names:
            continue
        description = node.get("jobTitle") if kind == "Person" else node.get("description")
        address = node.get("address")
        if (not isinstance(description, str) or not PROFESSION.search(description)
                or not isinstance(address, dict) or f" {words(name)} " not in visible
                or not PROFESSION.search(visible)):
            continue
        country = address.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        city = russian_address(country, address.get("addressLocality"))
        if not city:
            continue
        if normal in records and records[normal]["city"] != city:
            ambiguous = True
        record = {"name": name.strip(), "city": city, "_geography": "RU", "website": url,
                  "source_url": url, "specialization": "Дизайн интерьеров",
                  "verified_at": datetime.now(timezone.utc).date().isoformat()}
        if kind != "Person":
            record.update(company=name.strip(), _studio=True)
        records[normal] = record
    if len(records) != 1 or ambiguous:
        raise SourceError("name_or_specialization_unconfirmed")
    return next(iter(records.values()))


def registry_hosts(state):
    leads = {}
    if state:
        for key, entry in state.entries.items():
            if key.startswith(CANDIDATE_PREFIX):
                sites, name = entry.get("websites", ()), identity_key(entry.get("name"))
            elif key.startswith(REFERRAL_PREFIX):
                sites, name = (entry["website"],), ""
            else:
                continue
            for site in sites:
                host = domain(site)
                if host:
                    names = leads.setdefault(host, set())
                    if name:
                        names.add(name)
    return leads


def site_queue(state, supplied_hosts, report):
    blocked = blocked_policy_hosts(state)
    queue = {
        source.url: (source, set()) for source in SOURCES
        if domain(source.url).removeprefix("www.") not in blocked
    }
    selected = {domain(url).removeprefix("www.") for url in queue}
    hosts = {value for value in supplied_hosts if domain("https://" + value) == value}
    leads = {
        host: names for host, names in registry_hosts(state).items()
        if host.removeprefix("www.") not in blocked
    }
    report["policy_blocked_hosts"] = len(blocked)
    report["overture_or_referral_hosts"] = len(leads)
    report["hosts_waiting_for_approval"] = sum(
        host not in hosts and host.removeprefix("www.") not in selected for host in leads
    )
    for host in sorted(hosts & leads.keys()):
        grouped = host.removeprefix("www.")
        if grouped not in selected:
            queue[f"https://{host}/"] = (None, leads[host])
            selected.add(grouped)
    return queue


def inspect_site(url, source, expected_names):
    collector = Collector({domain(url)})
    try:
        page = collector.page(url)
        record = verify_site(collector, source, page) if source else verify_structured(page, url, expected_names)
        return record, referrals(page, url), None
    except SourceError as error:
        return None, {}, str(error)
    except (ValueError, KeyError, TypeError, RecursionError):
        return None, {}, "invalid_official_page"


def collect_official_sites(state, report, *, keep_going, accept, commit, approved_hosts=()):
    metrics = report["official_sites"] = Counter()
    now = int(time.time())
    tasks = []
    queue = site_queue(state, approved_hosts, metrics)
    metrics["admitted"] = len(queue)
    metrics["checked"] = 0
    metrics["verified"] = 0
    metrics["skipped_by_reason"] = Counter()
    for url, candidate in queue.items():
        checkpoint = state.entries.get(SITE_PREFIX + url, 0) if state else 0
        if isinstance(checkpoint, dict):
            retry_at = checkpoint["retry_at"]
            reason = checkpoint["reason"]
        else:
            retry_at = checkpoint
            reason = "previously_completed" if retry_at == COMPLETE else "previously_deferred"
        if retry_at > now:
            metrics["checkpoint_skips"] += 1
            metrics["skipped_by_reason"][reason] += 1
        else:
            tasks.append((url, *candidate))
    metrics["ready"] = len(tasks)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for start in range(0, len(tasks), WORKERS):
            if not keep_going():
                break
            batch = tasks[start:start + WORKERS]
            futures = {pool.submit(inspect_site, *task): task[0] for task in batch}
            saved = {}
            for future in as_completed(futures):
                url = futures[future]
                metrics["checked"] += 1
                record, hints, reason = future.result()
                if reason:
                    metrics[reason] += 1
                    retry = COMPLETE if reason in TERMINAL_ERRORS else now + RETRY_AFTER
                else:
                    accepted = accept({**record, "_channel": "official_portfolios"})
                    if accepted:
                        commit()
                    reason = "verified" if accepted else "duplicate_or_rejected_identity"
                    metrics[reason] += 1
                    for k, hint in hints.items():
                        if k not in saved and state and k not in state.entries:
                            saved[k] = hint
                            metrics["referrals_discovered"] += 1
                    retry = COMPLETE
                saved[SITE_PREFIX + url] = {"retry_at": retry, "reason": reason}
            # Only mark a batch complete once the existing writer verified it.
            if state:
                state.put_many(saved)
