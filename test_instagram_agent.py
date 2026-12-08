import io
import json
import unittest
from urllib.error import HTTPError
from contextlib import redirect_stdout
from unittest.mock import call, Mock, patch

import instagram_agent
from identity import Identities
from collector import Collector, SourceError
from sheets import DEFAULT_HEADERS, OTHER_TAB, Sheets, SheetsError, TARGET

PROFILE = "https://www.instagram.com/example_designer/"
OTHER_PROFILE = "https://www.instagram.com/example_other/"
SOURCE = "https://studio.example/about"
CANDIDATE = {
    "reviewed": True,
    "source_type": "studio",
    "name": "Example Designer",
    "source_url": SOURCE,
    "instagram_url": PROFILE,
}
RECORD = {
    "name": CANDIDATE["name"],
    "source_url": SOURCE,
    "instagram_url": PROFILE,
    "verified_at": "2026-01-01",
}
HEADERS = {
    "name": "Имя", "instagram_url": "Instagram", "source_url": "Источник",
    "verified_at": "Проверено", "phone": "Телефон",
}
PUBLIC_PAGE = f'<h1>Example Designer</h1><p>Interior designer</p><a href="{PROFILE}">Instagram</a>'


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.collector = Collector({"studio.example"})

    def test_confirms_name_and_unique_link(self):
        with patch.object(self.collector, "fetch", side_effect=["User-agent: *", PUBLIC_PAGE]):
            record = self.collector.verify(CANDIDATE)
        self.assertEqual(record["instagram_url"], PROFILE)
        self.assertRegex(record["verified_at"], r"^\d{4}-\d{2}-\d{2}$")

    def test_missing_robots_on_approved_host_is_cached_for_the_cycle(self):
        with patch.object(self.collector, "fetch", side_effect=[
            SourceError("source_http_404"), PUBLIC_PAGE, PUBLIC_PAGE
        ]) as fetch:
            self.assertEqual(self.collector.verify(CANDIDATE)["instagram_url"], PROFILE)
            self.assertEqual(self.collector.verify(CANDIDATE)["instagram_url"], PROFILE)
            self.assertEqual(fetch.call_count, 3)

    def test_robots_failures_other_than_404_stop_requests(self):
        for reason in ("source_http_403", "source_http_429", "source_http_503", "source_transport"):
            with self.subTest(reason=reason):
                collector = Collector({"studio.example"})
                with patch.object(collector, "fetch", side_effect=SourceError(reason)) as fetch:
                    with self.assertRaisesRegex(SourceError, reason):
                        collector.verify(CANDIDATE)
                    fetch.assert_called_once()

    def test_unapproved_host_never_requests_robots(self):
        with patch.object(self.collector, "fetch") as fetch:
            with self.assertRaisesRegex(SourceError, "source_not_approved"):
                self.collector.verify({**CANDIDATE, "source_url": "https://unapproved.example/"})
            fetch.assert_not_called()

    def test_professional_record_without_instagram(self):
        candidate = {key: value for key, value in CANDIDATE.items() if key != "instagram_url"}
        page = "<h1>Example Designer</h1><p>Interior designer</p>"
        with patch.object(self.collector, "fetch", side_effect=["User-agent: *", page]):
            self.assertNotIn("instagram_url", self.collector.verify(candidate))

    def test_uncorroborated_optional_profile_is_not_copied(self):
        page = "<h1>Example Designer</h1><p>Interior designer</p>"
        with patch.object(self.collector, "fetch", side_effect=["User-agent: *", page]):
            self.assertNotIn("instagram_url", self.collector.verify(CANDIDATE, optional_profile=True))

    def test_robots_wildcard_blocks_page(self):
        with patch.object(self.collector, "fetch", return_value="User-agent: *\nDisallow: /ab*$") as fetch:
            with self.assertRaisesRegex(SourceError, "robots_denied"):
                self.collector.verify(CANDIDATE)
        fetch.assert_called_once()

    def test_ambiguous_instagram_links_are_rejected(self):
        html = PUBLIC_PAGE + f'<a href="{OTHER_PROFILE}">Other profile</a>'
        with patch.object(self.collector, "fetch", side_effect=["User-agent: *", html]):
            with self.assertRaisesRegex(SourceError, "instagram_link_missing_or_ambiguous"):
                self.collector.verify(CANDIDATE)

    def test_blocked_host_is_suspended_for_rest_of_batch(self):
        with patch.object(self.collector, "fetch",
                          side_effect=["User-agent: *", SourceError("source_http_429")]) as fetch:
            with self.assertRaisesRegex(SourceError, "source_http_429"):
                self.collector.verify(CANDIDATE)
            with self.assertRaisesRegex(SourceError, "source_suspended"):
                self.collector.verify(CANDIDATE)
        self.assertEqual(fetch.call_count, 2)

    def test_unapproved_host_never_requested(self):
        with patch.object(self.collector, "fetch") as fetch:
            with self.assertRaisesRegex(SourceError, "source_not_approved"):
                self.collector.verify({**CANDIDATE, "source_url": "https://example.net/"})
        fetch.assert_not_called()


