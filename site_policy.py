"""Audit permission to reuse public professional facts on candidate websites."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.message import Message
from email.utils import parsedate_to_datetime
import http.client
from ipaddress import ip_address
import re
import socket
import ssl
import time
from urllib.parse import urljoin, urlsplit

from collector import AGENT, Collector, SourceError, words
from official_sites import (
    POLICY_LEGACY, POLICY_QUEUES, REFERRAL_PREFIX, SITE_BLOCK_REASONS, SOURCES, WORKERS,
    blocked_policy_hosts, domain,
    referrals, registry_hosts, verify_structured,
)

PER_RUN = 64
MAX_BYTES = 500_000
TIMEOUT = 8
AUDIT_SECONDS = 180
MAX_ATTEMPTS = 4
TEMPORARY = {"source_transport", "source_timeout", "source_http_408", "source_http_429",
             "source_http_500", "source_http_502", "source_http_503", "source_http_504"}
LICENSES = {
    "/publicdomain/zero/1.0": "https://creativecommons.org/publicdomain/zero/1.0/",
    "/licenses/by/4.0": "https://creativecommons.org/licenses/by/4.0/",
}
POLICY_LINK = re.compile(
    r"terms|legal|copyright|privacy|license|politika|soglashen|oferta|правов|лицензи|"
    r"условия использования|пользовательское соглашение|политик|оферт", re.I
)
RESTRICTION = re.compile(
    r"\b(?:парсинг\w*|скрейпинг\w*|scrap(?:e|ing)|data mining|crawler|spider|"
    r"письменн\w* соглас\w*|written (?:permission|consent)|все права защищены|all rights reserved|"
    r"автоматизир\w* (?:сбор|доступ|извлечение)|извлечение данных|"
    r"копирован\w* (?:любых )?материал\w*|не допускается использование)\b", re.I
)
CHALLENGE = re.compile(r"just a moment|verify you are human|making sure you.re not a bot|"
                       r"checking your browser|пройдите проверку|пройдите защиту|captcha challenge", re.I)
AUTOMATION = (
    r"(?:парсинг\w*|скрейпинг\w*|(?:веб |web )?scraping|automated (?:collection|access|extraction)|"
    r"автоматизир\w* (?:сбор|доступ|извлечение)|использовани\w* (?:ботов|роботов))"
)
PROHIBITED = re.compile(
    rf"(?:{AUTOMATION}\s+(?:(?:is|are)\s+)?(?:strictly\s+)?"
    rf"(?:prohibited|forbidden|not (?:allowed|permitted)|запрещ\w*|не допуска\w*)"
    rf"|(?<!не )(?:запрещ\w*|не допуска\w*)\s+(?:люб\w*\s+)?{AUTOMATION}"
    rf"|(?:must not|may not|do not)\s+(?:use|perform|conduct|engage in)\s+{AUTOMATION})",
    re.I,
)


def public_address(host):
    addresses = {entry[4][0] for entry in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    if not addresses or any(
        not ip_address(address).is_global or ip_address(address).is_multicast for address in addresses
    ):
        raise SourceError("non_public_destination")
    # Prefer IPv4 on runners that lack IPv6 connectivity.
    return min(addresses, key=lambda address: (":" in address, address))


class PublicCollector(Collector):
    """Use a pinned public IP and TLS hostname for each untrusted origin."""

    def __init__(self, host):
        super().__init__({host})
        self.host = host
        self.address = None
        self.robots_http = None
        self.retry_after = 0

    def fetch(self, url, origin, content_type, delay=2):
        if domain(url) != self.host or urlsplit(url).scheme != "https":
            raise SourceError("policy_external_destination")
        previous = self.last_request.get(origin)
        if previous is not None:
            time.sleep(max(0, previous + delay - time.monotonic()))
        self.last_request[origin] = time.monotonic()
        connection = http.client.HTTPSConnection(self.host, timeout=TIMEOUT)
        try:
            if self.address is None:
                self.address = public_address(self.host)
            # HTTPSConnection still validates the TLS certificate for self.host.
            connection._create_connection = lambda _, *args: socket.create_connection(
                (self.address, 443), *args
            )
            parts = urlsplit(url)
            connection.request("GET", (parts.path or "/") + ("?" + parts.query if parts.query else ""),
                               headers={"User-Agent": AGENT, "Accept": content_type})
            response = connection.getresponse()
            if content_type == "text/plain":
                self.robots_http = response.status
            if response.status != 200:
                if response.status in (429, 503):
                    self.retry_after = retry_after_timestamp(response.getheader("Retry-After"), time.time())
                raise SourceError(f"source_http_{response.status}")
            headers = Message()
            headers["Content-Type"] = response.getheader("Content-Type") or "application/octet-stream"
            if headers.get_content_type() != content_type:
                raise SourceError("unexpected_content_type")
            body = bytearray()
            while len(body) <= MAX_BYTES and time.monotonic() - self.last_request[origin] <= TIMEOUT:
                chunk = response.read1(min(65536, MAX_BYTES + 1 - len(body)))
                if not chunk:
                    return body.decode(headers.get_content_charset() or "utf-8", errors="replace")
                body.extend(chunk)
            raise SourceError("source_response_limit" if len(body) > MAX_BYTES else "source_timeout")
        except ssl.SSLCertVerificationError:
            raise SourceError("source_tls_certificate") from None
        except (OSError, http.client.HTTPException, UnicodeError, LookupError, ValueError):
            raise SourceError("source_transport") from None
        finally:
            connection.close()


def retry_after_timestamp(value, now):
    if not value:
        return 0
    if value.isascii() and value.isdecimal() and len(value) <= 12:
        return int(now) + int(value)
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return int(retry_at.timestamp())
    except (ValueError, OverflowError, TypeError):
        return 0


def check_direct_prohibition(text):
    if PROHIBITED.search(" ".join(text.split())):
        raise SourceError("automated_collection_prohibited")


def policy_links(page, root):
    links = set()
    for href, label in page.anchors:
        if not POLICY_LINK.search(href + " " + label):
            continue
        parts = urlsplit(urljoin(root, href))
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.query or len(href) > 1024):
            raise SourceError("policy_scope_needs_review")
        url = parts._replace(fragment="").geturl()
        if url == root and href.startswith("#"):
            continue  # Any inline policy is included in the homepage review.
        links.add(url)
        if len(links) > 4:
            break
    return sorted(links)


def explicit_license(page):
    found = set()
    for raw in page.licenses:
        parts = urlsplit(raw)
        if (parts.scheme != "https" or parts.netloc != "creativecommons.org"
                or parts.query or parts.fragment):
            return None
        license_url = LICENSES.get(parts.path.rstrip("/"))
        if not license_url:
            return None
        found.add(license_url)
    return next(iter(found)) if len(found) == 1 else None


def audit_host(host, names):
    root = f"https://{host}/"
    collector = PublicCollector(host)
    inspected = {"checked_at": datetime.now(timezone.utc).isoformat(),
                 "robots_url": root + "robots.txt", "policy_urls": []}
    try:
        # A missing robots.txt permits a policy probe, but cannot confer a license.
        page = collector.page(root)
        text = " ".join(page.words)
        if CHALLENGE.search(text[:2500]):
            raise SourceError("access_challenge")
        check_direct_prohibition(text)
        links = policy_links(page, root)
        inspected["policy_urls"] = links[:4]
        if len(links) > 4 or any(domain(url) != host or not url.startswith(root) for url in links):
            raise SourceError("policy_scope_needs_review")
        for url in links:
            policy = collector.page(url)
            policy_text = " ".join(policy.words)
            if CHALLENGE.search(policy_text[:2500]):
                raise SourceError("access_challenge")
            check_direct_prohibition(policy_text)
            text += " " + policy_text
        if RESTRICTION.search(words(text)):
            raise SourceError("policy_restriction_or_conflict")
        license_url = explicit_license(page)
        if not license_url:
            raise SourceError("no_explicit_open_license")
        inspected["license"] = license_url
        record = verify_structured(page, root, names)
        if f' {words(record["city"])} ' not in f' {words(" ".join(page.words))} ':
            raise SourceError("office_unconfirmed")
        record["source_note"] = f'{root} | {record["name"]} | {license_url} | Извлечены профессиональные факты'
        inspected.update(status="admitted", reason="explicit_open_license")
        return inspected, record, referrals(page, root)
    except SourceError as error:
        reason = str(error)
        status = "blocked" if reason in SITE_BLOCK_REASONS else "deferred" if reason in TEMPORARY else "manual_review"
        inspected.update(status=status, reason=reason)
        if status == "deferred" and isinstance(collector.retry_after, int):
            inspected["retry_after"] = collector.retry_after
    except (ValueError, KeyError, TypeError, RecursionError):
        inspected.update(status="manual_review", reason="invalid_policy_or_page")
    finally:
        inspected["robots_http"] = collector.robots_http if isinstance(collector.robots_http, int) else None
    return inspected, None, {}


def saved_decisions(state):
    decisions = {}
    migrations = {}
    for key, result in state.entries.items():
        prefix, _, host = key.partition(":")
        prefix += ":"
        if prefix == POLICY_LEGACY:
            result = dict(result, host=host)
            if result["status"] == "manual_review" and result["reason"] in TEMPORARY:
                checked = datetime.fromisoformat(result["checked_at"]).timestamp()
                result.update(status="deferred", attempts=1, retry_at=int(checked) + 3600)
            migrations[POLICY_QUEUES[result["status"]] + host.removeprefix("www.")] = result
        elif prefix in POLICY_QUEUES.values():
            decisions.setdefault(host, []).append(result)
    migrated = {}
    for key, result in migrations.items():
        host = result["host"].removeprefix("www.")
        if host not in decisions:
            decisions[host] = [result]
            migrated[key] = result
    if migrated:
        state.put_many(migrated)
    return {
        host: max(results, key=lambda result: (result["status"] == "blocked", result["checked_at"]))
        for host, results in decisions.items()
    }


def schedule_retry(result, previous, now):
    attempts = previous.get("attempts", 0) + 1
    result["attempts"] = attempts
    if attempts >= MAX_ATTEMPTS:
        result.update(status="manual_review", last_failure=result["reason"], reason="temporary_retry_limit")
    else:
        delay = min(24, 2 ** (attempts - 1)) * 3600
        result["retry_at"] = max(now + delay, result.get("retry_after", 0))


def collect_policy_sites(state, report, *, keep_going, accept, commit, approved_hosts=(), expanded=False):
    stats = report["official_site_policy"] = Counter()
    if state is None:
        stats["missing_checkpoint"] = 1
        return
    approved = {value.removeprefix("www.") for value in approved_hosts}
    approved.update(domain(source.url).removeprefix("www.") for source in SOURCES)
    decisions = saved_decisions(state)
    for result in decisions.values():
        stats[f"previous_{result['status']}"] += 1
    now = int(time.time())
    domain_budget = PER_RUN + 32 if expanded else PER_RUN
    deadline = time.monotonic() + (AUDIT_SECONDS + 60 if expanded else AUDIT_SECONDS)
    seen = approved | blocked_policy_hosts(state)
    fresh, due = [], []
    for host, names in registry_hosts(state).items():
        canonical = host.removeprefix("www.")
        if canonical in seen:
            continue
        seen.add(canonical)
        previous = decisions.get(canonical)
        if previous is None:
            fresh.append((host, names, {}))
        elif previous["status"] == "deferred":
            if previous["retry_at"] <= now:
                # Retry the original origin, never an alternate host.
                due.append((previous["host"], names, previous))
            else:
                stats["cooldown"] += 1
    # Reserve most of each run for fresh domains while continuing due retries.
    due.sort(key=lambda task: task[2]["retry_at"])
    # Check today's search leads before a large historical discovery backlog.
    fresh.sort(key=lambda task: -state.entries.get(REFERRAL_PREFIX + task[0], {}).get("discovered_hour", 0))
    retry_slots = domain_budget if not fresh else domain_budget // 4
    pending = due[:retry_slots] + fresh[:domain_budget - min(len(due), retry_slots)]
    stats["pending_before"] = len(fresh) + len(due)
    stats["checked"] = 0
    stats["insert_candidates"] = 0
    stats["reasons"] = Counter()
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for start in range(0, len(pending), WORKERS):
            if not keep_going() or time.monotonic() >= deadline:
                break
            batch = pending[start:start + WORKERS]
            jobs = {pool.submit(audit_host, host, names): (host, previous) for host, names, previous in batch}
            saved = {}
            for future in as_completed(jobs):
                host, previous = jobs[future]
                result, record, hints = future.result()
                result["host"] = host
                if result["status"] == "deferred":
                    schedule_retry(result, previous, int(time.time()))
                stats["checked"] += 1
                stats[result["status"]] += 1
                stats["reasons"][result["reason"]] += 1
                if record and accept(record):
                    commit()
                    stats["insert_candidates"] += 1
                saved[POLICY_QUEUES[result["status"]] + host.removeprefix("www.")] = result
                saved.update({key: value for key, value in hints.items() if key not in state.entries})
            state.put_many(saved)
    stats["pending_after"] = stats["pending_before"] - stats["checked"]
