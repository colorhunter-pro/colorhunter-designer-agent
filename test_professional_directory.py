import unittest

from identity import Identities
from professional_directory import overture_record
from instagram_agent import reviewed_candidate
from sheets import DEFAULT_HEADERS, DEFAULT_OTHER_INSTAGRAM_HEADER, Sheets


class ProfessionalDirectoryTests(unittest.TestCase):
    def test_company_and_source_are_sufficient(self):
        record = reviewed_candidate({
            "reviewed": True,
            "verification": "manual_external",
            "company": "Example Studio",
            "source_url": "https://studio.example/about",
        })
        self.assertEqual(record["name"], "Example Studio")
        self.assertNotIn("instagram_url", record)
        sheet = Sheets("test", "token", DEFAULT_HEADERS, DEFAULT_OTHER_INSTAGRAM_HEADER)
        sheet.target_header = [header for field, header in DEFAULT_HEADERS.items() if field != "followers"]
        sheet.target_header.extend(f"Optional column {i}" for i in range(len(sheet.target_header), 17))
        sheet.target_header.append(DEFAULT_HEADERS["followers"])
        row = dict(zip(sheet.target_header, sheet.record_rows([record])[0]))
        self.assertEqual(row["Instagram"], "")
        self.assertEqual(row["Примечания"], "https://studio.example/about")

    def test_public_place_without_links_is_a_record(self):
        record = overture_record({
            "name": "Example Interior Design Studio", "release": "2026-11-18.0",
            "place_id": "fea28f69-7afa-460c-b270-61ef74cd340c",
        })
        self.assertIn("GERS:", record["source_note"])
        self.assertNotIn("instagram_url", record)
        self.assertNotIn("website", record)
        existing = Identities()
        existing.add("Example Designer", "Example Interior Design Studio")
        self.assertEqual(existing.match(record), "duplicate_name")

    def test_shop_classification_does_not_create_directory_record(self):
        self.assertIsNone(overture_record({
            "name": "Interior Design Studio Furniture Store", "release": "2026-11-18.0",
            "place_id": "fea28f69-7afa-460c-b270-61ef74cd340c",
        }))
