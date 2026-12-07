import unittest
from unittest.mock import call, patch
from urllib.error import HTTPError

from collector import SourceError
from osm_source import ALTERNATE_ENDPOINT, ENDPOINT, discover_studios, request_overpass


class OverpassTests(unittest.TestCase):
    def test_retries_502_with_delays_then_uses_public_alternative(self):
        error = HTTPError(ENDPOINT, 502, "Bad Gateway", None, None)
        with patch("osm_source.read_url", side_effect=[error, error, '{"elements":[]}']) as request:
            with patch("osm_source.time.sleep") as wait:
                self.assertEqual(request_overpass("bounded query", ENDPOINT), '{"elements":[]}')
        self.assertEqual(wait.call_args_list, [call(2), call(5)])
        urls = [item.args[0] for item in request.call_args_list]
        self.assertEqual(urls[0], urls[1])
        self.assertEqual(urls[2], urls[0].replace(ENDPOINT, ALTERNATE_ENDPOINT))

    def test_stops_after_three_502_responses(self):
        error = HTTPError(ENDPOINT, 502, "Bad Gateway", None, None)
        with patch("osm_source.read_url", side_effect=error) as request:
            with patch("osm_source.time.sleep"):
                with self.assertRaisesRegex(SourceError, "^osm_http_502$"):
                    discover_studios()
        self.assertEqual(request.call_count, 3)

    def test_access_denials_and_rate_limits_do_not_trigger_fallback(self):
        for status in (403, 429):
            with self.subTest(status=status):
                error = HTTPError(ENDPOINT, status, "", None, None)
                with patch("osm_source.read_url", side_effect=error) as request:
                    with patch("osm_source.time.sleep") as wait:
                        with self.assertRaisesRegex(SourceError, f"^osm_http_{status}$"):
                            discover_studios()
                request.assert_called_once()
                wait.assert_not_called()


class NamedPracticeTests(unittest.TestCase):
    def test_requires_named_interior_design_practice(self):
        from osm_source import named_practice

        self.assertTrue(named_practice({"name": "Маяк — дизайн интерьеров", "office": "design"}))
        self.assertFalse(named_practice({"name": "Дизайн интерьеров", "office": "design"}))
        self.assertFalse(named_practice({"name": "Маяк — дизайн интерьеров", "shop": "furniture"}))
        self.assertFalse(named_practice({"name": "Маяк — архитектурное бюро", "office": "architect"}))
