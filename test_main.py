import unittest
from main import normalize_profile, validate

class ValidationTests(unittest.TestCase):
    def test_normalization(self):
        self.assertEqual(normalize_profile("https://instagram.com/Example/?x=1"), "https://www.instagram.com/example/")
    def test_invalid(self):
        for url in ["https://example.com/name", "https://instagram.com/p/123", None]:
            self.assertIsNone(normalize_profile(url))
    def test_duplicates(self):
        row = {"name": "Synthetic example", "instagram_url": "https://instagram.com/example/", "source_url": "https://example.com"}
        accepted, counts = validate([row, row])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(counts["duplicate"], 1)
        self.assertEqual(validate([row], [row["instagram_url"]])[1]["duplicate"], 1)
    def test_missing_fields(self):
        self.assertEqual(validate([{}, None])[1]["invalid"], 2)

if __name__ == "__main__":
    unittest.main()