class SheetsTests(unittest.TestCase):
    def setUp(self):
        self.sheets = Sheets("test_workbook", "test_token", HEADERS, "IG")
        self.header = ["Имя", "Телефон", "Instagram", "Источник", "Проверено", "Компания / студия"]
        self.expected_row = ["Example Designer", "", PROFILE, SOURCE, "2026-01-01"]
        self.sheets.target_grid = {"sheetId": 123, "gridProperties": {"columnCount": 28}}
        self.existing_grid = [["header"], ["data"], [""] * 21 + ["separate notes column"]]

    def test_reads_both_tabs_and_deduplicates_old_formats(self):
        metadata = {"sheets": [{"properties": {"title": name}} for name in (TARGET, OTHER_TAB)]}
        def response(*values):
            return {"valueRanges": [{"values": rows} for rows in values]}
        with patch.object(self.sheets, "request", side_effect=[
            metadata,
            response([self.header], [["IG", "Имя и фамилия дизайнера", "Название компании или студии"]]),
            response([["@EXAMPLE_DESIGNER"], [PROFILE]],
                     [['=HYPERLINK("https://instagram.com/example_other";"Instagram")']]),
            response([], [], [], []),
        ]) as request:
            target, all_profiles = self.sheets.snapshot()
        self.assertEqual(target, {PROFILE})
        self.assertEqual(all_profiles.profiles, {PROFILE, OTHER_PROFILE})
        self.assertEqual(request.call_count, 4)
        request.assert_any_call("/values:batchGet", {
            "ranges": [f"'{TARGET}'!C2:C", f"'{OTHER_TAB}'!A2:A"], "valueRenderOption": "FORMULA",
        })

    def test_retries_explicit_quota_rejection(self):
        quota = HTTPError("https://sheets.googleapis.com", 429, "quota", {"Retry-After": "3"}, None)
        response = io.BytesIO(b'{"updates":{"updatedRows":1}}')
        with patch("sheets.opener.open", side_effect=[quota, response]) as request, \
                patch("sheets.time.sleep") as sleep:
            result = self.sheets.request("/values/example:append", data={"values": [["record"]]})
        self.assertEqual(result["updates"]["updatedRows"], 1)
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(3)

    def test_does_not_retry_ambiguous_server_error(self):
        failure = HTTPError("https://sheets.googleapis.com", 503, "failed", {}, None)
        with patch("sheets.opener.open", side_effect=failure) as request:
            with self.assertRaises(HTTPError):
                self.sheets.request("/values/example:append", data={"values": [["record"]]})
        request.assert_called_once()

    def test_unreadable_existing_link_fails_closed(self):
        with patch.object(self.sheets, "values", return_value=[["link label"]]):
            with self.assertRaisesRegex(SheetsError, "unrecognized_instagram_cell"):
                self.sheets.profiles(TARGET, 0)

    def test_append_and_readback_respect_target_and_header_order(self):
        self.sheets.target_header = self.header
        with patch.object(self.sheets, "request", return_value={"replies": [{}]}) as request:
            with patch.object(self.sheets, "values", side_effect=[self.existing_grid, [self.expected_row]]) as read:
                self.assertEqual(self.sheets.append_and_verify([RECORD]), 1)
        path, = request.call_args.args
        self.assertEqual(path, ":batchUpdate")
        append, = request.call_args.kwargs["data"]["requests"]
        self.assertEqual(append["appendCells"]["sheetId"], 123)
        expected = [{"userEnteredValue": {"stringValue": value}} if value else {}
                    for value in self.expected_row + [""]]
        self.assertEqual(append["appendCells"]["rows"], [{"values": expected}])
        self.assertEqual(read.call_args_list, [call(TARGET, "A1:AB", render="FORMULA"), call(TARGET, "A4:F4")])

    def test_readback_accepts_null_cells_and_missing_trailing_cells(self):
        self.sheets.target_header = self.header
        response = {"replies": [{}]}
        saved = self.expected_row.copy()
        saved[1] = None
        with patch.object(self.sheets, "request", return_value=response):
            with patch.object(self.sheets, "values", side_effect=[self.existing_grid, [saved]]):
                self.assertEqual(self.sheets.append_and_verify([RECORD]), 1)

    def test_readback_rejects_nonempty_value_in_blank_cell(self):
        self.sheets.target_header = self.header
        response = {"replies": [{}]}
        for value in (0, False, " "):
            with self.subTest(value=value):
                saved = self.expected_row.copy()
                saved[1] = value
                with patch.object(self.sheets, "request", return_value=response):
                    with patch.object(self.sheets, "values", side_effect=[self.existing_grid, [saved]]):
                        with self.assertRaisesRegex(SheetsError, "readback_mismatch"):
                            self.sheets.append_and_verify([RECORD])

    def test_production_header_mapping_writes_handle_url_source_and_date(self):
        sheets = Sheets("test_workbook", "test_token", DEFAULT_HEADERS, "Instagram")
        sheets.target_header = [
            "Имя и фамилия", "Компания / студия", "Email", "Телефон", "Telegram", "MAX",
            "WhatsApp", "ВКонтакте", "Instagram", "Другие соцсети", "Сайт", "Город",
            "Адрес", "Специализация", "Услуги", "Ссылка на профиль Instagram", "Портфолио",
            "Количество подписчиков Instagram", "Количество публикаций Instagram",
            "Стоимость услуг", "Опыт работы", "Дата проверки", "Примечания",
            "Совпадение с INMYROOM", "Приглашение отправлено", "Дата обращения",
            "Ответ дизайнера", "Статус сотрудничества",
        ]
        sheets.target_grid = self.sheets.target_grid
        expected = sheets.record_rows([{**RECORD, "followers": 123}])
        with patch.object(sheets, "request", return_value={"replies": [{}]}) as append:
            with patch.object(sheets, "values", side_effect=[self.existing_grid, expected]):
                self.assertEqual(sheets.append_and_verify([{**RECORD, "followers": 123}]), 1)
        cells = append.call_args.kwargs["data"]["requests"][0]["appendCells"]["rows"][0]["values"]
        row = [next(iter(cell.get("userEnteredValue", {}).values()), "") for cell in cells]
        self.assertEqual({i + 1: value for i, value in enumerate(row) if value}, {
            1: "Example Designer", 9: "@example_designer", 16: PROFILE,
            18: 123, 22: "2026-01-01", 23: SOURCE,
        })

    def test_snapshot_merges_target_url_and_handle_columns(self):
        mapping = {**HEADERS, "instagram_handle": "Instagram handle"}
        sheets = Sheets("test_workbook", "test_token", mapping, "IG")
        metadata = {"sheets": [{"properties": {"title": name}} for name in (TARGET, OTHER_TAB)]}
        with patch.object(sheets, "request", return_value=metadata):
            with patch.object(sheets, "batch_values", side_effect=[
                [[self.header + ["Instagram handle"]], [["IG", "Имя и фамилия дизайнера", "Название компании или студии"]]],
                [[[PROFILE]], [["@example_other"]], [["https://instagram.com/legacy_only/"]]],
                [[], []],
            ]):
                target, all_profiles = sheets.snapshot()
        self.assertEqual(target, {PROFILE, OTHER_PROFILE})
        self.assertEqual(all_profiles.profiles, {PROFILE, OTHER_PROFILE, "https://www.instagram.com/legacy_only/"})

    def test_readback_mismatch_is_unconfirmed(self):
        self.sheets.target_header = self.header
        response = {"replies": [{}]}
        with patch.object(self.sheets, "request", return_value=response):
            with patch.object(self.sheets, "values", side_effect=[self.existing_grid, [["wrong row"]]]):
                with self.assertRaisesRegex(SheetsError, "readback_mismatch"):
                    self.sheets.append_and_verify([RECORD])


