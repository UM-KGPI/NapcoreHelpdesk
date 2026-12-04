"""
Tests for the five published FAQ entries about the Helpdesk's own licensing (migration 0025).

The matcher is the real one; nothing here calls an LLM.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from helpdesk.models import FAQEntry, FAQVersion
from helpdesk.services.faq_matcher import faq_subject_veto, match_faq

migration = import_module("helpdesk.migrations.0025_helpdesk_licensing_faqs")

WORDINGS = {
    "helpdesk-licence-code": [
        "What licence does this helpdesk use?",
        "Under which license is the NAPCORE Helpdesk?",
    ],
    "helpdesk-licence-terms": [
        "Can I fork the helpdesk?",
        "What attribution do I need if I fork the Helpdesk?",
    ],
    "helpdesk-service-terms": [
        "Can I reuse the Helpdesk's answers?",
        "Can I harvest the Helpdesk's answers?",
    ],
    "helpdesk-quoted-content-terms": [
        "What licence do the quoted standards have?",
        "What copyright and licence do the quoted standards carry?",
    ],
    "helpdesk-authors-source": [
        "Who developed this helpdesk?",
        "Where is the Helpdesk on GitHub?",
    ],
}

NOT_MATCHED = [
    "Under what licence is NeTEx?",
    "Under what licence is NeTEx published?",
    "What is the licence for open data?",
]

# Questions about a standard that the keyword matcher puts on an entry about the Helpdesk. The subject check
# (faq_subject_veto) keeps them off the verbatim path. The first two were served wrongly; the last three are
# answers that would have been acceptable, and are vetoed too: the rule is general, not tailored to wrong ones.
# "What is the copyright and licence of NeTEx?" used to be a wording of helpdesk-quoted-content-terms and is
# now vetoed: a question that names a standard goes to the sources.
VETOED = {
    "What licence does the open source DATEX II schema have?": "helpdesk-licence-code",
    "Who are the authors of Transmodel, is it on GitHub?": "helpdesk-authors-source",
    "Is the NeTEx standard under copyright?": "helpdesk-quoted-content-terms",
    "Can the Helpdesk answers about SIRI be trusted?": "helpdesk-service-terms",
    "What is the copyright and licence of NeTEx?": "helpdesk-quoted-content-terms",
}


class LicensingFaqMigrationTests(TestCase):
    def test_five_published_entries_without_scope(self):
        entries = FAQEntry.objects.filter(faq_entry_id__in=migration.FAQ_IDS)
        self.assertEqual(entries.count(), 5)
        self.assertEqual(set(WORDINGS), set(migration.FAQ_IDS))
        for entry in entries:
            self.assertTrue(entry.is_active)
            self.assertEqual(entry.standards_scope, [])
            version = entry.versions.get()
            self.assertEqual(version.version, 1)
            self.assertTrue(version.is_published)
            self.assertFalse(version.review_required)
            self.assertGreaterEqual(version.confidence, 0.85)
            self.assertTrue(version.answer)
            self.assertTrue(version.citations)
            for citation in version.citations:
                self.assertEqual(
                    set(citation), {"repositoryUrl", "commitSha", "sourcePath", "chunkId", "label"}
                )

    def test_licence_answer_ends_without_a_pointer_to_another_entry(self):
        answer = FAQVersion.objects.get(faq_entry__faq_entry_id="helpdesk-licence-code").answer
        self.assertTrue(answer.endswith("The licence covers the source code, not the service you are using."))
        self.assertNotIn("(see F3)", answer)

    def test_migration_leaves_other_entries_alone(self):
        self.assertFalse(FAQEntry.objects.exclude(faq_entry_id__in=migration.FAQ_IDS).exists())

    def test_rerun_is_idempotent_and_versions_only_on_changed_text(self):
        from django.apps import apps

        migration.add_licensing_faqs(apps, None)
        self.assertEqual(FAQVersion.objects.filter(faq_entry__faq_entry_id__in=migration.FAQ_IDS).count(), 5)

        FAQVersion.objects.filter(faq_entry__faq_entry_id="helpdesk-authors-source").update(answer="old text")
        migration.add_licensing_faqs(apps, None)
        versions = FAQVersion.objects.filter(faq_entry__faq_entry_id="helpdesk-authors-source").order_by("version")
        self.assertEqual([v.version for v in versions], [1, 2])
        self.assertEqual(versions[0].answer, "old text")
        self.assertTrue(versions[1].is_published)

    def test_reverse_removes_only_these_entries(self):
        from django.apps import apps

        other = FAQEntry.objects.create(faq_entry_id="faq-other", normalized_intent="other", keyword_tokens=["x"])
        FAQVersion.objects.create(faq_entry=other, version=1, answer="a")
        migration.remove_licensing_faqs(apps, None)
        self.assertFalse(FAQEntry.objects.filter(faq_entry_id__in=migration.FAQ_IDS).exists())
        self.assertTrue(FAQEntry.objects.filter(faq_entry_id="faq-other").exists())


class LicensingFaqMatchingTests(TestCase):
    def test_each_wording_reaches_its_entry(self):
        for faq_id, wordings in WORDINGS.items():
            for wording in wordings:
                with self.subTest(wording=wording):
                    match = match_faq(wording)
                    self.assertIsNotNone(match)
                    self.assertEqual(match["faq_entry_id"], faq_id)
                    self.assertTrue(match["scope_match"])
                    self.assertGreaterEqual(match["confidence"], 0.85)

    def test_entry_scope_is_no_obstacle_with_a_detected_scope(self):
        for scope in (["NeTEx"], ["NeTEx", "SIRI"]):
            match = match_faq("What licence does this helpdesk use?", scope=scope)
            self.assertEqual(match["faq_entry_id"], "helpdesk-licence-code")
            self.assertTrue(match["scope_match"])

    def test_standards_licence_questions_match_nothing(self):
        for question in NOT_MATCHED:
            with self.subTest(question=question):
                self.assertIsNone(match_faq(question))


class LicensingFaqAnswerEndpointTests(APITestCase):
    def _auth(self) -> dict:
        now = dt.datetime.now(dt.timezone.utc)
        payload = {"sub": "test-user", "iat": int(now.timestamp()), "exp": int((now + dt.timedelta(minutes=30)).timestamp())}
        if settings.JWT_ISSUER:
            payload["iss"] = settings.JWT_ISSUER
        if settings.JWT_AUDIENCE:
            payload["aud"] = settings.JWT_AUDIENCE
        token = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    @override_settings(CONTROLLER_LLM_ENABLED=False, LLM_ENABLED=False)
    def test_answer_serves_the_stored_faq_answer(self):
        response = self.client.post(
            reverse("answer-question"),
            {"question": "What licence does this helpdesk use?"},
            format="json",
            HTTP_X_REQUEST_ID="req-faq-licence-001",
            **self._auth(),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["mode"], "faq")
        self.assertFalse(response.data["abstained"])
        self.assertEqual(response.data["trace"]["matchedFaqEntryId"], "helpdesk-licence-code")
        stored = FAQVersion.objects.get(faq_entry__faq_entry_id="helpdesk-licence-code", version=1)
        # The view adds one " [E1]" marker after the first sentence when an answer has citations but no marker.
        self.assertEqual(
            response.data["answer"], stored.answer.replace("under its section 7.", "under its section 7. [E1]", 1)
        )
        self.assertEqual(
            [c["sourcePath"] for c in response.data["citations"]],
            ["LICENSE", "NOTICE", "napcore-helpdesk/about"],
        )


CHUNKS = (
    [
        {
            "text": "Some unrelated passage about timetables.",
            "score": 0.95,
            "repositoryUrl": "https://github.com/NeTEx-CEN/NeTEx",
            "commitSha": "abc123",
            "sourcePath": "README.md",
            "chunkId": "chunk-retrieved-1",
            "label": "README",
            "retrievalEventId": "re-licence-001",
        }
    ],
    {
        "graphRagVariant": "control",
        "graphExpansionHops": 0,
        "graphExpansionSource": "none",
        "graphConceptIds": [],
        "graphCandidatesAdded": 0,
        "graphEvidenceCount": 0,
        "graphScoreContribution": 0.0,
        "graphProvenanceChainCount": 0,
        "semanticAlignmentScore": 0.8,
        "retrievalLatencyMs": 5.0,
    },
)


def _without_first_marker(text: str) -> str:
    return re.sub(r" \[E1\]", "", text, count=1)


@override_settings(LLM_ENABLED=True, CONTROLLER_LLM_ENABLED=False)
class ServedAsWrittenTests(APITestCase):
    """With retrieval returning chunks and the model on, a flagged entry is still returned as stored."""

    _auth = LicensingFaqAnswerEndpointTests._auth

    def _patches(self):
        return (
            patch("helpdesk.api.views.retrieve_chunks_with_trace", return_value=CHUNKS),
            patch("helpdesk.api.views.generate_answer_llm"),
            patch("helpdesk.api.views.generate_answer"),
            patch("helpdesk.api.views.stream_answer_llm"),
        )

    def _ask(self, url_name, question, **extra):
        response = self.client.post(
            reverse(url_name),
            {"question": question, "generationProfile": "llm-ready", **extra},
            format="json",
            HTTP_X_REQUEST_ID="req-faq-written-001",
            **self._auth(),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        if url_name == "answer-question-stream":
            body = b"".join(response.streaming_content).decode("utf-8")
            events = [json.loads(part[len("data:"):]) for part in body.split("\n\n") if part.startswith("data:")]
            self.assertEqual(events[-1]["type"], "done")
            return events[-1]["answer"], events
        return response.data, None

    def test_all_five_versions_are_flagged(self):
        self.assertEqual(
            FAQVersion.objects.filter(faq_entry__faq_entry_id__in=migration.FAQ_IDS, serve_as_written=True).count(), 5
        )

    def test_flagged_entry_is_served_as_stored_without_retrieval_or_model(self):
        for url_name in ("answer-question", "answer-question-stream"):
            for faq_id, wordings in WORDINGS.items():
                stored = FAQVersion.objects.get(faq_entry__faq_entry_id=faq_id)
                with self.subTest(url=url_name, wording=wordings[0]):
                    retrieve, llm, plain, stream = self._patches()
                    with retrieve as retrieve_mock, llm as llm_mock, plain as plain_mock, stream as stream_mock:
                        answer, events = self._ask(url_name, wordings[0])
                    retrieve_mock.assert_not_called()
                    llm_mock.assert_not_called()
                    plain_mock.assert_not_called()
                    stream_mock.assert_not_called()
                    self.assertEqual(answer["mode"], "faq")
                    self.assertFalse(answer["abstained"])
                    self.assertEqual(_without_first_marker(answer["answer"]), stored.answer)
                    # The one marker sits at a sentence end, never inside "AGPL-3.0", a list number or a URL.
                    self.assertEqual(answer["answer"].count("[E1]"), 1)
                    self.assertRegex(answer["answer"], r"[.!?)] \[E1\](\s|$)")
                    self.assertEqual(
                        [c["chunkId"] for c in answer["citations"]], [c["chunkId"] for c in stored.citations]
                    )
                    self.assertEqual(answer["citations"], stored.citations)
                    self.assertEqual(answer["trace"]["matchedFaqEntryId"], faq_id)
                    self.assertTrue(answer["trace"]["servedAsWritten"])
                    self.assertEqual(answer["trace"]["retrievalEventIds"], [])

    def test_licence_answer_is_stored_text_with_one_marker_after_its_first_sentence(self):
        stored = FAQVersion.objects.get(faq_entry__faq_entry_id="helpdesk-licence-code")
        retrieve, llm, plain, stream = self._patches()
        with retrieve, llm, plain, stream:
            answer, _ = self._ask("answer-question", "What licence does this helpdesk use?")
        self.assertEqual(answer["answer"], stored.answer.replace("under its section 7.", "under its section 7. [E1]", 1))
        self.assertIn("AGPL-3.0-only", answer["answer"])

    def test_three_stored_citations_of_the_licence_answer(self):
        retrieve, llm, plain, stream = self._patches()
        with retrieve, llm, plain, stream:
            answer, _ = self._ask("answer-question", "What licence does this helpdesk use?", options={"maxCitations": 1})
        self.assertEqual([c["sourcePath"] for c in answer["citations"]], ["LICENSE", "NOTICE", "napcore-helpdesk/about"])

    def test_unflagged_entry_still_goes_through_retrieval_and_the_model(self):
        entry = FAQEntry.objects.create(
            faq_entry_id="faq-test-unflagged", normalized_intent="zebra giraffe care", keyword_tokens=["zebra", "giraffe"]
        )
        FAQVersion.objects.create(
            faq_entry=entry, version=1, answer="Stored zebra answer.", citations=[], confidence=0.9, is_published=True
        )
        for url_name in ("answer-question", "answer-question-stream"):
            with self.subTest(url=url_name):
                retrieve, llm, plain, stream = self._patches()
                with retrieve as retrieve_mock, llm as llm_mock, plain, stream as stream_mock:
                    llm_mock.return_value = {
                        "answer": "Generated zebra answer [E1].",
                        "confidence": 0.8,
                        "review_required": False,
                        "provider": "test",
                        "model": "test-model",
                    }
                    stream_mock.return_value = iter(
                        [("done", {"answer": "Generated zebra answer [E1].", "confidence": 0.8, "review_required": False})]
                    )
                    answer, _ = self._ask(url_name, "How do zebra and giraffe differ?")
                retrieve_mock.assert_called()
                self.assertTrue(llm_mock.called or stream_mock.called)
                self.assertEqual(answer["mode"], "faq")
                self.assertEqual(answer["answer"], "Generated zebra answer [E1].")
                self.assertFalse(answer["trace"]["servedAsWritten"])

    def test_controller_is_not_asked_about_a_flagged_entry(self):
        # The controller sees only the question, never the entry, and would send a question about the Helpdesk
        # itself to RAG as "novel": a flagged entry is served as written without asking it.
        for url_name in ("answer-question", "answer-question-stream"):
            for faq_id, wordings in WORDINGS.items():
                for wording in wordings:
                    with self.subTest(url=url_name, wording=wording):
                        retrieve, llm, plain, stream = self._patches()
                        with retrieve as retrieve_mock, llm, plain, stream, patch(
                            "helpdesk.api.views.decide_route_with_controller_llm",
                            return_value=SimpleNamespace(route="rag", intent="novel", confidence=0.9),
                        ) as controller_mock:
                            answer, _ = self._ask(url_name, wording, controllerProfile="llm-ready")
                        controller_mock.assert_not_called()
                        retrieve_mock.assert_not_called()
                        self.assertTrue(answer["trace"]["servedAsWritten"])
                        self.assertIsNone(answer["trace"]["controllerRoute"])
                        self.assertEqual(answer["trace"]["matchedFaqEntryId"], faq_id)
                        self.assertEqual(answer["mode"], "faq")

    def test_controller_routing_to_rag_still_bypasses_an_unflagged_entry(self):
        entry = FAQEntry.objects.create(
            faq_entry_id="faq-test-unflagged-veto",
            normalized_intent="zebra giraffe care",
            keyword_tokens=["zebra", "giraffe"],
        )
        FAQVersion.objects.create(
            faq_entry=entry, version=1, answer="Stored zebra answer.", citations=[], confidence=0.9, is_published=True
        )
        for url_name in ("answer-question", "answer-question-stream"):
            with self.subTest(url=url_name):
                retrieve, llm, plain, stream = self._patches()
                with retrieve, llm, plain, stream, patch(
                    "helpdesk.api.views.decide_route_with_controller_llm",
                    return_value=SimpleNamespace(route="rag", intent="novel", confidence=0.9),
                ) as controller_mock:
                    answer, _ = self._ask(url_name, "How do zebra and giraffe differ?", controllerProfile="llm-ready")
                controller_mock.assert_called()
                self.assertEqual(answer["trace"]["controllerRoute"], "rag")
                self.assertFalse(answer["trace"]["servedAsWritten"])
                self.assertIsNone(answer["trace"]["matchedFaqEntryId"])
                self.assertNotEqual(answer["mode"], "faq")


@override_settings(LLM_ENABLED=True, CONTROLLER_LLM_ENABLED=False)
class FaqSubjectVetoTests(APITestCase):
    """A flagged entry about the Helpdesk is not served for a question that names a standard."""

    _auth = LicensingFaqAnswerEndpointTests._auth
    _patches = ServedAsWrittenTests._patches
    _ask = ServedAsWrittenTests._ask

    def _ask_normal_path(self, url_name, question, route="rag"):
        retrieve, llm, plain, stream = self._patches()
        with retrieve as retrieve_mock, llm as llm_mock, plain as plain_mock, stream as stream_mock, patch(
            "helpdesk.api.views.decide_route_with_controller_llm",
            return_value=SimpleNamespace(route=route, intent="novel", confidence=0.9),
        ):
            llm_mock.return_value = {
                "answer": "Generated answer [E1].",
                "confidence": 0.8,
                "review_required": False,
                "provider": "test",
                "model": "test-model",
            }
            plain_mock.return_value = llm_mock.return_value
            stream_mock.return_value = iter(
                [("done", {"answer": "Generated answer [E1].", "confidence": 0.8, "review_required": False})]
            )
            answer, _ = self._ask(url_name, question, controllerProfile="llm-ready")
        return answer

    def test_matcher_still_finds_the_entry_and_reports_its_scope(self):
        for question, faq_id in VETOED.items():
            with self.subTest(question=question):
                match = match_faq(question)
                self.assertIsNotNone(match)
                self.assertEqual(match["faq_entry_id"], faq_id)
                self.assertEqual(match["standards_scope"], [])
                self.assertTrue(faq_subject_veto(match, question))

    def test_wordings_without_a_standard_are_not_vetoed(self):
        for faq_id, wordings in WORDINGS.items():
            for wording in wordings:
                with self.subTest(wording=wording):
                    self.assertFalse(faq_subject_veto(match_faq(wording), wording))

    def test_non_standard_scopes_do_not_veto(self):
        # "NAPCORE" and "EU legislation" are sources about the standards, not standards.
        for wording in ("Under which license is the NAPCORE Helpdesk?", "Can I fork the Helpdesk under the regulation?"):
            with self.subTest(wording=wording):
                self.assertFalse(faq_subject_veto({"serve_as_written": True, "standards_scope": []}, wording))

    def test_the_english_rendering_counts(self):
        match = {"serve_as_written": True, "standards_scope": []}
        self.assertTrue(faq_subject_veto(match, "Quelle licence a le schéma ?", "What licence does the NeTEx schema have?"))

    def test_scoped_and_unflagged_entries_are_not_vetoed(self):
        question = "What licence does the NeTEx schema have?"
        self.assertFalse(faq_subject_veto({"serve_as_written": True, "standards_scope": ["NeTEx"]}, question))
        self.assertFalse(faq_subject_veto({"serve_as_written": False, "standards_scope": []}, question))
        self.assertFalse(faq_subject_veto(None, question))

    def test_vetoed_questions_take_the_normal_path_on_both_endpoints(self):
        for url_name in ("answer-question", "answer-question-stream"):
            for question in VETOED:
                with self.subTest(url=url_name, question=question):
                    answer = self._ask_normal_path(url_name, question)
                    trace = answer["trace"]
                    self.assertFalse(trace["servedAsWritten"])
                    self.assertTrue(trace["faqSubjectVeto"])
                    self.assertIsNone(trace["matchedFaqEntryId"])
                    self.assertNotEqual(answer["mode"], "faq")

    def test_every_wording_is_still_served_as_written_on_both_endpoints(self):
        for url_name in ("answer-question", "answer-question-stream"):
            for faq_id, wordings in WORDINGS.items():
                for wording in wordings:
                    with self.subTest(url=url_name, wording=wording):
                        retrieve, llm, plain, stream = self._patches()
                        with retrieve as retrieve_mock, llm, plain, stream, patch(
                            "helpdesk.api.views.decide_route_with_controller_llm",
                            return_value=SimpleNamespace(route="rag", intent="novel", confidence=0.9),
                        ):
                            answer, _ = self._ask(url_name, wording, controllerProfile="llm-ready")
                        retrieve_mock.assert_not_called()
                        self.assertTrue(answer["trace"]["servedAsWritten"])
                        self.assertFalse(answer["trace"]["faqSubjectVeto"])
                        self.assertEqual(answer["trace"]["matchedFaqEntryId"], faq_id)

    def test_unflagged_entry_naming_a_standard_is_unchanged(self):
        entry = FAQEntry.objects.create(
            faq_entry_id="faq-test-unflagged-netex", normalized_intent="zebra giraffe care", keyword_tokens=["zebra", "giraffe"]
        )
        FAQVersion.objects.create(
            faq_entry=entry, version=1, answer="Stored zebra answer.", citations=[], confidence=0.9, is_published=True
        )
        for url_name in ("answer-question", "answer-question-stream"):
            with self.subTest(url=url_name):
                answer = self._ask_normal_path(url_name, "How do zebra and giraffe differ in NeTEx?", route="faq")
                self.assertEqual(answer["trace"]["matchedFaqEntryId"], "faq-test-unflagged-netex")
                self.assertFalse(answer["trace"]["faqSubjectVeto"])
