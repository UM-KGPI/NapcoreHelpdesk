"""The nightly DATEX II change check (services/datex_check.py): mocked HTTP, no network."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from helpdesk.models import IndexRunMetric
from helpdesk.services import datex, datex_check
from helpdesk.services.datex_check import CheckError, Response
from helpdesk.services.source_refresh import SourceRefreshError
from helpdesk.tasks import refresh_source_indexes

RUN_CHECK = datex_check.run_check  # kept, because some tests replace datex_check.run_check
MODEL_HEADERS = {"etag": '"0x1"', "last-modified": "Tue, 10 Mar 2026 13:24:30 GMT", "content-length": "100"}
PAGE_A = f"{datex.PORTAL}/v3.7/user-guide/a/"
PAGE_B = f"{datex.PORTAL}/v3.7/user-guide/b/"
BODY = "<article class=\"md-content__inner md-typeset\"><h1>Title</h1><p>{}</p></article>"
SENTENCE = "A documentation page needs more than eighty characters of text to be kept as a snapshot. "


def sitemap(pages: dict[str, str]) -> bytes:
    rows = "".join(f"<url><loc>{url}</loc><lastmod>{mod}</lastmod></url>" for url, mod in pages.items())
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{rows}</urlset>'.encode()


def portal_url(page: str) -> str:
    return page.replace("/v3.7", "")


def page_html(word: str) -> bytes:
    return BODY.format(SENTENCE + word).encode()


class FakePortal:
    """Answers the check's requests from a dict; records what was asked."""

    def __init__(self, **overrides):
        self.model = dict(MODEL_HEADERS)
        self.pages = {portal_url(PAGE_A): "2026-03-10", portal_url(PAGE_B): "2026-03-10"}
        self.page_html = {PAGE_A: page_html("alpha"), PAGE_B: page_html("beta")}
        self.releases = {"3.8": 404, "4.0": 404}
        self.error: str | None = None
        self.calls: list[tuple[str, str]] = []
        self.__dict__.update(overrides)

    def __call__(self, url: str, method: str = "GET") -> Response:
        self.calls.append((method, url))
        if self.error:
            raise CheckError(f"{method} {url}: {self.error}")
        if url == datex.MODEL_FILE_URL:
            return Response(200, self.model)
        if url == datex.SITEMAP_URL:
            return Response(200, {}, sitemap(self.pages))
        for version, status in self.releases.items():
            if url == f"{datex.PORTAL}/v{version}/sitemap.xml":
                return Response(status, {})
        if url in self.page_html:
            return Response(200, {}, self.page_html[url])
        return Response(404, {})