class RunTests(unittest.TestCase):
    def execute(self, snapshots, batch, *, write=False, append_error=None):
        collector = Mock(allowed_hosts={"studio.example"}, requests={})
        collector.verify.side_effect = lambda candidate, **options: {
            **RECORD, **candidate, "city": "Москва", "_geography": "RU", "specialization": "Дизайн интерьеров",
        }
        sheets = Mock()
        sheets.snapshot.side_effect = [(target, Identities(existing)) for target, existing in snapshots]
        sheets.append_and_verify.side_effect = append_error or (lambda rows: len(rows))
        output = io.StringIO()
        with patch.object(instagram_agent, "Sheets", return_value=sheets):
            with patch.object(instagram_agent, "reviewed_batch", return_value=(batch, collector, {})) as feed:
                with patch("sys.argv", ["instagram_agent.py"] + (["--write"] if write else [])):
                    with redirect_stdout(output):
                        exit_code = instagram_agent.main()
        return json.loads(output.getvalue()), exit_code, sheets, feed

    def test_dry_run_deduplicates_against_other_tab_and_batch(self):
        other = {**CANDIDATE, "instagram_url": OTHER_PROFILE}
        report, code, sheets, _ = self.execute([(set(), {OTHER_PROFILE})], [other, CANDIDATE, CANDIDATE])
        self.assertEqual((report["duplicate"], report["verified"], report["inserted"], code), (2, 1, 0, 0))
        sheets.append_and_verify.assert_not_called()

    def test_collects_after_first_milestone(self):
        profiles = set(range(instagram_agent.FIRST_MILESTONE))
        report, _, sheets, feed = self.execute([(profiles, profiles)] * 2, [CANDIDATE], write=True)
        self.assertTrue(report["first_milestone_reached"])
        self.assertEqual(report["inserted"], 1)
        self.assertEqual(report["target_after_confirmed"], instagram_agent.FIRST_MILESTONE + 1)
        feed.assert_called_once()
        sheets.append_and_verify.assert_called_once()

    def test_batch_crosses_first_milestone(self):
        profiles = set(range(instagram_agent.FIRST_MILESTONE - 1))
        other = {**CANDIDATE, "name": "Another Designer", "instagram_url": OTHER_PROFILE}
        report, _, sheets, _ = self.execute([(profiles, profiles)] * 2, [CANDIDATE, other], write=True)
        self.assertTrue(report["first_milestone_reached"])
        self.assertEqual(report["inserted"], 2)
        self.assertEqual(len(sheets.append_and_verify.call_args.args[0]), 2)

    def test_hourly_norm_does_not_limit_insertions(self):
        batch = [{**CANDIDATE, "name": f"Designer {i}", "instagram_url": f"https://instagram.com/example_{i}"}
                 for i in range(125)]
        report, _, sheets, _ = self.execute([(set(), set())] * 4, batch, write=True)
        self.assertEqual(report["inserted"], 125, report)
        self.assertTrue(report["hourly_target_met"])
        self.assertEqual(report["hourly_shortfall"], 0)
        self.assertEqual(report["unprocessed"], 0)
        sizes = [len(item.args[0]) for item in sheets.append_and_verify.call_args_list]
        self.assertEqual(sizes, [50, 50, 25])
        self.assertLessEqual(max(sizes), instagram_agent.WRITE_BATCH_SIZE)

    def test_rechecks_both_tabs_before_write(self):
        report, _, sheets, _ = self.execute([(set(), set()), (set(), {PROFILE})], [CANDIDATE], write=True)
        self.assertEqual(report["duplicate_before_write"], 1)
        self.assertEqual(report["inserted"], 0)
        sheets.append_and_verify.assert_not_called()

    def test_failed_readback_does_not_claim_inserts_or_retry(self):
        report, code, sheets, _ = self.execute(
            [(set(), set())] * 2, [CANDIDATE], write=True,
            append_error=SheetsError("readback_mismatch"),
        )
        self.assertEqual(code, 1)
        self.assertIsNone(report["inserted"])
        self.assertEqual(report["write_status"], "unconfirmed")
        self.assertEqual(report["error"], "readback_mismatch")
        self.assertEqual(sheets.append_and_verify.call_count, 1)
        self.assertNotIn(PROFILE, json.dumps(report))



