"""Conservative attribution of an Instagram link to an individual interior designer."""
from dataclasses import dataclass, field
import json
import re
from urllib.parse import urljoin, urlsplit

from identity import key, name_key
from main import normalize_profile

ROLE = re.compile(
    r"\b(?:interior designer|дизайнер(?:а|ом|ы)? "
    r"(?:(?:жилых|частных|общественных|коммерческих|и)\s+){0,4}интерьер\w*)\b",
    re.I,
)
NAME = re.compile(r"[^\W\d_]+(?:[-’'][^\W\d_]+)*(?:\s+[^\W\d_]+(?:[-’'][^\W\d_]+)*){1,3}", re.UNICODE)
SOCIAL_LABEL = re.compile(r"\b(?:instagram|инстаграм)\b", re.I)
STUDIO_LABEL = re.compile(r"\b(?:studio|company|brand|студи\w*|компани\w*|бренд\w*)\b", re.I)
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
CONTEXTS = {"article", "section", "address", "div", "p", "li", "main"}
HEADINGS = {"h1", "h2", "h3", "title"}
TRANSLIT = dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюя",
                    "a b v g d e zh z i y k l m n o p r s t u f kh ts ch sh shch - y - e yu ya".split(), strict=True))


def person_name(value, *, labeled=False):
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())
    if not NAME.fullmatch(name) or (not labeled and not all(token[0].isupper() for token in name.split())):
        return None
    if ROLE.search(name) or STUDIO_LABEL.search(name):
        return None
    return name


def profile_url(url, base):
    if not isinstance(url, str):
        return None
    try:
        return normalize_profile(urljoin(base, url))
    except ValueError:
        return None


def name_matches_handle(name, profile):
    def latin(part):
        return "".join(TRANSLIT.get(char, char) for char in part).replace("-", "")

    parts = [latin(part) for part in key(name).split()]
    handle = re.sub(r"[._]", "", urlsplit(profile).path.strip("/"))
    return len(parts) >= 2 and handle in {"".join(parts), "".join(reversed(parts))}


@dataclass
class Element:
    tag: str
    attrs: dict
    text: list = field(default_factory=list)
    links: list = field(default_factory=list)
    overflow: bool = False

    def append(self, value):
        if len(self.text) < 70:
            self.text.append(value)
        else:
            self.overflow = True

    @property
    def content(self):
        return " ".join(" ".join(self.text).split())


class PageEvidence:
    def __init__(self):
        self.stack = []
        self.contexts = []
        self.headings = []
        self.metadata = {}
        self.visible = []
        self.microdata = []
        self.too_complex = False

    def start(self, tag, attrs):
        if self.too_complex or len(self.stack) >= 100:
            self.too_complex = True
            return
        info = dict(attrs)
        if tag == "meta":
            field = (info.get("name") or info.get("property") or "").lower()
            if field in {"author", "dc.creator", "og:title", "og:description", "description"}:
                self.metadata.setdefault(field, []).append(info.get("content") or "")
        if tag in VOID:
            if tag == "img" and info.get("alt") and self.stack and self.stack[-1].tag == "a":
                self.stack[-1].append(info["alt"])
            if info.get("itemprop") in {"name", "jobTitle", "sameAs"}:
                self.micro_property(info, info.get("content") or info.get("href"))
            return
        self.stack.append(Element(tag, info))
        if tag == "a" and info.get("itemprop") == "sameAs":
            self.micro_property(info, info.get("href"))

    def micro_property(self, attrs, value):
        for frame in reversed(self.stack):
            if "itemscope" in frame.attrs:
                if frame.attrs.get("itemtype", "").rstrip("/").endswith("/Person"):
                    frame.attrs.setdefault("_properties", {}).setdefault(attrs["itemprop"], []).append(value)
                break

    def data(self, data):
        if data.strip() and not self.too_complex:
            if not any(frame.tag in {"head", "title"} for frame in self.stack):
                self.visible.append(data.strip())
            for frame in self.stack:
                if frame.tag in CONTEXTS | HEADINGS | {"a"} or "itemprop" in frame.attrs:
                    frame.append(data.strip())

    def end(self, tag):
        if self.too_complex:
            return
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                break
        else:
            return
        while len(self.stack) > index:
            frame = self.stack.pop()
            if frame.tag in HEADINGS and frame.content:
                self.headings.append(frame.content)
            if frame.tag == "a":
                label = " ".join(filter(None, (frame.content, frame.attrs.get("aria-label"), frame.attrs.get("title"))))
                excluded = any(parent.tag in {"footer", "nav"} for parent in self.stack)
                for parent in self.stack:
                    if parent.tag in CONTEXTS and not excluded and len(parent.links) < 20:
                        parent.links.append((frame.attrs.get("href"), label))
            if frame.tag in CONTEXTS and not frame.overflow and 0 < len(frame.content) <= 650:
                self.contexts.append(frame)
                if len(self.contexts) > 4000:
                    self.too_complex = True
                    return
            prop = frame.attrs.get("itemprop")
            if prop in {"name", "jobTitle"} and frame.content:
                self.micro_property(frame.attrs, frame.content)
            if "_properties" in frame.attrs:
                self.microdata.append(frame.attrs["_properties"])