class CheckCase(SimpleTestCase):
    """A temporary baseline and snapshots that match FakePortal's defaults."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.pages_dir = root / "pages"
        self.pages_dir.mkdir()
        for url, word in ((PAGE_A, "alpha"), (PAGE_B, "beta")):
            title, text = datex.page_text(page_html(word).decode())
            (self.pages_dir / f"{datex.page_name(url)}.md").write_text(datex.snapshot_text(url, title, text), encoding="utf-8")
        self.baseline_path = root / "upstream-v3.7.json"
        self.baseline_path.write_text(
            json.dumps(
                {
                    "version": "3.7",
                    "model": {"etag": '"0x1"', "last_modified": MODEL_HEADERS["last-modified"], "content_length": 100},
                    "pages": {PAGE_A: "2026-03-10", PAGE_B: "2026-03-10"},
                }
            ),
            encoding="utf-8",
        )

    def check(self, portal: FakePortal):
        with patch.object(datex_check, "_request", portal), patch.object(datex_check, "PAGE_PAUSE_SECONDS", 0):
            return RUN_CHECK(self.baseline_path, self.pages_dir)


class RunCheckTests(CheckCase):
    def test_unchanged_costs_a_head_a_sitemap_and_two_release_heads(self):
        portal = FakePortal()
        result = self.check(portal)
        self.assertEqual(result.status, "unchanged")
        self.assertEqual(result.pages_total, 2)
        self.assertEqual(
            portal.calls,
            [
                ("HEAD", datex.MODEL_FILE_URL),
                ("GET", datex.SITEMAP_URL),
                ("HEAD", f"{datex.PORTAL}/v3.8/sitemap.xml"),
                ("HEAD", f"{datex.PORTAL}/v4.0/sitemap.xml"),
            ],
        )

    def test_model_changed_when_the_etag_differs(self):
        result = self.check(FakePortal(model={**MODEL_HEADERS, "etag": '"0x2"'}))
        self.assertEqual((result.status, result.model_changed), ("changed", ["etag"]))
        self.assertIn("model file changed (etag)", result.summary())

    def test_model_changed_when_the_size_or_date_differ(self):
        result = self.check(FakePortal(model={**MODEL_HEADERS, "content-length": "101", "last-modified": "Wed, 11 Mar 2026 00:00:00 GMT"}))
        self.assertEqual(result.model_changed, ["last_modified", "content_length"])

    def test_pages_added_and_removed(self):
        added = f"{datex.PORTAL}/v3.7/user-guide/new/"
        portal = FakePortal(pages={portal_url(PAGE_A): "2026-03-10", portal_url(added): "2026-03-10"})
        result = self.check(portal)
        self.assertEqual(result.status, "changed")
        self.assertEqual((result.pages_added, result.pages_removed), ([added], [PAGE_B]))
        # A new page is only reported; nothing is fetched for it.
        self.assertNotIn(("GET", added), portal.calls)

    def test_a_new_date_with_the_same_text_is_not_a_change(self):
        portal = FakePortal(pages={portal_url(PAGE_A): "2026-11-01", portal_url(PAGE_B): "2026-11-01"})
        result = self.check(portal)
        self.assertEqual(result.status, "unchanged")
        self.assertEqual(result.pages_changed, [])
        self.assertIn(("GET", PAGE_A), portal.calls)

    def test_a_new_date_with_a_different_text_is_a_change(self):
        portal = FakePortal(
            pages={portal_url(PAGE_A): "2026-11-01", portal_url(PAGE_B): "2026-03-10"}, page_html={PAGE_A: page_html("changed"), PAGE_B: b""}
        )
        result = self.check(portal)
        self.assertEqual((result.status, result.pages_changed), ("changed", [PAGE_A]))
        self.assertNotIn(("GET", PAGE_B), portal.calls)  # its date did not move

    def test_a_site_wide_rebuild_fetches_a_limited_number_of_pages(self):
        pages = {portal_url(f"{datex.PORTAL}/v3.7/p{i}/"): "2026-11-01" for i in range(40)}
        known = {f"{datex.PORTAL}/v3.7/p{i}/": "2026-03-10" for i in range(40)}
        baseline = json.loads(self.baseline_path.read_text())
        baseline["pages"] = known
        self.baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
        portal = FakePortal(pages=pages, page_html={url: page_html("x") for url in known})
        result = self.check(portal)
        fetched = [call for call in portal.calls if call[1].startswith(f"{datex.PORTAL}/v3.7/p")]
        self.assertEqual(len(fetched), datex_check.MAX_PAGE_FETCHES)
        self.assertEqual(result.pages_not_compared, 40 - datex_check.MAX_PAGE_FETCHES)
        self.assertEqual(result.status, "changed")

    def test_new_release_found(self):
        result = self.check(FakePortal(releases={"3.8": 200, "4.0": 404}))
        self.assertEqual((result.status, result.new_releases), ("changed", ["3.8"]))
        self.assertIn("new release v3.8", result.summary())

    def test_next_versions_follow_the_pinned_version(self):
        self.assertEqual(datex_check.next_versions("3.7"), ["3.8", "4.0"])
        self.assertEqual(datex_check.next_versions("4.2"), ["4.3", "5.0"])

    def test_network_error_is_a_failed_result_not_an_exception(self):
        result = self.check(FakePortal(error="timed out"))
        self.assertEqual(result.status, "failed")
        self.assertIn("timed out", result.summary())

    def test_unexpected_http_status_fails_the_check(self):
        portal = FakePortal()
        portal.releases = {"3.8": 500, "4.0": 404}
        result = self.check(portal)
        self.assertEqual(result.status, "failed")
        self.assertIn("HTTP 500", result.error)

    def test_missing_baseline_fails_the_check(self):
        self.baseline_path.unlink()
        result = self.check(FakePortal())
        self.assertEqual(result.status, "failed")
        self.assertIn("baseline", result.error)

    def test_the_sitemap_parser_gives_the_urls_the_indexer_uses(self):
        body = sitemap({f"{datex.PORTAL}/downloads/x/": "d", f"{datex.PORTAL}/user-guide/a/": "2026-03-10"})
        self.assertEqual(datex_check.parse_sitemap(body), {PAGE_A: "2026-03-10"})
        self.assertEqual(datex.sitemap_pages(body), [PAGE_A])

    def test_the_stored_baseline_matches_the_stored_pages(self):
        baseline = datex_check.read_baseline()
        stored = {datex.read_snapshot(p).url for p in datex.PAGES_DIR.glob("*.md")}
        self.assertEqual(baseline["version"], datex.VERSION)
        self.assertTrue(stored <= set(baseline["pages"]))


class RecordTests(CheckCase, TestCase):
    def test_every_check_is_one_index_run_row(self):
        portal = FakePortal(releases={"3.8": 200, "4.0": 404})
        with patch.object(datex_check, "run_check", lambda: self.check(portal)):
            datex_check.check_and_record()
        run = IndexRunMetric.objects.get()
        self.assertEqual((run.repository_url, run.profile, run.mode, run.status), (datex.PORTAL, "datex", "check", "changed"))
        self.assertEqual(run.scanned_files, 2)
        self.assertIn("new release v3.8", run.error_message)
        latest = datex_check.latest_check()
        self.assertEqual((latest["result"], latest["version"]), ("changed", "3.7"))

    def test_a_failed_check_is_recorded_not_raised(self):
        with patch.object(datex_check, "run_check", lambda: self.check(FakePortal(error="boom"))):
            datex_check.check_and_record()
        self.assertEqual(IndexRunMetric.objects.get().status, "failed")

    def test_latest_check_before_any_run(self):
        self.assertEqual(datex_check.latest_check()["lastCheckedAt"], None)

    def test_command_prints_the_result_and_stores_nothing(self):
        out = StringIO()
        with patch.object(datex_check, "run_check", lambda: self.check(FakePortal())):
            call_command("check_datex", stdout=out)
        self.assertIn("DATEX II v3.7: unchanged", out.getvalue())
        self.assertEqual(IndexRunMetric.objects.count(), 0)

    def test_command_fails_only_when_the_check_failed(self):
        with patch.object(datex_check, "run_check", lambda: self.check(FakePortal(model={**MODEL_HEADERS, "etag": '"x"'}))):
            call_command("check_datex", stdout=StringIO())  # changed is not a failure
        with patch.object(datex_check, "run_check", lambda: self.check(FakePortal(error="down"))):
            with self.assertRaises(CommandError):
                call_command("check_datex", "--record", stdout=StringIO())
        self.assertEqual(IndexRunMetric.objects.get().status, "failed")


class NightlyTaskTests(TestCase):
    OK = {"status": "ok", "results": {"NeTEx": {"status": "ok"}}}

    def test_a_failed_datex_check_does_not_fail_the_git_sources(self):
        with (
            patch("helpdesk.tasks.refresh_all_sources", return_value=self.OK),
            patch.object(datex_check, "_request", FakePortal(error="no route")),
            patch.object(datex_check, "BASELINE_PATH", Path("/nonexistent/upstream.json")),
            patch("helpdesk.tasks._refresh_concept_vectors"),
        ):
            self.assertEqual(refresh_source_indexes(), self.OK)
        self.assertEqual(IndexRunMetric.objects.get().status, "failed")

    def test_an_error_in_the_check_itself_is_swallowed(self):
        with (
            patch("helpdesk.tasks.refresh_all_sources", return_value=self.OK),
            patch("helpdesk.tasks.check_and_record", side_effect=RuntimeError("bug")),
            patch("helpdesk.tasks._refresh_concept_vectors"),
        ):
            self.assertEqual(refresh_source_indexes(), self.OK)

    def test_the_check_runs_after_the_git_sources_and_a_change_is_not_a_failure(self):
        order = []
        changed = datex_check.CheckResult(status="changed", new_releases=["3.8"])
        with (
            patch("helpdesk.tasks.refresh_all_sources", side_effect=lambda: order.append("git") or self.OK),
            patch("helpdesk.tasks.check_and_record", side_effect=lambda: order.append("datex") or changed),
            patch("helpdesk.tasks._refresh_concept_vectors"),
        ):
            self.assertEqual(refresh_source_indexes(), self.OK)
        self.assertEqual(order, ["git", "datex"])

    def test_a_git_failure_still_fails_the_task_and_the_check_is_still_recorded(self):
        failed = {"status": "failed", "results": {"SIRI": {"status": "failed", "error": "git clone failed: x"}}}
        with (
            patch("helpdesk.tasks.refresh_all_sources", return_value=failed),
            patch("helpdesk.tasks.check_and_record") as check,
            patch("helpdesk.tasks._refresh_concept_vectors"),
        ):
            with self.assertRaisesMessage(SourceRefreshError, "git clone failed: x"):
                refresh_source_indexes()
        check.assert_called_once()

    @override_settings(DATEX_CHECK_ENABLED=False)
    def test_the_check_can_be_switched_off(self):
        with (
            patch("helpdesk.tasks.refresh_all_sources", return_value=self.OK),
            patch("helpdesk.tasks.check_and_record") as check,
            patch("helpdesk.tasks._refresh_concept_vectors"),
        ):
            refresh_source_indexes()
        check.assert_not_called()