class IndependentSourcesTests(unittest.TestCase):
    def test_private_queue_imports_only_approved_profiles_without_discovery(self):
        names = [f"Дизайнер {number}" for number in range(52)]
        rows = [instagram_agent.REVIEW_QUEUE_HEADERS + ["Страна", "Город или регион", "Специализация"],
                ["На проверке"]]
        for number, name in enumerate(names):
            rows.append(["Подтверждена", name, "", f"https://www.instagram.com/test{number}/",
                         SOURCE, "2026-01-01", "studio", "", "Личная ссылка на странице автора",
                         "Россия", "Москва", "Дизайн интерьеров"])
        sheets, queue = Mock(), Mock()
        sheets.snapshot.side_effect = [(set(), Identities()) for _ in range(11)]
        sheets.append_and_verify.side_effect = len
        queue.values.return_value = rows
        report = {"source_errors": instagram_agent.Counter(), "identity_checks": instagram_agent.Counter(),
                  "verified": 0, "inserted": 0, "duplicate": 0, "invalid": 0}
        environ = {"SPREADSHEET_ID": "production", "INSTAGRAM_STATE_SPREADSHEET_ID": "private",
                   "INSTAGRAM_IMPORT_REVIEW_QUEUE": "true", "INSTAGRAM_ENABLE_TAVILY": "true"}
        with patch.object(instagram_agent, "Sheets", side_effect=[sheets, queue]), \
                patch.object(instagram_agent, "reviewed_batch") as discovery, \
                patch.object(Collector, "fetch") as fetch:
            instagram_agent.run(environ, True, report)
        discovery.assert_not_called()
        fetch.assert_not_called()
        self.assertEqual(report["inserted"], 52, report)
        self.assertEqual(sheets.append_and_verify.call_count, 2)
        self.assertEqual(report["unprocessed"], 0)

    def test_tavily_title_without_name_requires_structured_person_evidence(self):
        sheets = Mock()
        sheets.snapshot.return_value = (set(), Identities())
        report = {"source_errors": instagram_agent.Counter(), "identity_checks": instagram_agent.Counter(),
                  "verified": 0, "inserted": 0}
        candidates = [{"source_url": SOURCE}, {"source_url": "https://studio.example/team"}]

        def discovery(environ, hosts, metrics):
            metrics["result_statuses"] = ["queued_structured_person", "queued_structured_person"]
            return candidates

        person = {"@type": "Person", "name": RECORD["name"], "jobTitle": "Interior designer", "sameAs": PROFILE,
                  "address": {"addressCountry": "RU", "addressLocality": "Москва"}}
        structured_page = PUBLIC_PAGE + f'<script type="application/ld+json">{json.dumps(person)}</script>'
        with patch.object(instagram_agent, "Sheets", return_value=sheets), \
                patch.object(instagram_agent, "discover_portfolios", side_effect=discovery), \
                patch.object(Collector, "fetch", side_effect=["User-agent: *", structured_page, PUBLIC_PAGE]):
            instagram_agent.run({"INSTAGRAM_ENABLE_TAVILY": "true", "INSTAGRAM_ALLOWED_HOSTS": "studio.example"},
                                False, report)
        self.assertEqual(report["tavily"]["result_statuses"], ["verified", "person_not_confirmed"])
        self.assertEqual(report["verified"], 1)
        sheets.append_and_verify.assert_not_called()

    def test_empty_allowlist_keeps_independent_sources_and_reviewed_queue(self):
        manual = {**CANDIDATE, "verification": "manual_external", "verified_at": "2026-01-01"}
        environ = {
            "INSTAGRAM_ENABLE_WIKIDATA": "true", "INSTAGRAM_ENABLE_OSM": "true",
            "INSTAGRAM_REVIEWED_BATCH": json.dumps([CANDIDATE, manual]),
        }
        from collections import Counter
        report = {"source_errors": Counter(), "identity_checks": Counter(), "duplicate": 0, "invalid": 0}
        with patch.object(instagram_agent, "discover", return_value=([], {"bindings": 1})) as wikidata:
            with patch.object(instagram_agent, "discover_studios", return_value=([], {"studio_leads": 2})) as osm:
                batch, collector, _ = instagram_agent.reviewed_batch(environ, report)
        with patch.object(collector, "fetch") as fetch:
            records = instagram_agent.select(batch, collector, Identities(), 50, report)
        wikidata.assert_called_once_with(set(), public_directory=True)
        osm.assert_called_once_with(include_candidates=True, public_directory=True)
        fetch.assert_not_called()
        self.assertEqual(records, [RECORD])
        self.assertEqual(report["unapproved_domain_skipped"], 1)

    def test_tavily_searches_without_an_approved_domain_but_fetches_no_sites(self):
        candidate = {"source_url": SOURCE, "name": RECORD["name"]}
        sheets = Mock()
        sheets.snapshot.return_value = (set(), Identities())
        report = {"source_errors": instagram_agent.Counter(), "identity_checks": instagram_agent.Counter(),
                  "verified": 0, "inserted": 0}
        with patch.object(instagram_agent, "Sheets", return_value=sheets):
            with patch.object(instagram_agent, "discover_portfolios", return_value=[candidate]) as search:
                with patch.object(Collector, "fetch") as fetch:
                    instagram_agent.run({"INSTAGRAM_ENABLE_TAVILY": "true"}, True, report)
        self.assertEqual(search.call_args.args[1], set())
        fetch.assert_not_called()
        sheets.append_and_verify.assert_not_called()
        self.assertEqual(report["tavily"]["unapproved_domain_skipped"], 1)

    def test_contacts_are_enriched_from_unambiguous_evidence(self):
        enriched = instagram_agent.enrich_contacts({
            **RECORD, "_contact_links": ["mailto:studio%40example.com", "tel:+1-234-567-8901",
                                        "tel:+1-234-567-8902"],
        })
        self.assertEqual(enriched, {**RECORD, "email": "studio@example.com"})

    def test_only_manually_verified_integer_follower_counts_are_accepted(self):
        manual = {**CANDIDATE, "verification": "manual_external", "verified_at": "2026-01-01"}
        for count in (True, "unknown", -1, None):
            self.assertNotIn("followers", instagram_agent.reviewed_candidate({**manual, "followers": count}))
        self.assertEqual(instagram_agent.reviewed_candidate({**manual, "followers": 0})["followers"], 0)


