import urllib.request
import urllib.robotparser
from urllib.parse import urljoin
from html.parser import HTMLParser

BASE = "https://www.inmyroom.ru/"
AGENT = "ColorHunterDirectoryProbe"
class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(urljoin(BASE, href))

def fetch(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT}), timeout=20) as r:
        return r.read(2000000).decode("utf-8", errors="replace")

if __name__ == "__main__":
    robots = urllib.robotparser.RobotFileParser()
    robots.parse(fetch(urljoin(BASE, "robots.txt")).splitlines())
    if not robots.can_fetch(AGENT, BASE):
        raise SystemExit("Source disallows automated access")
    parser = Links()
    parser.feed(fetch(BASE))
    print("Public homepage accessible; links:", len(parser.links))
    print("Potential directory links:", sum("designer" in u or "professional" in u for u in parser.links))
    print("Diagnostic only; no spreadsheet writes.")
