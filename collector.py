"""Extract candidate professional profiles from permitted public directory pages."""
import argparse
import json
import time
import urllib.request
import urllib.robotparser
from urllib.parse import urljoin, urlsplit
from html.parser import HTMLParser
from main import normalize_profile

BASE = "https://www.inmyroom.ru/"
AGENT = "ColorHunterDirectoryProbe"

class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.title = ""
        self.in_title = False
    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)
    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
    def handle_data(self, data):
        if self.in_title:
            self.title += data

def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.urlopen(req, timeout=20) as response:
        return response.read(2000000).decode("utf-8", errors="replace")

def collect(seeds, limit=5):
    robots = urllib.robotparser.RobotFileParser()
    robots.parse(fetch(urljoin(BASE, "robots.txt")).splitlines())
    delay = max(2, robots.crawl_delay(AGENT) or 0)
    records = []
    seen = set()
    for url in seeds[:20]:
        if urlsplit(url).netloc not in ("www.inmyroom.ru", "inmyroom.ru") or not robots.can_fetch(AGENT, url):
            continue
        time.sleep(delay)
        page = Page()
        page.feed(fetch(url))
        profiles = {normalize_profile(urljoin(url, link)) for link in page.links}
        profiles.discard(None)
        # Multiple profiles may belong to unrelated people: do not infer ownership.
        if len(profiles) != 1 or not page.title.strip():
            continue
        profile = profiles.pop()
        if profile in seen:
            continue
        seen.add(profile)
        records.append({"name": page.title.strip(), "instagram_url": profile,
                        "source_url": url, "review_required": True})
        if len(records) >= limit:
            break
    return records

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("urls", nargs="+", help="Reviewed professional profile URLs")
    args = parser.parse_args()
    records = collect(args.urls)
    print(json.dumps({"candidates": len(records), "inserted": 0, "review_required": True}))
