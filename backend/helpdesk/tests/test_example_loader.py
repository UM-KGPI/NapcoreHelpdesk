"""An example file is read from the app's own checkouts, SOURCE_CHECKOUT_DIR/<repository name>."""

from __future__ import annotations

import tempfile
from pathlib import Path

from django.test import SimpleTestCase, override_settings

from helpdesk.services.example_retrieval import _load_example_file_content, _locate_example_file
from helpdesk.services.repository_urls import canonical_repository_url
from helpdesk.services.source_refresh import configured_sources


class ExampleLoaderTests(SimpleTestCase):
    def test_a_file_is_found_under_the_checkout_of_each_repository(self):
        for source in configured_sources():
            with self.subTest(repository=source.name), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp) / source.name / "examples" / "sub"
                folder.mkdir(parents=True)
                (folder / "one.xml").write_text(f"<{source.name.replace('-', '')}/>")
                with override_settings(SOURCE_CHECKOUT_DIR=tmp):
                    self.assertEqual(_load_example_file_content("examples/sub/one.xml"), f"<{source.name.replace('-', '')}/>")

    def test_a_file_moved_within_examples_is_found_by_its_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "SIRI" / "examples" / "deep" / "er"
            folder.mkdir(parents=True)
            (folder / "two.xml").write_text("<two/>")
            with override_settings(SOURCE_CHECKOUT_DIR=tmp):
                self.assertEqual(_load_example_file_content("examples/two.xml"), "<two/>")

    def test_a_missing_file_gives_an_empty_string(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "NeTEx" / "examples").mkdir(parents=True)
            with override_settings(SOURCE_CHECKOUT_DIR=tmp):
                self.assertEqual(_load_example_file_content("examples/none.xml"), "")
                self.assertEqual(_load_example_file_content(""), "")

    def test_nothing_is_read_outside_the_checkout_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(SOURCE_CHECKOUT_DIR=str(Path(tmp) / "absent")):
                self.assertEqual(_load_example_file_content("examples/ActualServiceDimensions.xml"), "")


class ExampleRepositoryTests(SimpleTestCase):
    def test_the_repository_is_the_one_whose_checkout_holds_the_file(self):
        for source in configured_sources():
            with self.subTest(repository=source.name), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp) / source.name / "examples"
                folder.mkdir(parents=True)
                (folder / "one.xml").write_text("<one/>")
                with override_settings(SOURCE_CHECKOUT_DIR=tmp):
                    self.assertEqual(
                        _locate_example_file("examples/one.xml"), ("<one/>", canonical_repository_url(source.url))
                    )
