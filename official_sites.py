"""Verify minimal professional facts on approved, first-party websites."""

from collections import Counter
from datetime import datetime, timezone
import re
import time
from urllib.parse import urlsplit

from collector import Collector, SourceError, words
from geography import PROFESSION

# These independent websites were found in Overture Places. Each homepage was
# checked for robots rules and applicable usage restrictions before admission.
# Selectors bind the identity to a first-party title or introduction and the
# city to an office/contact statement, rather than to a project or a client.
MOSCOW = "Москва"
SOURCES = (
    (
        "https://marionstudio.ru/",
        r"^(?P<name>[\w .®&'-]+?)\s*[—–-]\s*дизайн интерьеров",
        r"\bг\s+москва\s+ул\s+мосфильмовская\b",
        True,
    ),
    (
        "https://designmira.ru/",
        r"\bмы\s+(?P<name>[\w -]+?)\s*,\s*студия дизайна интерьеров",
        r"\bадрес\s+105120\s+москва\s+ул\b",
        True,
    ),
    (
        "https://tkachukdesign.ru/",
        r"^дизайнер интерьеров\s*[—–-]\s*(?P<name>[\w-]+ [\w-]+)",
        r"\btkachukdesign\s+ru\s+москва\b",
        False,
    ),
)
TERMINAL_ERRORS = {
    "robots_denied", "invalid_robots", "source_delay_exceeds_budget",
    "source_http_301", "source_http_302", "source_http_307", "source_http_308",
    "source_http_401", "source_http_403", "source_http_404", "source_http_410",
    "source_suspended", "name_or_specialization_unconfirmed", "office_unconfirmed",
}
RETRY_AFTER = 7 * 86400


def verify_site(collector, source):
    url, identity, office, studio = source
    page = collector.page(url)
    # The first word chunks include the title. Keep separators so a name
    # selector cannot run into the navigation or a neighboring heading.
    text = " \n ".join(" ".join(part.split()) for part in page.words if part.strip())
    match = re.search(identity, text, re.I)
    if not match or not PROFESSION.search(match[0]):
        raise SourceError("name_or_specialization_unconfirmed")
    name = " ".join(match["name"].split())
    if not 2 <= len(name) <= 150:
        raise SourceError("name_or_specialization_unconfirmed")
    if not re.search(office, words(text)):
        raise SourceError("office_unconfirmed")
    record = {
        "name": name, "website": url, "source_url": url,
        "city": MOSCOW, "_geography": "RU", "specialization": "Дизайн интерьеров",
        "verified_at": datetime.now(timezone.utc).date().isoformat(),
    }
    if studio:
        record["company"] = name
    return record


def collect_official_sites(state, report, *, keep_going, accept, commit):
    metrics = report["official_sites"] = Counter()
    collector = Collector({urlsplit(source[0]).netloc for source in SOURCES})
    now = int(time.time())
    for source in SOURCES:
        if not keep_going():
            break
        key = "official-sites-v1:" + source[0]
        if state and state.entries.get(key, 0) > now:
            metrics["checkpoint_skips"] += 1
            continue
        metrics["checked"] += 1
        try:
            record = verify_site(collector, source)
        except SourceError as error:
            reason = str(error)
            metrics[reason] += 1
            retry = now + RETRY_AFTER if reason not in TERMINAL_ERRORS else 2**53 - 1
        else:
            if accept(record):
                metrics["verified"] += 1
            commit()
            retry = 2**53 - 1
        if state:
            state.put(key, retry)
            state.flush()
