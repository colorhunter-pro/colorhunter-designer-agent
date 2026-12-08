"""Read the two existing tabs and append verified records to the Instagram tab."""
from email.utils import parsedate_to_datetime
import http.client
import json
import re
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

from collector import opener
from main import normalize_profile
from identity import Identities

TARGET = "Дизайнеры — общая база"
OTHER_TAB = "Дизайнеры России"
DEFAULT_HEADERS = {
    "name": "Имя и фамилия",
    "company": "Компания / студия",
    "email": "Email",
    "phone": "Телефон",
    "instagram_handle": "Instagram",
    "other_links": "Другие соцсети",
    "website": "Сайт",
    "specialization": "Специализация",
    "instagram_url": "Ссылка на профиль Instagram",
    "followers": "Количество подписчиков Instagram",
    "verified_at": "Дата проверки",
    "source_url": "Примечания",
}
DEFAULT_OTHER_INSTAGRAM_HEADER = "Instagram"
OTHER_NAME = "Имя и фамилия дизайнера"
OTHER_COMPANY = "Название компании или студии"
REQUIRED_FIELDS = {"name", "source_url"}
OPTIONAL_FIELDS = {"company", "followers", "email", "phone", "other_links", "instagram_handle", "instagram_url", "website", "specialization", "verified_at", "city"}


class SheetsError(Exception):
    """A safe, aggregateable Sheets failure category."""


def column(index):
    label = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        label = chr(65 + remainder) + label
    return label


def tab_range(title, cells):
    return "'" + title.replace("'", "''") + "'!" + cells


def source_identity(value):
    if not isinstance(value, str):
        return None
    if directory := re.search(r" \| Directory ID: ([0-9a-f]{64})(?:\s|$)", value):
        return "directory:" + directory[1]
    if gers := re.search(r"GERS: ([\da-f-]{36})", value):
        return gers[1]
    if wikidata := re.match(r"https://www\.wikidata\.org/wiki/(Q[1-9]\d*)(?:\s|$)", value):
        return "wikidata:" + wikidata[1]
    if osm := re.match(r"https://www\.openstreetmap\.org/((?:node|way|relation)/[1-9]\d*)(?:\s|$)", value):
        return "osm:" + osm[1]
    return None