def structured_nodes(scripts):
    for script in scripts:
        try:
            root = json.loads(script)
        except (ValueError, RecursionError):
            continue
        pending = [root]
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(node)
            elif isinstance(node, dict):
                yield node
                pending.extend(node[field] for field in ("@graph", "mainEntity", "author", "founder", "member")
                               if field in node)


def values(value):
    return value if isinstance(value, list) else [value]


def unique_owner(page, profiles, url):
    """Return a person/profile pair only when independent evidence agrees."""
    evidence = page.evidence
    if evidence.too_complex:
        return None
    visible = " " + key(" ".join(evidence.visible)) + " "
    owners = {}
    blocked = set()
    claimed = {}
    names = set()
    structured = list(structured_nodes(page.structured))
    for node in structured:
        types = {str(kind).rstrip("/").split("/")[-1] for kind in values(node.get("@type"))}
        links = {profile_url(link, url) for link in values(node.get("sameAs"))}
        if types & {"Organization", "LocalBusiness", "ProfessionalService", "Corporation", "DesignAgency", "Brand"}:
            blocked.update(links & profiles)
        # Preserve the specific attribution from an explicit Person node even if
        # its profession has to be corroborated with visible page text.
        if "Person" in types:
            name = person_name(node.get("name"), labeled=True)
            if name:
                names.add(name)
                for profile in links & profiles:
                    claimed.setdefault(profile, set()).add(name_key(name))
                    if any(isinstance(role, str) and ROLE.search(role) for role in values(node.get("jobTitle"))):
                        owners[(name_key(name), profile)] = name

    for props in evidence.microdata:
        for raw in props.get("name", []):
            name = person_name(raw, labeled=True)
            if not name:
                continue
            names.add(name)
            for profile in {profile_url(link, url) for link in props.get("sameAs", [])} & profiles:
                claimed.setdefault(profile, set()).add(name_key(name))
                if any(ROLE.search(role) for role in props.get("jobTitle", [])):
                    owners[(name_key(name), profile)] = name

    for value in evidence.headings + [value for entries in evidence.metadata.values() for value in entries]:
        for part in re.split(r"\s+[|—–-]\s+|[|,;:]", value):
            if name := person_name(part.strip()):
                names.add(name)
    for block in evidence.contexts:
        if ROLE.search(block.content):
            for part in re.split(r"\s+[|—–-]\s+|[,.;:!?()]", block.content):
                cleaned = re.sub(r"^(?:меня зовут|я|my name is|I am|I’m)\s+", "", part.strip(), flags=re.I)
                if name := person_name(cleaned):
                    names.add(name)

    for name in sorted(names):
        normalized = key(name)
        if f" {normalized} " not in visible:
            continue
        proper_role = False
        for block in evidence.contexts:
            words = key(block.content)
            for match in ROLE.finditer(block.content):
                role = key(match.group())
                if (f" {normalized} {role} " in f" {words} "
                        or f" {role} {normalized} " in f" {words} "):
                    break
            else:
                continue
            proper_role = True
            for href, label in block.links:
                profile = profile_url(href, url)
                if profile not in profiles or STUDIO_LABEL.search(label):
                    continue
                label_names_person = f" {normalized} " in f" {key(label)} "
                adjacent = any(
                    f" {normalized} " in f" {key(block.content[max(0, m.start()-110):m.end()+110])} "
                    for m in SOCIAL_LABEL.finditer(block.content)
                )
                if label_names_person or (
                    adjacent and SOCIAL_LABEL.search(label or block.content)
                    and name_matches_handle(name, profile)
                ):
                    owners[(name_key(name), profile)] = name
        if proper_role:
            for profile, claimants in claimed.items():
                if claimants == {name_key(name)}:
                    owners[(name_key(name), profile)] = name
    # Reject owners that are not visible, shared accounts and contradictory
    # Person claims. Retain the old safeguard against multiple plausible owners.
    candidates = [
        (name, profile) for (identity, profile), name in owners.items()
        if profile not in blocked and claimed.get(profile, {identity}) == {identity}
        and f" {key(name)} " in visible
    ]
    return candidates[0] if len(candidates) == 1 else None
