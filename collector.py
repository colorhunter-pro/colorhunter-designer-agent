"""Verify reviewed professional source pages against their linked Instagram profiles."""
import http.client
import json
import re
import time
import urllib.error
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit

from main import normalize_profile
from geography import russian_address

AGENT = "ColorHunterDirectoryProbe"
MAX_BODY = 2_000_000


class SourceError(Exception):
    """A safe, aggregateable source failure category."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


opener = urllib.request.build_opener(NoRedirect())


def read_url(url, headers, max_body=MAX_BODY, content_type=None):
    request = urllib.request.Request(url, headers=headers)
    with opener.open(request, timeout=15) as response:
        if content_type and response.headers.get_content_type() != content_type:
            raise SourceError("unexpected_content_type")
        body = response.read(max_body + 1)
        if len(body) > max_body:
            raise SourceError("response_too_large")
        charset = response.headers.get_content_charset()
        if not charset and content_type == "text/html":
            declaration = re.search(rb"<meta\b[^>]*\bcharset\s*=\s*[\x22\x27]?([a-z0-9_-]+)", body[:4096], re.I)
            if declaration:
                charset = declaration[1].decode("ascii")
        return body.decode(charset or "utf-8", errors="replace")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.anchors = []
        self.licenses = []
        self.in_head = False
        self.anchor = None
        self.words = []
        self.hidden = None
        self.structured = []
        self.next_links = []

    def handle_starttag(self, tag, attrs):
        if tag == "head":
            self.in_head = True
        if tag == "link" and self.in_head:
            attributes = dict(attrs)
            if "license" in (attributes.get("rel") or "").lower().split() and attributes.get("href"):
                self.licenses.append(attributes["href"])
        if tag in {"script", "style", "template"} and self.hidden is None:
            self.hidden = tag
            if tag == "script" and dict(attrs).get("type") == "application/ld+json":
                self.hidden = "jsonld"
        if tag in {"a", "link"} and self.hidden is None:
            attributes = dict(attrs)
            if "next" in (attributes.get("rel") or "").lower().split() and attributes.get("href"):
                self.next_links.append(attributes["href"])
        if tag == "a" and self.hidden is None:
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)
                self.anchor = (href, [])

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False
        if tag == "a" and self.anchor:
            href, label = self.anchor
            self.anchors.append((href, " ".join(label)))
            self.anchor = None
        if tag == self.hidden or (tag == "script" and self.hidden == "jsonld"):
            self.hidden = None

    def handle_data(self, data):
        if self.hidden is None:
            self.words.append(data)
            if self.anchor:
                self.anchor[1].append(data)
        elif self.hidden == "jsonld":
            self.structured.append(data)


def source_origin(url, allowed_hosts):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc.lower() not in allowed_hosts:
        raise SourceError("source_not_approved")
    return "https://" + parts.netloc.lower()


def conservative_denials(content):
    # Older RobotFileParser versions lack wildcard and longest-match handling.
    # Honor any matching Disallow conservatively, including other agent groups.
    patterns = []
    for line in content.splitlines():
        directive, _, value = line.partition("#")[0].partition(":")
        value = unquote(value.strip())
        if directive.strip().lower() == "disallow" and value:
            anchored = value.endswith("$")
            if anchored:
                value = value[:-1]
            pattern = ".*".join(re.escape(part) for part in value.split("*"))
            patterns.append(re.compile(pattern + ("$" if anchored else "")))
    return patterns


def words(value):
    return " ".join(re.findall(r"\w+", value.casefold()))


def structured_nodes(scripts):
    for script in scripts:
        try:
            root = json.loads(script)
        except (ValueError, RecursionError):
            continue
        nodes = root if isinstance(root, list) else [root]
        if isinstance(root, dict) and isinstance(root.get("@graph"), list):
            nodes = root["@graph"]
        yield from (node for node in nodes if isinstance(node, dict))


def structured_location(scripts, name):
    cities = set()
    for node in structured_nodes(scripts):
        label = node.get("name")
        if not isinstance(label, str) or words(label) != name:
            continue
        address = node.get("address")
        if not isinstance(address, dict):
            continue
        country = address.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        city = russian_address(country, address.get("addressLocality"), address.get("addressRegion"))
        if not city:
            return None
        cities.add(city)
    return cities.pop() if len(cities) == 1 else None


def structured_person(scripts, profile):
    names = set()
    for node in structured_nodes(scripts):
        if not isinstance(node, dict) or node.get("@type") != "Person":
            continue
        name, job, links = (node.get(field) for field in ("name", "jobTitle", "sameAs"))
        links = [links] if isinstance(links, str) else links
        if (isinstance(name, str) and 2 <= len(words(name).split()) <= 5
                and isinstance(job, str)
                and re.search(r"interior designer|дизайнер интерьер", job.casefold())
                and isinstance(links, list)
                and profile in {normalize_profile(link) for link in links}):
            names.add(name.strip())
    if len(names) != 1:
        raise SourceError("person_not_confirmed")
    return names.pop()


class Collector:
    def __init__(self, allowed_hosts):
        self.allowed_hosts = allowed_hosts
        self.rules = {}
        self.last_request = {}
        self.requests = dict.fromkeys(("robots", "evidence_pages"), 0)

    def fetch(self, url, origin, content_type, delay=2):
        if origin in self.last_request:
            time.sleep(max(0, self.last_request[origin] + delay - time.monotonic()))
        self.last_request[origin] = time.monotonic()
        self.requests["robots" if content_type == "text/plain" else "evidence_pages"] += 1
        try:
            return read_url(url, {"User-Agent": AGENT}, content_type=content_type)
        except urllib.error.HTTPError as error:
            raise SourceError(f"source_http_{error.code}") from error
        except (OSError, http.client.HTTPException, LookupError) as error:
            raise SourceError("source_transport") from error

    def robots(self, origin):
        if origin not in self.rules:
            rules = urllib.robotparser.RobotFileParser()
            try:
                content = self.fetch(origin + "/robots.txt", origin, "text/plain")
                if "\ufffd" in content or content.lstrip().startswith("<"):
                    raise SourceError("invalid_robots")
                rules.parse(content.splitlines())
                self.rules[origin] = rules, conservative_denials(content)
            except SourceError as error:
                if str(error) == "source_http_404":
                    # RFC 9309 §2.3.1.3. verify() still requires a separately approved host.
                    rules.parse([])
                    self.rules[origin] = rules, ()
                else:
                    self.rules[origin] = error
        rules = self.rules[origin]
        if isinstance(rules, SourceError):
            raise rules
        return rules

    def page(self, url):
        origin = source_origin(url, self.allowed_hosts)
        rules, denials = self.robots(origin)
        parts = urlsplit(url)
        path = unquote((parts.path or "/") + ("?" + parts.query if parts.query else ""))
        if not rules.can_fetch(AGENT, url) or any(pattern.match(path) for pattern in denials):
            raise SourceError("robots_denied")

        rate = rules.request_rate(AGENT)
        delay = max(2, rules.crawl_delay(AGENT) or 0, rate.seconds / rate.requests if rate and rate.requests else 0)
        if delay > 60:
            raise SourceError("source_delay_exceeds_budget")
        try:
            content = self.fetch(url, origin, "text/html", delay)
        except SourceError as error:
            if str(error) in {"source_http_403", "source_http_429", "source_http_503"}:
                self.rules[origin] = SourceError("source_suspended")
            raise

        page = Page()
        page.feed(content)
        page.close()
        return page

    def verify(self, candidate, *, discover_profile=False, overture_person=False, optional_profile=False):
        url = candidate["source_url"]
        page = self.page(url)
        profiles = set()
        for link in page.links:
            try:
                profile = normalize_profile(urljoin(url, link))
            except ValueError:
                continue
            if profile:
                profiles.add(profile)
        profile_error = SourceError("instagram_link_missing_or_ambiguous")
        profile_error.has_profile_links = bool(profiles)
        if overture_person:
            if len(profiles) != 1:
                raise profile_error
            candidate = {**candidate, "name": structured_person(page.structured, next(iter(profiles)))}
        name = words(candidate["name"])
        page_words = f" {words(' '.join(page.words))} "
        if not name or f" {name} " not in page_words:
            error = SourceError("name_not_confirmed")
            error.has_profile_links = bool(profiles)
            raise error
        if discover_profile:
            if len(profiles) != 1:
                raise profile_error
            candidate = {**candidate, "instagram_url": next(iter(profiles))}
        if candidate.get("instagram_url") and profiles != {candidate["instagram_url"]}:
            if not optional_profile:
                raise profile_error
            candidate = {field: value for field, value in candidate.items() if field != "instagram_url"}
        profession = r"interior designer|дизайнер(?:а|ом|ы)? интерьер"
        if candidate.get("_studio"):
            profession += r"|interior design|дизайн(?:а)? интерьер"
        if not overture_person and not re.search(profession, page_words):
            raise SourceError("profession_not_confirmed")
        verified = {**candidate, "verified_at": datetime.now(timezone.utc).date().isoformat()}
        city = structured_location(page.structured, name)
        if city:
            verified.update(city=city, _geography="RU", specialization="Дизайн интерьеров")
        verified["_contact_links"] = list(dict.fromkeys(
            link for link in page.links if link.lower().startswith(("mailto:", "tel:"))
        ))[:30]
        company = words(verified.get("company", ""))
        if not company or f" {company} " not in page_words:
            verified.pop("company", None)
        return verified