def profile_in_cell(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    formula = re.fullmatch(r'=HYPERLINK\(\s*"([^"]+)"\s*[,;].*\)', value, re.IGNORECASE)
    if formula:
        value = formula[1]
    if value.startswith("@"):
        value = "https://www.instagram.com/" + value[1:]
    elif re.match(r"^(?:www\.)?instagram\.com/", value, re.IGNORECASE):
        value = "https://" + value
    elif value.startswith("http://"):
        value = "https://" + value[7:]
    return normalize_profile(value)


class Sheets:
    def __init__(self, sheet_id, token, headers, other_instagram_header):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", sheet_id) or not token:
            raise SheetsError("missing_sheets_configuration")
        if not isinstance(headers, dict) or not (
            REQUIRED_FIELDS <= headers.keys() <= REQUIRED_FIELDS | OPTIONAL_FIELDS
        ):
            raise SheetsError("invalid_header_mapping")
        if any(not isinstance(value, str) or not value.strip() for value in headers.values()):
            raise SheetsError("invalid_header_mapping")
        if len(set(headers.values())) != len(headers) or not other_instagram_header.strip():
            raise SheetsError("invalid_header_mapping")
        self.base = "https://sheets.googleapis.com/v4/spreadsheets/" + sheet_id
        self.token = token
        self.headers = headers
        self.other_header = other_instagram_header
        self.target_header = []
        self.target_grid = {}

    def request(self, path, query=None, data=None):
        url = self.base + path
        if query:
            url += "?" + urlencode(query, doseq=True)
        request = urllib.request.Request(
            url,
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
            data=json.dumps(data).encode() if data is not None else None,
        )
        for attempt in range(3):
            try:
                with opener.open(request, timeout=30) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                retryable = error.code == 429 or (data is None and error.code in {500, 502, 503, 504})
                if not retryable or attempt == 2:
                    raise
                # A quota rejection did not execute the request. Never retry
                # an ambiguous append.
                retry_after = error.headers.get("Retry-After") if error.headers else None
                if retry_after is None:
                    delay = 2 ** (attempt + 1)
                elif retry_after.isdecimal():
                    delay = int(retry_after)
                else:
                    try:
                        delay = max(0, parsedate_to_datetime(retry_after).timestamp() - time.time())
                    except (TypeError, ValueError, OverflowError):
                        raise error from None
                if delay > 30:
                    raise
                time.sleep(delay)
            except (OSError, http.client.HTTPException):
                if data is not None or attempt == 2:
                    raise
                time.sleep(2 ** (attempt + 1))

    def values(self, name, cells, render="UNFORMATTED_VALUE"):
        path = "/values/" + quote(tab_range(name, cells), safe="")
        return self.request(path, {"valueRenderOption": render}).get("values", [])

    def batch_values(self, ranges, render="UNFORMATTED_VALUE"):
        response = self.request("/values:batchGet", {
            "ranges": [tab_range(title, cells) for title, cells in ranges],
            "valueRenderOption": render,
        })
        values = response.get("valueRanges")
        if not isinstance(values, list) or len(values) != len(ranges):
            raise SheetsError("unexpected_batch_read_response")
        return [block.get("values", []) for block in values]

    def profiles(self, name, index):
        letter = column(index + 1)
        return self.parse_profiles(self.values(name, f"{letter}2:{letter}", render="FORMULA"))

    @staticmethod
    def parse_profiles(rows):
        result = set()
        for row in rows:
            if not row or row[0] is None or (isinstance(row[0], str) and not row[0].strip()):
                continue
            profile = profile_in_cell(row[0])
            if not profile:
                raise SheetsError("unrecognized_instagram_cell")
            result.add(profile)
        return result

    @staticmethod
    def identity_columns(headers, name, company):
        if headers.count(name) != 1 or headers.count(company) != 1:
            raise SheetsError("identity_headers_mismatch")
        name_index, company_index = headers.index(name), headers.index(company)
        start, end = sorted((name_index, company_index))
        return f"{column(start + 1)}2:{column(end + 1)}", name_index - start, company_index - start

    def snapshot(self):
        metadata = self.request("", {"fields": "sheets(properties(title,sheetId,gridProperties(columnCount)))"})
        titles = [item["properties"]["title"] for item in metadata["sheets"]]
        if len(titles) != 2 or set(titles) != {TARGET, OTHER_TAB}:
            raise SheetsError("unexpected_sheet_tabs")
        self.target_grid = next(item["properties"] for item in metadata["sheets"]
                                if item["properties"]["title"] == TARGET)
        target, other = self.batch_values([(TARGET, "1:1"), (OTHER_TAB, "1:1")])
        if not target or not target[0] or not other or not other[0]:
            raise SheetsError("missing_sheet_headers")
        self.target_header, other_header = target[0], other[0]
        if any(self.target_header.count(header) != 1 for header in self.headers.values()):
            raise SheetsError("target_headers_mismatch")
        if other_header.count(self.other_header) != 1:
            raise SheetsError("other_headers_mismatch")

        target_columns = [
            self.target_header.index(self.headers[field])
            for field in ("instagram_url", "instagram_handle")
            if field in self.headers
        ]
        profile_columns = [(TARGET, idx) for idx in target_columns]
        profile_columns.append((OTHER_TAB, other_header.index(self.other_header)))
        profiles = self.batch_values([
            (title, f"{column(idx + 1)}2:{column(idx + 1)}") for title, idx in profile_columns
        ], render="FORMULA")
        target_profiles = set().union(*(self.parse_profiles(rows) for rows in profiles[:-1]))
        index = Identities(target_profiles | self.parse_profiles(profiles[-1]))

        target_identity = self.identity_columns(self.target_header, self.headers["name"],
                                                self.headers.get("company", DEFAULT_HEADERS["company"]))
        other_identity = self.identity_columns(other_header, OTHER_NAME, OTHER_COMPANY)
        extra = {}
        for title, headers, website, socials in (
            (TARGET, self.target_header, self.headers.get("website", DEFAULT_HEADERS["website"]),
             self.headers.get("other_links", DEFAULT_HEADERS["other_links"])),
            (OTHER_TAB, other_header, "Сайт компании", "Другие социальные сети"),
        ):
            fields = {
                "website": website,
                "source": self.headers["source_url"] if title == TARGET else "Примечания",
                "phone": self.headers.get("phone", "Телефон") if title == TARGET else "Телефон",
                "socials": socials, "telegram": "Telegram", "vk": "ВКонтакте",
                "max": "MAX", "whatsapp": "WhatsApp",
            }
            letters = {field: column(headers.index(heading) + 1)
                       for field, heading in fields.items() if heading in headers}
            extra.update({(title, field): (title, f"{letter}2:{letter}") for field, letter in letters.items()})
        ranges = [(TARGET, target_identity[0]), (OTHER_TAB, other_identity[0])]
        blocks = self.batch_values(ranges + list(extra.values()))
        columns = dict(zip(extra, blocks[2:]))
        index.target_count = 0
        for title, rows, (_, name_offset, company_offset) in zip(
            (TARGET, OTHER_TAB), blocks[:2], (target_identity, other_identity)
        ):
            def value(field, offset):
                cells = columns.get((title, field), [])
                return cells[offset][0] if offset < len(cells) and cells[offset] else None

            for offset, row in enumerate(rows):
                name = row[name_offset] if name_offset < len(row) else ""
                company = row[company_offset] if company_offset < len(row) else ""
                index.add(name, company, website=value("website", offset),
                          source_id=source_identity(value("source", offset)), phone=value("phone", offset),
                          socials=(value(field, offset) for field in ("socials", "telegram", "vk", "max", "whatsapp")))
                if title == TARGET and (name or company):
                    index.target_count += 1
        index.target_count = max(index.target_count, len(target_profiles))
        return target_profiles, index

    def record_rows(self, records):
        fields = {header: field for field, header in self.headers.items()}
        if any(record.get("city") for record in records):
            city_header = self.headers.get("city", "Город")
            if self.target_header.count(city_header) != 1:
                raise SheetsError("city_header_missing_or_ambiguous")
            fields[city_header] = "city"
        follower_header = self.headers.get("followers", DEFAULT_HEADERS["followers"])
        if follower_header in self.target_header:
            if self.target_header.count(follower_header) != 1 or self.target_header.index(follower_header) != 17:
                raise SheetsError("followers_column_mismatch")
            fields[follower_header] = "followers"
        elif any("followers" in record for record in records):
            raise SheetsError("followers_column_missing")
        rows = []
        for record in records:
            values = dict(record)
            if profile := record.get("instagram_url"):
                values["instagram_handle"] = "@" + profile.rstrip("/").rsplit("/", 1)[-1]
            if record.get("source_note"):
                values["source_url"] = record["source_note"]
            followers = values.get("followers")
            if type(followers) is not int or followers < 0:
                values["followers"] = ""
            rows.append([values.get(fields.get(header), "") for header in self.target_header])
        return rows

    def append_and_verify(self, records):
        rows = self.record_rows(records)
        last_column = column(len(self.target_header))
        sheet_id = self.target_grid.get("sheetId")
        grid_width = self.target_grid.get("gridProperties", {}).get("columnCount")
        if type(sheet_id) is not int or type(grid_width) is not int or grid_width < len(self.target_header):
            raise SheetsError("missing_target_grid_metadata")

        # values.append infers a logical table and can start in a later column.
        # appendCells uses the sheet ID and begins in column A after its last data.
        # Read the full grid width so data outside the mapped headers counts too.
        existing = self.values(TARGET, f"A1:{column(grid_width)}", render="FORMULA")
        start = len(existing) + 1
        if start < 2:
            raise SheetsError("missing_sheet_headers")
        end = start + len(rows) - 1
        cell_rows = []
        for row in rows:
            values = []
            for value in row:
                if value == "" or value is None:
                    values.append({})
                else:
                    field = "numberValue" if type(value) is int else "stringValue"
                    values.append({"userEnteredValue": {field: value}})
            cell_rows.append({"values": values})
        result = self.request(":batchUpdate", data={"requests": [{
            "appendCells": {"sheetId": sheet_id, "rows": cell_rows, "fields": "userEnteredValue"},
        }]})
        if result.get("replies") != [{}]:
            raise SheetsError("unexpected_append_response")
        saved = self.values(TARGET, f"A{start}:{last_column}{end}")
        if len(saved) != len(rows) or any(
            ["" if value is None else value for value in row]
            + [""] * (len(expected) - len(row)) != expected
            for row, expected in zip(saved, rows)
        ):
            raise SheetsError("readback_mismatch")
        return len(saved)
