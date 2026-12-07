"""Audit permission to reuse public professional facts on candidate websites."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.message import Message
import http.client
from ipaddress import ip_address
import re
import socket
import time
from urllib.parse import urljoin, urlsplit

from collector import AGENT, Collector, SourceError, words
from official_sites import (
    SOURCES, WORKERS, domain, referrals, registry_hosts, verify_structured,
)

PREFIX = "official-policy-v1:"
PER_RUN = 64
MAX_BYTES = 500_000
TIMEOUT = 8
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
BLOCKS = {"robots_denied", "source_http_401", "source_http_403",
          "source_http_429", "access_challenge", "non_public_destination"}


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
            raise SourceError("source_response_limit")
        except (OSError, http.client.HTTPException, UnicodeError, LookupError, ValueError):
            raise SourceError("source_transport") from None
        finally:
            connection.close()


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
        links = policy_links(page, root)
        inspected["policy_urls"] = links[:4]
        if len(links) > 4 or any(domain(url) != host or not url.startswith(root) for url in links):
            raise SourceError("policy_scope_needs_review")
        for url in links:
            policy = collector.page(url)
            text += " " + " ".join(policy.words)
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
        inspected.update(status="blocked" if reason in BLOCKS else "manual_review", reason=reason)
    except ValueError:
        inspected.update(status="manual_review", reason="invalid_policy_url")
    finally:
        inspected["robots_http"] = collector.robots_http if isinstance(collector.robots_http, int) else None
    return inspected, None, {}


def collect_policy_sites(state, report, *, keep_going, accept, commit, approved_hosts=()):
    stats = report["official_site_policy"] = Counter()
    if state is None:
        stats["missing_checkpoint"] = 1
        return
    approved = {value.removeprefix("www.") for value in approved_hosts}
    approved.update(domain(source.url).removeprefix("www.") for source in SOURCES)
    audited = {
        key[len(PREFIX):]: result for key, result in state.entries.items() if key.startswith(PREFIX)
    }
    for result in audited.values():
        stats[f"previous_{result['status']}"] += 1
    visited = set(approved)
    visited.update(host.removeprefix("www.") for host in audited)
    pending = []
    for host, names in registry_hosts(state).items():
        canonical = host.removeprefix("www.")
        if canonical not in visited:
            pending.append((host, names))
            visited.add(canonical)
    stats["pending_before"] = len(pending)
    stats["checked"] = 0
    stats["insert_candidates"] = 0
    stats["reasons"] = Counter()
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for start in range(0, min(len(pending), PER_RUN), WORKERS):
            if not keep_going():
                break
            batch = pending[start:min(start + WORKERS, PER_RUN)]
            jobs = {pool.submit(audit_host, host, names): host for host, names in batch}
            saved = {}
            for future in as_completed(jobs):
                host = jobs[future]
                result, record, hints = future.result()
                stats["checked"] += 1
                stats[result["status"]] += 1
                stats["reasons"][result["reason"]] += 1
                if record and accept(record):
                    commit()
                    stats["insert_candidates"] += 1
                saved[PREFIX + host] = result
                saved.update({key: value for key, value in hints.items() if key not in state.entries})
            state.put_many(saved)
    stats["pending_after"] = stats["pending_before"] - stats["checked"]
