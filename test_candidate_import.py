import unittest

from candidate_import import parse_candidates
from collector import SourceError
from instagram_agent import reviewed_candidate


class ImportTests(unittest.TestCase):
    def test_csv_and_json_have_the_same_review_semantics(self):
        csv = ('\ufeffreviewed,name,source_url,verification,country,city,region,specialization\r\n'
               'TRUE,"Анна Пример",https://example.org/profile,manual_external,RU,Пенза,'
               'Пензенская область,Дизайн интерьеров\r\n')
        rows = parse_candidates(csv, "csv")
        candidate = reviewed_candidate(rows[0])
        self.assertEqual(candidate["city"], "Пенза")
        self.assertIn("Регион: Пензенская область", candidate["source_note"])
        self.assertIsNone(reviewed_candidate({**rows[0], "reviewed": "true"}))

    def test_malformed_csv_is_rejected(self):
        for text in (
            "reviewed,source_url,source_url\ntrue,https://example.org,https://example.org",
            "reviewed,source_url\ntrue",
            "reviewed,source_url\ntrue,https://example.org,unexpected",
        ):
            with self.subTest(text=text), self.assertRaises(SourceError):
                parse_candidates(text, "csv")
