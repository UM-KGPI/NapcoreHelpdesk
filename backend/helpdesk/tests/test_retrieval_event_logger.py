"""A chunk with None in a text field must not fail the answer: telemetry writes "" / 0.0 instead."""

from __future__ import annotations

from unittest.mock import patch

from django.test import SimpleTestCase

from helpdesk.services.example_retrieval import format_examples_as_chunks
from helpdesk.services.retrieval_event_logger import log_retrieval_events


class NullFieldTests(SimpleTestCase):
    def test_none_fields_are_written_as_empty(self):
        chunk = {
            "retrievalEventId": "re-1",
            "repositoryUrl": None,
            "commitSha": None,
            "sourcePath": None,
            "chunkId": None,
            "score": None,
        }
        with patch("helpdesk.services.retrieval_event_logger.RetrievalEvent.objects.update_or_create") as write:
            ids = log_retrieval_events(question_event=object(), chunks=[chunk])
        self.assertEqual(ids, ["re-1"])
        defaults = write.call_args.kwargs["defaults"]
        for field in ("repository_url", "commit_sha", "source_path", "chunk_id"):
            self.assertEqual(defaults[field], "")
        self.assertEqual(defaults["score"], 0.0)

    def test_values_are_kept(self):
        chunk = {"retrievalEventId": "re-2", "commitSha": "abc", "sourcePath": "a.xml", "score": 0.5}
        with patch("helpdesk.services.retrieval_event_logger.RetrievalEvent.objects.update_or_create") as write:
            log_retrieval_events(question_event=object(), chunks=[chunk])
        defaults = write.call_args.kwargs["defaults"]
        self.assertEqual((defaults["commit_sha"], defaults["source_path"], defaults["score"]), ("abc", "a.xml", 0.5))


class ExampleChunkCommitTests(SimpleTestCase):
    EXAMPLE = {"iri": "https://x/example/1", "file_path": "examples/a.xml", "concept": "https://x#Thing"}

    def test_commit_is_carried_when_known(self):
        with patch("helpdesk.services.example_retrieval._locate_example_file", return_value=("", "")):
            chunk = format_examples_as_chunks([self.EXAMPLE], commit_sha="c" * 40)[0]
        self.assertEqual(chunk["commit_sha"], "c" * 40)

    def test_commit_is_empty_not_missing_when_unknown(self):
        with patch("helpdesk.services.example_retrieval._locate_example_file", return_value=("", "")):
            chunk = format_examples_as_chunks([self.EXAMPLE])[0]
        self.assertEqual(chunk["commit_sha"], "")


class ExampleChunkRepositoryTests(SimpleTestCase):
    EXAMPLE = {"iri": "https://x/example/1", "file_path": "examples/a.xml", "concept": "https://x#Thing"}

    def test_repository_is_the_checkout_that_holds_the_file(self):
        siri = "https://github.com/TransmodelEcosystem/SIRI"
        with patch("helpdesk.services.example_retrieval._locate_example_file", return_value=("<a/>", siri)):
            chunk = format_examples_as_chunks([self.EXAMPLE])[0]
        self.assertEqual(chunk["repository_url"], siri)

    def test_repository_stays_the_old_default_when_no_checkout_holds_the_file(self):
        with patch("helpdesk.services.example_retrieval._locate_example_file", return_value=("", "")):
            chunk = format_examples_as_chunks([self.EXAMPLE])[0]
        self.assertEqual(chunk["repository_url"], "https://github.com/TransmodelEcosystem/NeTEx")

    def test_locate_gives_the_repository_of_the_root_with_the_file(self):
        import tempfile
        from pathlib import Path

        from helpdesk.services import example_retrieval as er

        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            (Path(b) / "examples").mkdir()
            (Path(b) / "examples" / "x.xml").write_text("<x/>")
            roots = [("https://example.org/one", Path(a)), ("https://example.org/two", Path(b))]
            with patch.object(er, "_example_roots", return_value=roots):
                self.assertEqual(er._locate_example_file("examples/x.xml"), ("<x/>", "https://example.org/two"))
                self.assertEqual(er._locate_example_file("examples/none.xml"), ("", ""))

    def test_commit_is_the_one_of_the_repository_that_holds_the_file(self):
        netex, siri = "https://github.com/TransmodelEcosystem/NeTEx", "https://github.com/TransmodelEcosystem/SIRI"
        shas = {netex: "n" * 40, siri: "s" * 40}
        with patch("helpdesk.services.example_retrieval._locate_example_file", return_value=("<a/>", siri)):
            chunk = format_examples_as_chunks([self.EXAMPLE], commit_sha="n" * 40, commit_shas=shas)[0]
        self.assertEqual(chunk["commit_sha"], "s" * 40)
        with patch("helpdesk.services.example_retrieval._locate_example_file", return_value=("<a/>", "https://example.org/x")):
            chunk = format_examples_as_chunks([self.EXAMPLE], commit_sha="n" * 40, commit_shas=shas)[0]
        self.assertEqual(chunk["commit_sha"], "")  # no commit known for that repository: the link falls back to its ref