class ScheduledProviderPolicyTests(unittest.TestCase):
    def test_schedule_ignores_tavily_switch(self):
        with patch.object(instagram_agent, "discover_portfolios") as tavily:
            _, _, automatic = instagram_agent.reviewed_batch({
                "GITHUB_EVENT_NAME": "schedule",
                "INSTAGRAM_ENABLE_TAVILY": "true",
            })
        tavily.assert_not_called()
        self.assertNotIn("tavily", automatic)

class ContinuousCollectionTests(unittest.TestCase):
    def test_second_empty_cycle_expands_after_a_source_failure(self):
        sheets = Mock()
        index = Identities()
        index.target_count = 50_001
        sheets.snapshot.return_value = (set(), index)
        state = Mock()
        state.entries = {}
        state.put.side_effect = state.entries.__setitem__

        def regions(environ, state, report, **kwargs):
            report["overture"] = {"discovery_status": "page_budget_reached"}

        def policy(state, report, **kwargs):
            report["official_site_policy"] = {"pending_after": 33}

        def summary():
            return {"source_errors": instagram_agent.Counter(), "identity_checks": instagram_agent.Counter(),
                    "inserted": 0, "verified": 0, "duplicate": 0}

        environ = {
            "SPREADSHEET_ID": "primary", "INSTAGRAM_STATE_SPREADSHEET_ID": "private",
            "INSTAGRAM_ENABLE_OFFICIAL_POLICY": "true", "INSTAGRAM_ENABLE_OPEN_CHANNELS": "true",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
        }
        with patch.object(instagram_agent, "Sheets", return_value=sheets), \
                patch.object(instagram_agent, "Checkpoint", return_value=state), \
                patch.object(instagram_agent, "collect_open_channels", side_effect=SourceError("network")), \
                patch.object(instagram_agent, "collect_regions", side_effect=regions) as region_run, \
                patch.object(instagram_agent, "collect_policy_sites", side_effect=policy) as audit:
            first, second = summary(), summary()
            instagram_agent.run({**environ, "GITHUB_RUN_ID": "1"}, True, first)
            instagram_agent.run({**environ, "GITHUB_RUN_ID": "2"}, True, second)
        self.assertTrue(second["first_milestone_reached"])
        self.assertEqual(first["cycles_without_confirmed_rows"], 1)
        self.assertEqual(second["cycles_without_confirmed_rows"], 2)
        self.assertEqual(second["stalled_collection"]["expansion"], "run")
        self.assertEqual(second["stalled_collection"]["source_errors"], {"open_channels:network": 1})
        self.assertTrue(region_run.call_args.kwargs["expanded"])
        self.assertTrue(audit.call_args.kwargs["expanded"])
