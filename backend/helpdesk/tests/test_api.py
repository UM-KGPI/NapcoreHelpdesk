"""
Integration tests for all REST API endpoints.

Covers the full editorial workflow (queue → approve/reject → revoke/reopen),
role-based authorization, feedback recording, question event listing, and
metrics aggregation. Each test runs inside a transaction that is rolled back
on teardown, so tests start from a clean database state.

Requirements & design: Andrej Tibaut, Sara Guerra de Oliveira (UM KGPI)
Created: 2026-03-28  |  Modified: 2026-06-28
"""

from __future__ import annotations

import datetime as dt
import json
import copy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import yaml
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from jsonschema import Draft202012Validator, RefResolver
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework import status
from rest_framework.test import APIRequestFactory
from rest_framework.test import APITestCase

from helpdesk.api.exceptions import custom_exception_handler
from helpdesk.services.semantic_abstention import INSUFFICIENT_EVIDENCE_MESSAGE
from helpdesk.api.views import (
    _no_draft_survived,
    _build_file_url,
    _merge_citations_of_same_source,
    _rewrite_source_paths_as_evidence_markers,
    _select_citations,
)
from helpdesk.services.llm_generator import LLMGenerationError
from helpdesk.services.question_parsing import UNKNOWN_CONCEPT_SENTINEL
from helpdesk.models import (
    AnswerEvidenceLink,
    EditorialQueueItem,
    EditorialQueueTransition,
    EvidenceProvenance,
    FAQEntry,
    FAQVersion,
    QuestionEvent,
    RetrievalEvent,
)


class HelpdeskApiTests(APITestCase):
    """Verify API contracts for authentication, answer orchestration, and editorial routing."""

    @classmethod
    def setUpClass(cls):
        # Load OpenAPI once so each test can assert response payload compatibility.
        super().setUpClass()
        openapi_path = Path(__file__).resolve().parents[3] / "api" / "openapi.yaml"
        with open(openapi_path, "r", encoding="utf-8") as handle:
            cls.openapi = yaml.safe_load(handle)

    def setUp(self):
        super().setUp()
        # Migration 0025 publishes the Helpdesk licensing FAQs; a published FAQ switches off the seeding of
        # DEFAULT_FAQS, which these tests rely on. Remove them here so the seed behaves as before.
        FAQEntry.objects.filter(faq_entry_id__startswith="helpdesk-").delete()

    def _token(self, subject: str = "test-user", roles: list[str] | None = None) -> str:
        """Create a short-lived JWT that matches application auth settings."""
        now = dt.datetime.now(dt.timezone.utc)
        payload = {
            "sub": subject,
            "iat": int(now.timestamp()),
            "exp": int((now + dt.timedelta(minutes=30)).timestamp()),
        }
        if roles:
            payload["roles"] = roles
        if settings.JWT_ISSUER:
            payload["iss"] = settings.JWT_ISSUER
        if settings.JWT_AUDIENCE:
            payload["aud"] = settings.JWT_AUDIENCE
        return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

    def assert_matches_schema(self, schema_name: str, payload: dict) -> None:
        """Assert that a payload matches the referenced OpenAPI schema component."""
        normalized_openapi = self._normalized_openapi()
        schema = {"$ref": f"#/components/schemas/{schema_name}"}
        validator = Draft202012Validator(schema, resolver=RefResolver.from_schema(normalized_openapi))
        errors = sorted(validator.iter_errors(payload), key=lambda error: list(error.path))
        if errors:
            messages = [f"{list(error.path)}: {error.message}" for error in errors]
            self.fail("Schema validation failed: " + json.dumps(messages, indent=2))

    def _normalized_openapi(self) -> dict:
        """Normalize nullable OpenAPI fields to JSON Schema Draft 2020-12 equivalents."""
        document = copy.deepcopy(self.openapi)

        def normalize(node):
            if isinstance(node, dict):
                if node.get("nullable") is True:
                    if "type" in node:
                        node_type = node["type"]
                        if isinstance(node_type, list):
                            if "null" not in node_type:
                                node["type"] = [*node_type, "null"]
                        else:
                            node["type"] = [node_type, "null"]
                    if "enum" in node and None not in node["enum"]:
                        node["enum"] = [*node["enum"], None]
                    node.pop("nullable", None)
                for value in node.values():
                    normalize(value)
            elif isinstance(node, list):
                for item in node:
                    normalize(item)

        normalize(document)
        return document

    def auth_headers(self, roles: list[str] | None = None):
        """Return standard authenticated headers used by endpoint tests."""
        return {
            "HTTP_AUTHORIZATION": f"Bearer {self._token(roles=roles)}",
        }

    def test_answer_requires_bearer_auth(self):
        """Ensure anonymous callers cannot access the answer endpoint."""
        response = self.client.post(
            reverse("answer-question"),
            {"question": "How do I use NeTEx?"},
            format="json",
            HTTP_X_REQUEST_ID="req-no-auth",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assert_matches_schema("ErrorResponse", response.data)
        self.assertEqual(response.data["error"]["code"], "UNAUTHORIZED")
        self.assertEqual(response.data["error"]["requestId"], "req-no-auth")

    def test_health_live_reports_ok_without_auth(self):
        """Ensure liveness endpoint is public and returns healthy state."""
        response = self.client.get(reverse("health-live"), format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "ok")
        self.assertEqual(response.data["check"], "live")
        self.assertEqual(response.data["service"], settings.SERVICE_NAME)
        self.assertEqual(response.data["version"], settings.SERVICE_VERSION)
        self.assertEqual(response.data["buildRef"], settings.SERVICE_BUILD_REF)

    @patch("helpdesk.api.views._broker_status", return_value="ok")
    def test_health_ready_reports_ok_with_database_probe(self, _broker):
        """Ensure readiness endpoint reports healthy when database check succeeds."""
        response = self.client.get(reverse("health-ready"), format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "ok")
        self.assertEqual(response.data["check"], "ready")
        self.assertEqual(response.data["database"], "ok")
        self.assertEqual(response.data["broker"], "ok")
        self.assertEqual(response.data["service"], settings.SERVICE_NAME)
        self.assertEqual(response.data["version"], settings.SERVICE_VERSION)
        self.assertEqual(response.data["buildRef"], settings.SERVICE_BUILD_REF)

    def test_health_ready_stays_ready_but_degraded_when_broker_fails(self):
        """A broker failure (here kombu's VersionMismatch, as on 2026-11-03) is reported, not a 503:
        questions are answered without Celery, and deploy.sh waits on this endpoint."""
        from kombu.exceptions import VersionMismatch

        with patch("config.celery.app.connection_for_write") as connection_for_write:
            connection_for_write.return_value.__enter__.return_value.ensure_connection.side_effect = VersionMismatch(
                "Redis transport requires redis-py versions 6.1.0 or later. You have 5.3.1"
            )
            response = self.client.get(reverse("health-ready"), format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "degraded")
        self.assertEqual(response.data["database"], "ok")
        self.assertEqual(response.data["broker"], "unavailable")

    @override_settings(DEV_JWT_AUTO_ISSUE=True)
    def test_dev_token_endpoint_issues_token_when_auto_issue_enabled(self):
        """Ensure auto-issued tokens work regardless of DEBUG (needed in production too)."""
        response = self.client.post(reverse("auth-dev-token"), {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("token", response.data)
        self.assertEqual(response.data["tokenType"], "Bearer")
        self.assertGreater(response.data["expiresInSeconds"], 0)

    @override_settings(DEV_JWT_AUTO_ISSUE=False)
    def test_dev_token_endpoint_rejects_when_auto_issue_disabled(self):
        """Ensure dev token mint endpoint cannot be used when auto-issue is off."""
        response = self.client.post(reverse("auth-dev-token"), {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_matches_schema("ErrorResponse", response.data)

    def test_invalid_jwt_returns_openapi_error_response(self):
        """Ensure malformed JWTs return the standardized OpenAPI error payload."""
        response = self.client.post(
            reverse("answer-question"),
            {"question": "How do I use NeTEx?"},
            format="json",
            HTTP_X_REQUEST_ID="req-bad-jwt",
            HTTP_AUTHORIZATION="Bearer invalid.jwt.token",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assert_matches_schema("ErrorResponse", response.data)
        self.assertEqual(response.data["error"]["code"], "UNAUTHORIZED")
        self.assertEqual(response.data["error"]["requestId"], "req-bad-jwt")

    def test_permission_denied_exception_handler_returns_openapi_error(self):
        """Ensure permission-denied errors are serialized as a 403 OpenAPI error."""
        factory = APIRequestFactory()
        django_request = factory.get("/api/v1/questions/answer", HTTP_X_REQUEST_ID="req-forbidden")
        request = Request(django_request)

        response = custom_exception_handler(PermissionDenied("Forbidden"), {"request": request})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_matches_schema("ErrorResponse", response.data)
        self.assertEqual(response.data["error"]["code"], "FORBIDDEN")
        self.assertEqual(response.data["error"]["requestId"], "req-forbidden")

    @override_settings(CONTROLLER_LLM_ENABLED=False)
    def test_answer_returns_faq_mode_for_known_question(self):
        """Ensure known FAQ intent follows the FAQ-first path with citations.

        The controller is disabled so a locally configured live controller
        endpoint cannot veto the FAQ route and make this test nondeterministic.
        """
        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How to use NeTEx for exchanging a timetable?",
                "standardsScope": ["NeTEx"],
            },
            format="json",
            HTTP_X_REQUEST_ID="req-faq-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "faq")
        self.assertGreaterEqual(response.data["confidence"], 0.85)
        self.assertFalse(response.data["abstained"])
        self.assertTrue(response.data["citations"])
        self.assertTrue(response.data["trace"]["questionEventId"])
        self.assertTrue(
            FAQVersion.objects.filter(
                faq_entry__faq_entry_id=response.data["trace"]["matchedFaqEntryId"],
                is_published=True,
            ).exists()
        )

    @patch("helpdesk.api.views.decide_route_with_controller_llm")
    def test_answer_uses_controller_rag_when_no_faq_matches(self, controller_mock):
        """Controller route 'rag' is respected when no high-confidence FAQ entry exists."""

        controller_mock.return_value = SimpleNamespace(route="rag", intent="novel", confidence=0.9)

        # Use a question that has no matching FAQ entry so the controller decision
        # actually influences routing.  The FAQ-first gate no longer allows the
        # controller to override a *matched* FAQ, but when no FAQ matches the
        # controller's route preference is still used to disambiguate RAG vs abstain.
        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "Explain OpRa operational exchange setup sequence.",
                "standardsScope": ["OpRa"],
            },
            format="json",
            HTTP_X_REQUEST_ID="req-controller-rag-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        # Without a published FAQ for this OpRa question, mode falls through to RAG/abstain.
        self.assertIn(response.data["mode"], ("rag", "abstain"))
        self.assertIsNone(response.data["trace"]["matchedFaqEntryId"])

    @patch("helpdesk.api.views.decide_route_with_controller_llm")
    def test_answer_skips_controller_when_controller_profile_is_deterministic(self, controller_mock):
        """Controller is bypassed when the request asks deterministic intent routing."""

        controller_mock.return_value = SimpleNamespace(route="rag", intent="novel", confidence=0.9)

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How to use NeTEx for exchanging a timetable?",
                "standardsScope": ["NeTEx"],
                "generationProfile": "llm-ready",
                "controllerProfile": "deterministic-grounded",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-controller-disabled-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "faq")
        self.assertIsNotNone(response.data["trace"]["matchedFaqEntryId"])
        controller_mock.assert_not_called()

    def test_answer_returns_rag_mode_for_unknown_question(self):
        """Ensure unmatched intent falls back to RAG with retrieval trace IDs."""
        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "Explain OpRa operational exchange setup sequence.",
                "standardsScope": ["OpRa"],
            },
            format="json",
            HTTP_X_REQUEST_ID="req-rag-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "rag")
        self.assertFalse(response.data["abstained"])
        self.assertTrue(response.data["citations"])
        self.assertTrue(response.data["trace"]["retrievalEventIds"])

        question_event_id = int(response.data["trace"]["questionEventId"])
        self.assertGreaterEqual(
            RetrievalEvent.objects.filter(question_event_id=question_event_id).count(),
            1,
        )
        self.assertGreaterEqual(
            AnswerEvidenceLink.objects.filter(question_event_id=question_event_id).count(),
            1,
        )
        self.assertGreaterEqual(
            EvidenceProvenance.objects.filter(question_event_id=question_event_id).count(),
            1,
        )

    @override_settings(
        GRAPH_RAG_ENABLED=True,
        GRAPHDB_ENABLED=True,
        GRAPHDB_SPARQL_ENDPOINT="http://graphdb.local/repositories/helpdesk",
    )
    def test_answer_includes_graph_trace_when_graph_mode_enabled(self):
        """Ensure graph trace fields are populated when graph mode is requested and enabled."""
        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How are delayed journey statistics represented in OpRa examples?",
                "standardsScope": ["OpRa"],
                "options": {
                    "graphRagEnabled": True,
                    "retrievalTopK": 6,
                    "retrievalMinScore": 0.30,
                },
            },
            format="json",
            HTTP_X_REQUEST_ID="req-rag-graph-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertIn("graphExpansionHops", response.data["trace"])
        self.assertIn("graphConceptIds", response.data["trace"])
        self.assertIn("graphEvidenceCount", response.data["trace"])
        self.assertIn("graphScoreContribution", response.data["trace"])
        self.assertIn("repositoryCoverageCount", response.data["trace"])
        self.assertIn("conceptCoverageCount", response.data["trace"])
        self.assertIn("semanticAlignmentScore", response.data["trace"])
        self.assertIn("provenanceIds", response.data["trace"])
        self.assertIn("ruleHitsCount", response.data["trace"])
        self.assertIn("ruleConclusions", response.data["trace"])
        self.assertIn("ontologyVersions", response.data["trace"])
        self.assertGreaterEqual(response.data["trace"]["graphExpansionHops"], 0)
        self.assertGreaterEqual(response.data["trace"]["graphEvidenceCount"], 0)
        self.assertGreaterEqual(response.data["trace"]["repositoryCoverageCount"], 0)
        self.assertGreaterEqual(response.data["trace"]["conceptCoverageCount"], 0)
        self.assertGreaterEqual(response.data["trace"]["semanticAlignmentScore"], 0.0)

    @patch("helpdesk.api.views.parse_question_to_semantic_query")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_uses_discovered_scope_and_exposes_semantic_query_trace(self, retrieve_mock, parse_mock):
        """When request scope is missing, semantic parsing provides candidate standards for retrieval."""

        parse_mock.return_value = SimpleNamespace(
            core_concept="transmodel:JOURNEY_PATTERN",
            ambiguous_core_concept=False,
            candidate_standards=["NeTEx", "OpRa"],
            as_dict=lambda: {
                "intent": "cross_standard_relation",
                "normativity": "unspecified",
                "coreConcept": "transmodel:JOURNEY_PATTERN",
                "coreConcepts": ["transmodel:JOURNEY_PATTERN"],
                "ambiguousCoreConcept": False,
                "candidateStandards": ["NeTEx", "OpRa"],
                "originalTerms": ["ServiceJourneyPattern"],
                "confidence": {"intent": 0.9, "concept": 0.95},
            },
        )
        retrieve_mock.return_value = (
            [
                {
                    "text": "ServiceJourneyPattern is aligned with OpRa journey concepts.",
                    "score": 0.84,
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc123",
                    "sourcePath": "docs/journey-pattern.md",
                    "chunkId": "chunk-1",
                    "label": "Journey Pattern",
                    "retrievalEventId": "re-test-semantic-001",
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
                "semanticAlignmentScore": 0.73,
                "retrievalLatencyMs": 8.0,
            },
        )

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How does ServiceJourneyPattern relate across standards?",
                "generationProfile": "deterministic-grounded",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-semantic-scope-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(retrieve_mock.call_args.kwargs.get("scope"), ["NeTEx", "OpRa"])
        self.assertEqual(response.data["trace"]["semanticQuery"]["coreConcept"], "transmodel:JOURNEY_PATTERN")
        self.assertEqual(
            response.data["trace"]["semanticQuery"]["candidateStandards"],
            ["NeTEx", "OpRa"],
        )

    @patch("helpdesk.api.views.parse_question_to_semantic_query")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_returns_clarification_abstain_when_no_concept_match(self, retrieve_mock, parse_mock):
        """No concept match should trigger clarification abstain without retrieval."""

        parse_mock.return_value = SimpleNamespace(
            core_concept=UNKNOWN_CONCEPT_SENTINEL,
            ambiguous_core_concept=False,
            candidate_standards=[],
            original_terms=["unmapped"],
            as_dict=lambda: {
                "intent": "unknown",
                "normativity": "unspecified",
                "coreConcept": UNKNOWN_CONCEPT_SENTINEL,
                "coreConcepts": [],
                "ambiguousCoreConcept": False,
                "candidateStandards": [],
                "originalTerms": ["unmapped"],
                "confidence": {"intent": 0.6, "concept": 0.45},
            },
        )

        response = self.client.post(
            reverse("answer-question"),
            {"question": "What is the xyz nonstandard token?"},
            format="json",
            HTTP_X_REQUEST_ID="req-semantic-no-concept-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "abstain")
        self.assertTrue(response.data["abstained"])
        self.assertEqual(response.data["trace"]["semanticFallback"], "NO_CONCEPT_MATCH")
        self.assertFalse(retrieve_mock.called)

    @patch("helpdesk.services.llm_generator.english_search_query", return_value=None)
    @patch("helpdesk.api.views.parse_question_to_semantic_query")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_the_question_is_parsed_and_stored_as_asked(self, retrieve_mock, parse_mock, _english):
        """No word of the question is "corrected": a dictionary spell checker used to turn "métadonnées" into
        "étalonnées" and "real-time" into "mealtime" before parsing, search and storage."""

        parse_mock.return_value = SimpleNamespace(
            core_concept=UNKNOWN_CONCEPT_SENTINEL,
            ambiguous_core_concept=False,
            candidate_standards=[],
            original_terms=[],
            as_dict=lambda: {"coreConcept": UNKNOWN_CONCEPT_SENTINEL, "candidateStandards": []},
        )
        for index, question in enumerate(
            [
                "Quelles sont les métadonnées d'un PAN ?",
                "How is vehicle occupancy reported in SIRI real-time data?",
            ]
        ):
            with self.subTest(question=question):
                self.client.post(
                    reverse("answer-question"),
                    {"question": question},
                    format="json",
                    HTTP_X_REQUEST_ID=f"req-as-asked-{index}",
                    **self.auth_headers(),
                )
                self.assertEqual(parse_mock.call_args.kwargs["text"], question)
                self.assertEqual(QuestionEvent.objects.get(request_id=f"req-as-asked-{index}").question, question)

    @patch("helpdesk.api.views.parse_question_to_semantic_query")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_reduces_scope_when_core_concept_is_ambiguous(self, retrieve_mock, parse_mock):
        """An ambiguous core concept keeps every named standard and asks the user to clarify."""

        parse_mock.return_value = SimpleNamespace(
            core_concept="transmodel:JOURNEY_PATTERN",
            ambiguous_core_concept=True,
            candidate_standards=["NeTEx", "OpRa"],
            as_dict=lambda: {
                "intent": "cross_standard_relation",
                "normativity": "unspecified",
                "coreConcept": "transmodel:JOURNEY_PATTERN",
                "coreConcepts": ["transmodel:JOURNEY_PATTERN", "transmodel:VEHICLE_JOURNEY"],
                "ambiguousCoreConcept": True,
                "candidateStandards": ["NeTEx", "OpRa"],
                "originalTerms": ["JourneyPattern"],
                "confidence": {"intent": 0.9, "concept": 0.75},
            },
        )
        retrieve_mock.return_value = (
            [
                {
                    "text": "Journey pattern mapping details.",
                    "score": 0.82,
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc123",
                    "sourcePath": "docs/journey-pattern.md",
                    "chunkId": "chunk-ambiguity-1",
                    "label": "Journey Pattern",
                    "retrievalEventId": "re-test-ambiguity-001",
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
                "semanticAlignmentScore": 0.7,
                "retrievalLatencyMs": 6.0,
            },
        )

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How does journey pattern align across standards?",
                "generationProfile": "deterministic-grounded",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-semantic-ambiguity-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(retrieve_mock.call_args.kwargs.get("scope"), ["NeTEx", "OpRa"])
        self.assertTrue(response.data["trace"]["semanticDisambiguationRequired"])
        self.assertEqual(response.data["trace"]["semanticFallback"], "AMBIGUOUS_CORE_CONCEPT")

    @patch("helpdesk.api.views.parse_question_to_semantic_query")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_marks_provisional_trace_for_partial_evidence(self, retrieve_mock, parse_mock):
        """Low-confidence sparse retrieval should be marked as provisional partial evidence."""

        parse_mock.return_value = SimpleNamespace(
            core_concept="transmodel:JOURNEY_PATTERN",
            ambiguous_core_concept=False,
            candidate_standards=["NeTEx", "OpRa"],
            as_dict=lambda: {
                "intent": "cross_standard_relation",
                "normativity": "unspecified",
                "coreConcept": "transmodel:JOURNEY_PATTERN",
                "coreConcepts": ["transmodel:JOURNEY_PATTERN"],
                "ambiguousCoreConcept": False,
                "candidateStandards": ["NeTEx", "OpRa"],
                "originalTerms": ["JourneyPattern"],
                "confidence": {"intent": 0.9, "concept": 0.85},
            },
        )
        retrieve_mock.return_value = (
            [
                {
                    "text": "Sparse chunk mentioning journey pattern once.",
                    "score": 0.58,
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc123",
                    "sourcePath": "docs/sparse.md",
                    "chunkId": "chunk-partial-1",
                    "label": "Sparse",
                    "retrievalEventId": "re-test-partial-001",
                }
            ],
            {
                "graphRagVariant": "control",
                "graphExpansionHops": 0,
                "graphExpansionSource": "none",
                "graphConceptIds": [],
                "graphCandidatesAdded": 0,
                "graphEvidenceCount": 1,
                "graphScoreContribution": 0.0,
                "graphProvenanceChainCount": 0,
                "repositoryCoverageCount": 1,
                "conceptCoverageCount": 1,
                "semanticAlignmentScore": 0.33,
                "retrievalLatencyMs": 5.0,
            },
        )

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How does journey pattern relate across NeTEx and OpRa?",
                "generationProfile": "deterministic-grounded",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-semantic-partial-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "rag")
        self.assertTrue(response.data["trace"]["semanticProvisional"])
        self.assertEqual(response.data["trace"]["semanticFallback"], "PARTIAL_EVIDENCE")
        self.assertIn(
            response.data["trace"]["semanticProvisionalReason"],
            ["LOW_RETRIEVAL_CONFIDENCE", "LIMITED_EVIDENCE_COVERAGE", "CROSS_STANDARD_GAP"],
        )
        self.assertEqual(response.data["trace"]["evidenceCoverageLevel"], "low")

    @patch("helpdesk.api.views.parse_question_to_semantic_query")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_reports_cross_standard_conflict_partitions(self, retrieve_mock, parse_mock):
        """Cross-standard normative mismatch should be surfaced in trace partitions."""

        parse_mock.return_value = SimpleNamespace(
            core_concept="transmodel:JOURNEY_PATTERN",
            ambiguous_core_concept=False,
            candidate_standards=["NeTEx", "OpRa"],
            as_dict=lambda: {
                "intent": "cross_standard_relation",
                "normativity": "unspecified",
                "coreConcept": "transmodel:JOURNEY_PATTERN",
                "coreConcepts": ["transmodel:JOURNEY_PATTERN"],
                "ambiguousCoreConcept": False,
                "candidateStandards": ["NeTEx", "OpRa"],
                "originalTerms": ["JourneyPattern"],
                "confidence": {"intent": 0.9, "concept": 0.9},
            },
        )
        retrieve_mock.return_value = (
            [
                {
                    "text": "NeTEx SHALL provide journey pattern exchange details.",
                    "score": 0.84,
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc123",
                    "sourcePath": "docs/netex-journey.md",
                    "chunkId": "chunk-conflict-1",
                    "label": "NeTEx Journey",
                    "retrievalEventId": "re-test-conflict-001",
                    "standardsScope": ["NeTEx"],
                },
                {
                    "text": "OpRa MAY exchange delayed journey reporting as optional extensions.",
                    "score": 0.81,
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/OpRa",
                    "commitSha": "def456",
                    "sourcePath": "docs/opra-delay.md",
                    "chunkId": "chunk-conflict-2",
                    "label": "OpRa Delay",
                    "retrievalEventId": "re-test-conflict-002",
                    "standardsScope": ["OpRa"],
                },
            ],
            {
                "graphRagVariant": "control",
                "graphExpansionHops": 0,
                "graphExpansionSource": "none",
                "graphConceptIds": [],
                "graphCandidatesAdded": 0,
                "graphEvidenceCount": 2,
                "graphScoreContribution": 0.0,
                "graphProvenanceChainCount": 0,
                "repositoryCoverageCount": 2,
                "conceptCoverageCount": 1,
                "semanticAlignmentScore": 0.72,
                "retrievalLatencyMs": 6.0,
            },
        )

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How do NeTEx and OpRa differ for journey pattern exchange?",
                "generationProfile": "deterministic-grounded",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-cross-conflict-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertTrue(response.data["trace"]["crossStandardConflict"])
        self.assertEqual(
            response.data["trace"]["crossStandardConflictType"],
            "NORMATIVE_STRENGTH_MISMATCH",
        )
        self.assertEqual(len(response.data["trace"]["crossStandardEvidencePartitions"]), 2)

    @override_settings(
        EVIDENCE_GATE_ENABLED=True,
        EVIDENCE_GATE_MIN_ALIGNMENT=0.6,
        EVIDENCE_GATE_MIN_CHUNKS=1,
        EVIDENCE_GATE_MIN_REPOSITORIES_MULTI_SCOPE=2,
    )
    @patch("helpdesk.api.views.parse_question_to_semantic_query")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_abstains_when_evidence_gate_rejects_low_alignment(self, retrieve_mock, parse_mock):
        """Generic evidence gate should force abstention when alignment is too low."""

        parse_mock.return_value = SimpleNamespace(
            core_concept="transmodel:JOURNEY_PATTERN",
            ambiguous_core_concept=False,
            candidate_standards=["NeTEx"],
            confidence={"intent": 0.9, "concept": 0.95},
            as_dict=lambda: {
                "intent": "cross_standard_relation",
                "normativity": "unspecified",
                "coreConcept": "transmodel:JOURNEY_PATTERN",
                "coreConcepts": ["transmodel:JOURNEY_PATTERN"],
                "ambiguousCoreConcept": False,
                "candidateStandards": ["NeTEx"],
                "originalTerms": ["JourneyPattern"],
                "confidence": {"intent": 0.9, "concept": 0.95},
            },
        )
        retrieve_mock.return_value = (
            [
                {
                    "text": "Sparse mention with weak semantic match.",
                    "score": 0.81,
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc123",
                    "sourcePath": "docs/weak.md",
                    "chunkId": "chunk-gate-1",
                    "label": "Weak",
                    "retrievalEventId": "re-test-gate-001",
                    "standardsScope": ["NeTEx"],
                }
            ],
            {
                "graphRagVariant": "control",
                "graphExpansionHops": 0,
                "graphExpansionSource": "none",
                "graphConceptIds": [],
                "graphCandidatesAdded": 0,
                "graphEvidenceCount": 1,
                "graphScoreContribution": 0.0,
                "graphProvenanceChainCount": 0,
                "repositoryCoverageCount": 1,
                "conceptCoverageCount": 1,
                "semanticAlignmentScore": 0.22,
                "retrievalLatencyMs": 5.0,
            },
        )

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How does journey pattern map?",
                "generationProfile": "deterministic-grounded",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-evidence-gate-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "abstain")
        self.assertTrue(response.data["abstained"])
        self.assertEqual(response.data["trace"]["semanticFallback"], "PARTIAL_EVIDENCE")

    @override_settings(
        GRAPH_RAG_ENABLED=True,
        GRAPHDB_ENABLED=True,
        GRAPHDB_SPARQL_ENDPOINT="http://graphdb.local/repositories/helpdesk",
    )
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_uses_graph_when_enabled_and_option_omitted(self, retrieve_mock):
        """Graph retrieval runs whenever GRAPH_RAG_ENABLED=True, regardless of request options."""
        retrieve_mock.return_value = (
            [
                {
                    "text": "Delayed journey statistics are represented in OpRa examples.",
                    "score": 0.82,
                    "repositoryUrl": "https://github.com/OpRa-CEN/OpRa",
                    "commitSha": "abc123",
                    "sourcePath": "examples/DelayedAndCancelledJourneysWithEvents.xml",
                    "chunkId": "chunk-opra-1",
                    "label": "DelayedAndCancelledJourneysWithEvents.xml",
                    "retrievalEventId": "re-test-001",
                }
            ],
            {
                "graphRagVariant": "graph-rag",
                "graphExpansionHops": 1,
                "graphExpansionSource": "memory",
                "graphConceptIds": ["opra:delayed-journey"],
                "graphCandidatesAdded": 1,
                "graphEvidenceCount": 1,
                "graphScoreContribution": 0.2,
                "graphProvenanceChainCount": 1,
                "semanticAlignmentScore": 0.72,
                "retrievalLatencyMs": 12.0,
            },
        )

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How are delayed journey statistics represented in OpRa examples?",
                "standardsScope": ["OpRa"],
                "options": {
                    "retrievalTopK": 6,
                    "retrievalMinScore": 0.30,
                },
            },
            format="json",
            HTTP_X_REQUEST_ID="req-rag-graph-variant-default-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertTrue(retrieve_mock.called)
        self.assertTrue(retrieve_mock.call_args.kwargs.get("graph_rag_enabled"))

    @override_settings(
        GRAPH_RAG_ENABLED=True,
        GRAPHDB_ENABLED=True,
        GRAPHDB_SPARQL_ENDPOINT="http://graphdb.local/repositories/helpdesk",
    )
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_ignores_explicit_graph_opt_out_when_enabled(self, retrieve_mock):
        """graphRagEnabled=false in request options is ignored — graph runs unconditionally when GRAPH_RAG_ENABLED=True."""
        retrieve_mock.return_value = (
            [
                {
                    "text": "Delayed journey statistics are represented in OpRa examples.",
                    "score": 0.82,
                    "repositoryUrl": "https://github.com/OpRa-CEN/OpRa",
                    "commitSha": "abc123",
                    "sourcePath": "examples/DelayedAndCancelledJourneysWithEvents.xml",
                    "chunkId": "chunk-opra-2",
                    "label": "DelayedAndCancelledJourneysWithEvents.xml",
                    "retrievalEventId": "re-test-002",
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
                "semanticAlignmentScore": 0.65,
                "retrievalLatencyMs": 8.0,
            },
        )

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How are delayed journey statistics represented in OpRa examples?",
                "standardsScope": ["OpRa"],
                "options": {
                    "graphRagEnabled": False,
                    "retrievalTopK": 6,
                    "retrievalMinScore": 0.30,
                },
            },
            format="json",
            HTTP_X_REQUEST_ID="req-rag-graph-variant-optout-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertTrue(retrieve_mock.called)
        # graphRagEnabled:false must be ignored; graph is always active with GRAPH_RAG_ENABLED=True
        self.assertTrue(retrieve_mock.call_args.kwargs.get("graph_rag_enabled"))

    @override_settings(GRAPH_RAG_ENABLED=True, GRAPHDB_ENABLED=False, GRAPHDB_SPARQL_ENDPOINT="")
    def test_answer_rejects_graph_runtime_without_graphdb_configuration(self):
        with self.assertRaises(ImproperlyConfigured):
            self.client.post(
                reverse("answer-question"),
                {
                    "question": "How are delayed journey statistics represented in OpRa examples?",
                    "standardsScope": ["OpRa"],
                },
                format="json",
                HTTP_X_REQUEST_ID="req-rag-graph-misconfigured-001",
                **self.auth_headers(),
            )

    def test_select_citations_deduplicates_and_prefers_cross_repository_coverage(self):
        """Ensure citation selection mixes top evidence across repositories before filling extras."""
        citations = _select_citations(
            chunks=[
                {
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "1727ab3",
                    "sourcePath": "README.md",
                    "chunkId": "chunk-a",
                    "label": "README.md",
                    "score": 0.84,
                },
                {
                    "repositoryUrl": "https://github.com/OpRa-CEN/OpRa",
                    "commitSha": "3734861",
                    "sourcePath": "docs/ef-explicit-frame-hierarchy-model-summary.md",
                    "chunkId": "chunk-b",
                    "label": "docs/ef-explicit-frame-hierarchy-model-summary.md",
                    "score": 0.82,
                },
                {
                    "repositoryUrl": "https://github.com/OpRa-CEN/OpRa",
                    "commitSha": "3734861",
                    "sourcePath": "README.md",
                    "chunkId": "chunk-c",
                    "label": "README.md",
                    "score": 0.81,
                },
                {
                    "repositoryUrl": "https://github.com/OpRa-CEN/OpRa",
                    "commitSha": "3734861",
                    "sourcePath": "docs/ef-explicit-frame-hierarchy-model-summary.md",
                    "chunkId": "chunk-d",
                    "label": "docs/ef-explicit-frame-hierarchy-model-summary.md",
                    "score": 0.79,
                },
            ],
            max_citations=3,
        )

        self.assertEqual(len(citations), 3)
        self.assertEqual(citations[0]["sourcePath"], "docs/ef-explicit-frame-hierarchy-model-summary.md")
        self.assertEqual(citations[0]["commitSha"], "3734861")
        self.assertEqual(sum(1 for item in citations if item["sourcePath"] == "docs/ef-explicit-frame-hierarchy-model-summary.md"), 1)
        citation_repositories = {
            item["repositoryUrl"].split("/blob/")[0] if "/blob/" in item["repositoryUrl"] else item["repositoryUrl"]
            for item in citations
        }
        self.assertIn("https://github.com/OpRa-CEN/OpRa", citation_repositories)
        self.assertIn("https://github.com/TransmodelEcosystem/NeTEx", citation_repositories)

    def test_rewrite_source_paths_as_evidence_markers(self):
        answer = (
            "Based on retrieved approved-source evidence (for example: "
            "examples/functions/line/NeTEx_01_simple_line.xml, "
            "examples/functions/fares/Netex_51.3_Bus_SimpleFares_ZoneToZone_AdultChildProduct.xml), "
            "follow the profile guidance."
        )
        citations = [
            {
                "sourcePath": "examples/functions/line/NeTEx_01_simple_line.xml",
            },
            {
                "sourcePath": "examples/functions/fares/Netex_51.3_Bus_SimpleFares_ZoneToZone_AdultChildProduct.xml",
            },
        ]

        rewritten = _rewrite_source_paths_as_evidence_markers(answer_text=answer, citations=citations)

        self.assertIn("[E1]", rewritten)
        self.assertIn("[E2]", rewritten)
        self.assertNotIn("examples/functions/line/NeTEx_01_simple_line.xml", rewritten)
        self.assertNotIn("examples/functions/fares/Netex_51.3_Bus_SimpleFares_ZoneToZone_AdultChildProduct.xml", rewritten)

    def test_passages_of_the_same_file_share_one_citation(self):
        slovenia = "examples/functions/timetable/Netex_09.2_Bus_SimpleTimetable_Slovenia.xml"
        citations = [
            {"sourcePath": slovenia, "chunkId": "a", "label": "E1"},
            {"sourcePath": slovenia, "chunkId": "b", "label": "E2"},
            {"sourcePath": "xsd/netex_line_version.xsd", "chunkId": "c", "label": "E3"},
        ]

        text, merged = _merge_citations_of_same_source(
            "The timetable [E1] lists journeys [E2]. Lines are defined in [E3]. Both [E1] [E2].", citations
        )

        self.assertEqual(text, "The timetable [E1] lists journeys [E1]. Lines are defined in [E2]. Both [E1].")
        self.assertEqual([(c["chunkId"], c["label"]) for c in merged], [("a", "E1"), ("c", "E2")])

    def test_the_same_path_in_two_repositories_is_two_citations(self):
        citations = [
            {"sourcePath": "README.md", "repositoryUrl": "https://github.com/org/NeTEx/blob/aaa/README.md", "label": "E1"},
            {"sourcePath": "README.md", "repositoryUrl": "https://github.com/org/SIRI/blob/bbb/README.md", "label": "E2"},
            {"sourcePath": "README.md", "repositoryUrl": "https://github.com/org/NeTEx/blob/aaa/README.md", "label": "E3"},
        ]

        text, merged = _merge_citations_of_same_source("N [E1] S [E2] N again [E3].", citations)

        self.assertEqual(text, "N [E1] S [E2] N again [E1].")
        self.assertEqual([c["repositoryUrl"].split("/")[4] for c in merged], ["NeTEx", "SIRI"])
        self.assertEqual([c["label"] for c in merged], ["E1", "E2"])

    def test_a_citation_without_a_link_is_keyed_by_path_alone(self):
        citations = [{"sourcePath": "README.md", "label": "E1"}, {"sourcePath": "README.md", "label": "E2"}]

        text, merged = _merge_citations_of_same_source("x [E1] y [E2].", citations)

        self.assertEqual(text, "x [E1] y [E1].")
        self.assertEqual(len(merged), 1)

    def test_distinct_sources_are_left_alone(self):
        citations = [{"sourcePath": "a.xsd", "label": "E1"}, {"sourcePath": "b.xsd", "label": "E2"}]
        self.assertEqual(_merge_citations_of_same_source("x [E1] y [E2].", citations), ("x [E1] y [E2].", citations))

    def test_a_path_in_a_sentence_becomes_the_file_name(self):
        citations = [{"sourcePath": "xsd/siri.xsd"}, {"sourcePath": "xsd/NeTEx_siri.xsd"}]

        cited_later = _rewrite_source_paths_as_evidence_markers(
            answer_text="Das Schema wird in der Datei xsd/NeTEx_siri.xsd definiert [E2]. Siehe auch [E1].",
            citations=citations,
        )
        not_cited = _rewrite_source_paths_as_evidence_markers(
            answer_text="It is defined in `xsd/NeTEx_siri.xsd`. The root is <Siri> [E1].",
            citations=citations,
        )

        self.assertEqual(
            cited_later, "Das Schema wird in der Datei `NeTEx_siri.xsd` definiert [E2]. Siehe auch [E1]."
        )
        self.assertEqual(not_cited, "It is defined in `NeTEx_siri.xsd` [E2]. The root is <Siri> [E1].")

    @patch("helpdesk.api.views._resolve_commit_sha", return_value="3734861abcdef0123456789abcdef012345678")
    def test_build_file_url_expands_short_commit_sha(self, resolve_commit_sha_mock):
        """Ensure citation URLs use an expanded commit SHA when available."""
        url = _build_file_url(
            repo_url="https://github.com/OpRa-CEN/OpRa",
            commit_sha="3734861",
            source_path="docs/ef-explicit-frame-hierarchy-model-summary.md",
        )

        self.assertEqual(
            url,
            "https://github.com/OpRa-CEN/OpRa/blob/3734861abcdef0123456789abcdef012345678/docs/ef-explicit-frame-hierarchy-model-summary.md",
        )
        resolve_commit_sha_mock.assert_called_once_with(
            repo_url="https://github.com/OpRa-CEN/OpRa",
            commit_sha="3734861",
        )

    @patch("helpdesk.api.views._resolve_commit_sha", return_value="main")
    def test_build_file_url_keeps_anchor_as_url_fragment(self, _resolve_commit_sha_mock):
        """An anchor such as transmodel.ttl#STOP_PLACE must not become part of the file name (404)."""
        url = _build_file_url(
            repo_url="https://github.com/UM-KGPI/NapcoreHelpdesk",
            commit_sha="main",
            source_path="docs/ontology/standards/transmodel.ttl#STOP_PLACE",
        )

        self.assertEqual(
            url,
            "https://github.com/UM-KGPI/NapcoreHelpdesk/blob/main/docs/ontology/standards/transmodel.ttl#STOP_PLACE",
        )

    def test_build_file_url_maps_issue_path_to_issue_url(self):
        """Ensure synthetic indexed issue paths link to the actual GitHub issue page."""
        url = _build_file_url(
            repo_url="https://github.com/TransmodelEcosystem/NeTEx",
            commit_sha="2024-03-22T12:07:32Z",
            source_path="issues/691.md",
        )

        self.assertEqual(url, "https://github.com/TransmodelEcosystem/NeTEx/issues/691")

    @patch("helpdesk.api.views._resolve_commit_sha", return_value="unknown")
    @patch("helpdesk.api.views._resolve_repository_ref", return_value="")
    def test_build_file_url_uses_tree_ref_when_commit_is_unknown_for_transmodel_netex(
        self, resolve_repository_ref_mock, resolve_commit_sha_mock
    ):
        """Ensure unknown commit refs for Transmodel NeTEx cite canonical v2.0 blob paths."""
        url = _build_file_url(
            repo_url="https://github.com/TransmodelEcosystem/NeTEx",
            commit_sha="unknown",
            source_path="examples/functions/line/NeTEx_01_simple_line.xml",
        )

        self.assertEqual(
            url,
            "https://github.com/TransmodelEcosystem/NeTEx/blob/v2.0/examples/functions/line/NeTEx_01_simple_line.xml",
        )
        resolve_commit_sha_mock.assert_called_once_with(
            repo_url="https://github.com/TransmodelEcosystem/NeTEx",
            commit_sha="unknown",
        )
        resolve_repository_ref_mock.assert_called_once_with(repo_url="https://github.com/TransmodelEcosystem/NeTEx")

    @patch("helpdesk.api.views._resolve_commit_sha", return_value="unknown")
    @patch("helpdesk.api.views._resolve_repository_ref", return_value="")
    def test_build_file_url_uses_tree_ref_when_commit_is_unknown_for_netex_cen(
        self, resolve_repository_ref_mock, resolve_commit_sha_mock
    ):
        """Ensure unknown commit refs for NeTEx-CEN normalize to canonical v2.0 blob paths."""
        url = _build_file_url(
            repo_url="https://github.com/NeTEx-CEN/NeTEx",
            commit_sha="unknown",
            source_path="examples/functions/line/NeTEx_01_simple_line.xml",
        )

        self.assertEqual(
            url,
            "https://github.com/TransmodelEcosystem/NeTEx/blob/v2.0/examples/functions/line/NeTEx_01_simple_line.xml",
        )
        resolve_commit_sha_mock.assert_called_once_with(
            repo_url="https://github.com/NeTEx-CEN/NeTEx",
            commit_sha="unknown",
        )
        resolve_repository_ref_mock.assert_called_once_with(repo_url="https://github.com/NeTEx-CEN/NeTEx")

    @patch("helpdesk.api.views._resolve_commit_sha", return_value="unknown")
    @patch("helpdesk.api.views._resolve_repository_ref", return_value="")
    def test_build_file_url_uses_tree_ref_when_commit_is_unknown_for_opra(self, resolve_repository_ref_mock, resolve_commit_sha_mock):
        """Ensure unknown commit refs for OpRa use the stable 1.0rc tag."""
        url = _build_file_url(
            repo_url="https://github.com/OpRa-CEN/OpRa",
            commit_sha="unknown",
            source_path="examples/CancelledAndLateDatedVehicleJourneys.xml",
        )

        self.assertEqual(
            url,
            "https://github.com/TransmodelEcosystem/OpRa/blob/1.0rc/examples/CancelledAndLateDatedVehicleJourneys.xml",
        )
        resolve_commit_sha_mock.assert_called_once_with(
            repo_url="https://github.com/OpRa-CEN/OpRa",
            commit_sha="unknown",
        )
        resolve_repository_ref_mock.assert_called_once_with(repo_url="https://github.com/OpRa-CEN/OpRa")

    @patch("helpdesk.api.views._resolve_commit_sha", return_value="unknown")
    @patch("helpdesk.api.views._resolve_repository_ref", return_value="")
    def test_build_file_url_uses_main_when_unknown_and_repo_unmapped(self, resolve_repository_ref_mock, resolve_commit_sha_mock):
        """Ensure unknown refs on unmapped repositories avoid blob/unknown links."""
        url = _build_file_url(
            repo_url="https://github.com/example-org/example-repo",
            commit_sha="unknown",
            source_path="docs/spec.md",
        )

        self.assertEqual(url, "https://github.com/example-org/example-repo/blob/main/docs/spec.md")
        resolve_commit_sha_mock.assert_called_once_with(
            repo_url="https://github.com/example-org/example-repo",
            commit_sha="unknown",
        )
        resolve_repository_ref_mock.assert_called_once_with(repo_url="https://github.com/example-org/example-repo")

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_answer_llm")
    def test_answer_uses_llm_ready_profile_when_enabled(self, llm_mock):
        """Ensure llm-ready profile uses LLM generator when feature flag is enabled."""

        llm_mock.return_value = {
            "answer": "LLM grounded answer with [E1] citation marker.",
            "confidence": 0.88,
            "review_required": False,
            "provider": "openai-compatible",
            "model": "gpt-4o-mini",
        }

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "Explain OpRa operational exchange setup sequence.",
                "standardsScope": ["OpRa"],
                "generationProfile": "llm-ready",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-llm-ready-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "rag")
        self.assertIn("LLM grounded answer", response.data["answer"])
        self.assertTrue(llm_mock.called)

    _NON_ANSWER_CHUNKS = (
        [
            {
                "text": "parkingSite: named according to DATEX II Package ParkingSite.",
                "score": 0.97,
                "repositoryUrl": "https://github.com/ERTICO-TN-ITS/TN-ITS-Open",
                "commitSha": "abc123",
                "sourcePath": "OWL/codelists/RoadFeatureTypeCode.ttl",
                "chunkId": "chunk-non-answer-1",
                "label": "RoadFeatureTypeCode",
                "retrievalEventId": "re-non-answer-001",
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
    _NON_ANSWER_TEXT = "The evidence does not define SituationRecord; [E1] is a code list entry for parkingSite."

    def _post_non_answer_question(self, url_name: str, request_id: str, allow_abstain: bool = True):
        return self.client.post(
            reverse(url_name),
            {
                "question": "In DATEX II, what is a SituationRecord?",
                "generationProfile": "llm-ready",
                "options": {"allowAbstain": allow_abstain},
            },
            format="json",
            HTTP_X_REQUEST_ID=request_id,
            **self.auth_headers(),
        )

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_the_llm_marks_as_unanswered_is_an_abstention(self, retrieve_mock, llm_mock):
        """A high retrieval score must not make "the evidence does not say" look like a confident answer."""
        retrieve_mock.return_value = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        llm_mock.return_value = {
            "answer": self._NON_ANSWER_TEXT,
            "confidence": 0.94,
            "review_required": False,
            "evidence_answers_question": False,
            "provider": "anthropic",
            "model": "test-model",
        }

        response = self._post_non_answer_question("answer-question", "req-non-answer-001")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "abstain")
        self.assertTrue(response.data["abstained"])
        self.assertEqual(response.data["abstentionReason"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(response.data["confidence"], 0.0)
        self.assertTrue(response.data["reviewRequired"])
        # The model's own explanation stays: it is in the user's language and says what the evidence covers.
        self.assertIn("does not define SituationRecord", response.data["answer"])

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_without_abstention_still_drops_confidence_of_a_non_answer(self, retrieve_mock, llm_mock):
        retrieve_mock.return_value = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        llm_mock.return_value = {
            "answer": self._NON_ANSWER_TEXT,
            "confidence": 0.94,
            "review_required": False,
            "evidence_answers_question": False,
        }

        response = self._post_non_answer_question("answer-question", "req-non-answer-002", allow_abstain=False)

        self.assertEqual(response.data["mode"], "rag")
        self.assertFalse(response.data["abstained"])
        self.assertEqual(response.data["confidence"], 0.0)
        self.assertTrue(response.data["reviewRequired"])

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_without_a_verdict_keeps_its_confidence(self, retrieve_mock, llm_mock):
        retrieve_mock.return_value = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        llm_mock.return_value = {"answer": "parkingSite is a road feature type [E1].", "confidence": 0.9, "review_required": False}

        response = self._post_non_answer_question("answer-question", "req-non-answer-003")

        self.assertEqual(response.data["mode"], "rag")
        self.assertFalse(response.data["abstained"])
        self.assertEqual(response.data["confidence"], 0.9)

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.stream_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_stream_the_llm_marks_as_unanswered_is_an_abstention(self, retrieve_mock, stream_mock):
        retrieve_mock.return_value = copy.deepcopy(self._NON_ANSWER_CHUNKS)

        def fake_stream(**kwargs):
            yield ("token", self._NON_ANSWER_TEXT)
            yield (
                "done",
                {
                    "answer": self._NON_ANSWER_TEXT,
                    "confidence": 0.94,
                    "review_required": False,
                    "evidence_answers_question": False,
                    "provider": "anthropic",
                    "model": "test-model",
                    "rejected_answer": None,
                    "rejection_reason": None,
                },
            )

        stream_mock.side_effect = fake_stream
        response = self._post_non_answer_question("answer-question-stream", "req-non-answer-004")

        body = b"".join(response.streaming_content).decode("utf-8")
        events = [json.loads(part[len("data:"):]) for part in body.split("\n\n") if part.startswith("data:")]
        answer = events[-1]["answer"]
        self.assertEqual(answer["mode"], "abstain")
        self.assertTrue(answer["abstained"])
        self.assertEqual(answer["confidence"], 0.0)

    _VALID_EXAMPLE = {
        "valid": True,
        "attempts": 1,
        "xml": "<ResourceFrame/>",
        "document": "<PublicationDelivery/>",
        "elementNotes": [
            {"name": "ResourceFrame", "documentation": "A coherent set of reference values."},
            {"name": "Name", "documentation": "Name of TRANSPORT TYPE."},
            {"name": "SeatingCapacity", "documentation": "The seating capacity of vehicles of the type."},
        ],
    }

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_a_valid_generated_example_is_made_first_and_answers_the_question(self, retrieve_mock, llm_mock, example_mock):
        """Prod req-mw7j8wr6-t4l19q: the text said it could not give an example above a valid generated one."""
        retrieve_mock.return_value = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        example_mock.return_value = dict(self._VALID_EXAMPLE)
        llm_mock.return_value = {
            "answer": "The generated example below shows it; parkingSite is a road feature type [E1].",
            "confidence": 0.8,
            "review_required": False,
            "evidence_answers_question": False,
        }

        response = self._post_non_answer_question("answer-question", "req-generated-example-001")

        self.assertEqual(llm_mock.call_args.kwargs["example_elements"], ["ResourceFrame", "SeatingCapacity"])
        example_mock.assert_called_once()
        # A second search, for the example's elements rather than the question's words.
        self.assertEqual(retrieve_mock.call_count, 2)
        self.assertIn("SeatingCapacity", retrieve_mock.call_args_list[1].kwargs["english_question"])
        self.assertEqual(response.data["mode"], "rag")
        self.assertFalse(response.data["abstained"])
        self.assertEqual(response.data["confidence"], 0.8)
        self.assertTrue(response.data["generatedExample"]["valid"])

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_text_with_nothing_to_add_leaves_the_example_as_the_answer(self, retrieve_mock, llm_mock, example_mock):
        retrieve_mock.return_value = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        example_mock.return_value = dict(self._VALID_EXAMPLE)
        llm_mock.return_value = {"answer": "", "confidence": 0.9, "review_required": False, "answer_validated": True,
                                 "evidence_answers_question": True}

        response = self._post_non_answer_question("answer-question", "req-generated-example-004")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "rag")
        self.assertEqual(response.data["answer"], "")
        self.assertFalse(response.data["trace"]["llmFixedTextForRejected"])
        self.assertEqual(response.data["citations"], [])
        self.assertFalse(response.data["abstained"])
        self.assertTrue(response.data["generatedExample"]["valid"])

    _UNVALIDATED = {"confidence": 0.8, "review_required": True, "answer_validated": False,
                    "rejected_answer": "first try", "rejection_reason": "ungrounded | retry also failed: ungrounded",
                    "provider": "anthropic", "model": "test-model"}

    def _answer_with_example(self, url_name: str, request_id: str, generated: dict, retrieve_mock, llm_mock,
                             stream_mock, example_mock, chunks=None) -> dict:
        """The answer of either endpoint for an example request whose text the (mocked) model returns as given."""
        retrieve_mock.return_value = copy.deepcopy(chunks or self._NON_ANSWER_CHUNKS)
        example_mock.return_value = dict(self._VALID_EXAMPLE)
        llm_mock.return_value = dict(generated)

        def fake_stream(**kwargs):
            yield ("token", generated["answer"])
            yield ("done", dict(generated))

        stream_mock.side_effect = fake_stream
        response = self._post_non_answer_question(url_name, request_id)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        if url_name == "answer-question":
            llm_mock.assert_called_once()
            stream_mock.assert_not_called()
            return response.data
        body = b"".join(response.streaming_content).decode("utf-8")
        stream_mock.assert_called_once()
        llm_mock.assert_not_called()
        events = [json.loads(part[len("data:"):]) for part in body.split("\n\n") if part.startswith("data:")]
        return events[-1]["answer"]

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.stream_answer_llm")
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_text_that_failed_validation_is_kept_marked_next_to_a_valid_example(
        self, retrieve_mock, llm_mock, stream_mock, example_mock
    ):
        """Both attempts rejected (e.g. a plain sentence in another language): the text stays, marked unvalidated."""
        for url_name in ("answer-question", "answer-question-stream"):
            with self.subTest(url_name):
                for mock in (retrieve_mock, llm_mock, stream_mock, example_mock):
                    mock.reset_mock()
                answer = self._answer_with_example(
                    url_name, f"req-unvalidated-kept-{url_name}",
                    {"answer": "Primer kaže sedeže v vozilu [E1].", **self._UNVALIDATED},
                    retrieve_mock, llm_mock, stream_mock, example_mock,
                )
                self.assert_matches_schema("AnswerResponse", answer)
                self.assertEqual(answer["mode"], "rag")
                self.assertFalse(answer["abstained"])
                self.assertEqual(answer["answer"], "Primer kaže sedeže v vozilu [E1].")
                self.assertEqual([c["chunkId"] for c in answer["citations"]], ["chunk-non-answer-1"])
                self.assertIs(answer["trace"]["llmAnswerValidated"], False)
                self.assertIsNone(answer["trace"]["llmDroppedAnswer"])
                self.assertEqual(answer["confidence"], 0.8)
                self.assertTrue(answer["generatedExample"]["valid"])

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.stream_answer_llm")
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_unvalidated_text_with_an_unchecked_code_block_is_dropped_next_to_a_valid_example(
        self, retrieve_mock, llm_mock, stream_mock, example_mock
    ):
        """A second fragment that is neither in the evidence nor the shown example must not sit next to it."""
        text = (
            "Seats are set like this [E1].\n\n```xml\n<VehicleType id=\"x:1\">\n  <SeatingCapacity>50</SeatingCapacity>\n"
            "  <StandingCapacity>20</StandingCapacity>\n  <Name>Made up bus</Name>\n</VehicleType>\n```"
        )
        for url_name in ("answer-question", "answer-question-stream"):
            with self.subTest(url_name):
                for mock in (retrieve_mock, llm_mock, stream_mock, example_mock):
                    mock.reset_mock()
                answer = self._answer_with_example(
                    url_name, f"req-unvalidated-code-{url_name}", {"answer": text, **self._UNVALIDATED},
                    retrieve_mock, llm_mock, stream_mock, example_mock,
                )
                self.assertEqual(answer["mode"], "rag")
                self.assertEqual(answer["answer"], INSUFFICIENT_EVIDENCE_MESSAGE)
                self.assertTrue(answer["trace"]["llmFixedTextForRejected"])
                self.assertEqual(answer["citations"], [])
                self.assertEqual(answer["trace"]["llmDroppedAnswer"], text)
                self.assertTrue(answer["generatedExample"]["valid"])

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.stream_answer_llm")
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_every_draft_refused_next_to_a_valid_example_gives_the_fixed_text_and_keeps_the_example(
        self, retrieve_mock, llm_mock, stream_mock, example_mock
    ):
        """The sentence check refused both drafts (empty text next to an example): never empty prose."""
        refused = {"answer": "", "confidence": 0.0, "review_required": True, "answer_validated": True,
                   "evidence_answers_question": True, "rejected_answer": "draft",
                   "rejection_reason": "file name not in evidence | retry: file name not in evidence",
                   "sentence_check": {"drafts": [], "outcome": "refused"}}
        for url_name in ("answer-question", "answer-question-stream"):
            with self.subTest(url_name):
                for mock in (retrieve_mock, llm_mock, stream_mock, example_mock):
                    mock.reset_mock()
                answer = self._answer_with_example(
                    url_name, f"req-refused-example-{url_name}", refused,
                    retrieve_mock, llm_mock, stream_mock, example_mock,
                )
                self.assert_matches_schema("AnswerResponse", answer)
                self.assertEqual(answer["mode"], "rag")
                self.assertFalse(answer["abstained"])
                self.assertEqual(answer["answer"], INSUFFICIENT_EVIDENCE_MESSAGE)
                self.assertEqual(answer["citations"], [])
                self.assertTrue(answer["trace"]["llmFixedTextForRejected"])
                self.assertTrue(answer["generatedExample"]["valid"])

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.stream_answer_llm")
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_unvalidated_text_the_policy_blocks_is_dropped_next_to_a_valid_example(
        self, retrieve_mock, llm_mock, stream_mock, example_mock
    ):
        """Text citing a source outside the approved repositories must not turn an example answer into a refusal."""
        chunks = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        chunks[0][0]["repositoryUrl"] = "https://github.com/example/not-approved"
        for url_name in ("answer-question", "answer-question-stream"):
            with self.subTest(url_name):
                for mock in (retrieve_mock, llm_mock, stream_mock, example_mock):
                    mock.reset_mock()
                answer = self._answer_with_example(
                    url_name, f"req-unvalidated-blocked-{url_name}",
                    {"answer": "The blocks show seats [E1].", **self._UNVALIDATED},
                    retrieve_mock, llm_mock, stream_mock, example_mock, chunks=chunks,
                )
                self.assertEqual(answer["mode"], "rag")
                self.assertFalse(answer["abstained"])
                self.assertEqual(answer["answer"], INSUFFICIENT_EVIDENCE_MESSAGE)
                self.assertTrue(answer["trace"]["llmFixedTextForRejected"])
                self.assertEqual(answer["citations"], [])
                self.assertEqual(answer["trace"]["llmDroppedAnswer"], "The blocks show seats [E1].")
                self.assertTrue(answer["generatedExample"]["valid"])

    _PLAIN_NON_ENGLISH = (
        "Dokazi prikazujejo slovenski primer enostavnega avtobusnega voznega reda, "
        "ki je poravnan s profilom NeTEx EU [E1]."
    )

    @override_settings(
        LLM_ENABLED=True,
        LLM_PROVIDER="openai-compatible",
        LLM_API_BASE_URL="https://llm.example.test",
        LLM_STREAMING=True,
        CONTROLLER_LLM_ENABLED=False,
        SEARCH_TRANSLATION_ENABLED=False,
        ANSWER_CHECK_BY_SENTENCE_ENABLED=False,  # a twice-rejected draft is served marked only in the old mode
    )
    @patch("urllib.request.urlopen", side_effect=AssertionError("no network in tests"))
    @patch("helpdesk.services.llm_generator.question_language", return_value="Slovenian")
    @patch("helpdesk.services.llm_generator._stream_request_chat_completion")
    @patch("helpdesk.services.llm_generator._generate_answer_text")
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_a_plain_non_english_text_rejected_twice_by_the_validator_is_kept_marked(
        self, retrieve_mock, example_mock, generate_text_mock, stream_mock, _language, _network
    ):
        """The real validator rejects both attempts (a plain sentence cannot be grounded in an English block);
        the model is mocked. Both endpoints keep the text, marked unvalidated, next to the example."""
        chunks = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        chunks[0][0]["text"] = (
            "Simple bus timetable for Slovenia, aligned with the NeTEx EU profile. "
            "<TimetableFrame><Name>Winter timetable for route 66 outbound</Name></TimetableFrame>"
        )
        for url_name in ("answer-question", "answer-question-stream"):
            with self.subTest(url_name):
                for mock in (retrieve_mock, example_mock, generate_text_mock, stream_mock):
                    mock.reset_mock()
                retrieve_mock.return_value = copy.deepcopy(chunks)
                example_mock.return_value = dict(self._VALID_EXAMPLE)
                generate_text_mock.side_effect = [self._PLAIN_NON_ENGLISH, self._PLAIN_NON_ENGLISH]
                stream_mock.side_effect = [iter([self._PLAIN_NON_ENGLISH]), iter([self._PLAIN_NON_ENGLISH])]
                response = self.client.post(
                    reverse(url_name),
                    {"question": "Prikaži primer voznega reda v NeTEx XML iz Slovenije?", "generationProfile": "llm-ready",
                     "options": {"allowAbstain": True}},
                    format="json",
                    HTTP_X_REQUEST_ID=f"req-plain-rejected-{url_name}",
                    **self.auth_headers(),
                )
                if url_name == "answer-question":
                    answer = response.data
                    self.assertEqual(generate_text_mock.call_count, 2)
                else:
                    body = b"".join(response.streaming_content).decode("utf-8")
                    events = [json.loads(part[len("data:"):]) for part in body.split("\n\n") if part.startswith("data:")]
                    answer = events[-1]["answer"]
                    self.assertEqual(stream_mock.call_count, 2)
                self.assertIn("retry also failed", answer["trace"]["llmRejectionReason"])
                self.assertIs(answer["trace"]["llmAnswerValidated"], False)
                self.assertIsNone(answer["trace"]["llmDroppedAnswer"])
                self.assertEqual(answer["mode"], "rag")
                self.assertIn("slovenski primer", answer["answer"])
                self.assertEqual([c["chunkId"] for c in answer["citations"]], ["chunk-non-answer-1"])
                self.assertLessEqual(answer["confidence"], 0.8)
                self.assertTrue(answer["generatedExample"]["valid"])

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.stream_answer_llm")
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_validated_text_next_to_a_valid_example_is_not_marked(
        self, retrieve_mock, llm_mock, stream_mock, example_mock
    ):
        validated = {**self._UNVALIDATED, "answer": "Seats are in `SeatingCapacity` [E1].", "answer_validated": True,
                     "confidence": 0.9, "review_required": False, "rejected_answer": None, "rejection_reason": None}
        for url_name in ("answer-question", "answer-question-stream"):
            with self.subTest(url_name):
                for mock in (retrieve_mock, llm_mock, stream_mock, example_mock):
                    mock.reset_mock()
                answer = self._answer_with_example(
                    url_name, f"req-validated-{url_name}", validated,
                    retrieve_mock, llm_mock, stream_mock, example_mock,
                )
                self.assertEqual(answer["answer"], "Seats are in `SeatingCapacity` [E1].")
                self.assertIs(answer["trace"]["llmAnswerValidated"], True)
                self.assertIsNone(answer["trace"]["llmDroppedAnswer"])

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_an_invalid_generated_example_leaves_the_answer_as_it_was(self, retrieve_mock, llm_mock, example_mock):
        retrieve_mock.return_value = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        example_mock.return_value = {"valid": False, "attempts": 3, "errors": ["line 1: ..."]}
        llm_mock.return_value = {
            "answer": self._NON_ANSWER_TEXT,
            "confidence": 0.94,
            "review_required": False,
            "evidence_answers_question": False,
        }

        response = self._post_non_answer_question("answer-question", "req-generated-example-002")

        self.assertIsNone(llm_mock.call_args.kwargs["example_elements"])
        self.assertEqual(retrieve_mock.call_count, 1)
        example_mock.assert_called_once()
        self.assertEqual(response.data["mode"], "abstain")
        self.assertFalse(response.data["generatedExample"]["valid"])

    def test_health_reports_the_version_file_as_it_is_now(self):
        import os
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix="VERSION", delete=False) as handle:
            handle.write("9.9.9\n")
        self.addCleanup(os.unlink, handle.name)
        environment = {k: v for k, v in os.environ.items() if k != "SERVICE_VERSION"}
        with patch.dict(os.environ, environment, clear=True), override_settings(VERSION_FILE=handle.name):
            self.assertEqual(self.client.get(reverse("health-live")).data["version"], "9.9.9")
            with open(handle.name, "w") as again:
                again.write("9.9.10\n")
            self.assertEqual(self.client.get(reverse("health-live")).data["version"], "9.9.10")

    _STRUCTURE = {
        "element": "StopPlace",
        "documentation": "Version of a named place where public transport may be accessed.",
        "source": "xsd/netex_part_1/part1_ifopt/netex_ifopt_stopPlace_version.xsd",
        "groups": [{"owner": "StopPlace", "inherited": False, "children": [{"name": "quays", "documentation": "QUAYs within the STOP PLACE."}]}],
        "attributes": [{"name": "id", "documentation": "Identifier of STOP PLACE.", "owner": "StopPlace"}],
    }

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.schema_structure_for")
    @patch("helpdesk.api.views.generate_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_what_an_element_contains_comes_from_the_schema(self, retrieve_mock, llm_mock, structure_mock):
        retrieve_mock.return_value = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        structure_mock.return_value = dict(self._STRUCTURE)
        llm_mock.return_value = {"answer": "", "confidence": 0.9, "review_required": False, "answer_validated": True,
                                 "evidence_answers_question": True}

        response = self.client.post(
            reverse("answer-question"),
            {"question": "What does a StopPlace contain in NeTEx?", "generationProfile": "llm-ready", "options": {"allowAbstain": True}},
            format="json",
            HTTP_X_REQUEST_ID="req-structure-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(llm_mock.call_args.kwargs["structure_element"], "StopPlace")
        self.assertEqual(response.data["mode"], "rag")
        self.assertEqual(response.data["answer"], "")
        self.assertEqual(response.data["schemaStructure"]["element"], "StopPlace")
        self.assertEqual(response.data["trace"]["schemaStructure"]["groups"][0]["children"][0]["name"], "quays")

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_netex_example")
    @patch("helpdesk.api.views.stream_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_stream_with_a_valid_generated_example(self, retrieve_mock, stream_mock, example_mock):
        retrieve_mock.return_value = copy.deepcopy(self._NON_ANSWER_CHUNKS)
        example_mock.return_value = dict(self._VALID_EXAMPLE)
        text = "The generated example below shows it; parkingSite is a road feature type [E1]."

        def fake_stream(**kwargs):
            self.assertEqual(kwargs["example_elements"], ["ResourceFrame", "SeatingCapacity"])
            yield ("token", text)
            yield ("done", {"answer": text, "confidence": 0.8, "review_required": False,
                            "evidence_answers_question": False, "rejected_answer": None, "rejection_reason": None})

        stream_mock.side_effect = fake_stream
        response = self._post_non_answer_question("answer-question-stream", "req-generated-example-003")

        body = b"".join(response.streaming_content).decode("utf-8")
        events = [json.loads(part[len("data:"):]) for part in body.split("\n\n") if part.startswith("data:")]
        answer = events[-1]["answer"]
        self.assertEqual(answer["mode"], "rag")
        self.assertTrue(answer["generatedExample"]["valid"])
        example_mock.assert_called_once()

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.generate_answer")
    @patch("helpdesk.api.views.generate_answer_llm")
    def test_answer_falls_back_to_deterministic_when_llm_errors(self, llm_mock, deterministic_mock):
        """Ensure llm-ready path gracefully falls back when LLM provider fails."""

        llm_mock.side_effect = LLMGenerationError("timeout")
        deterministic_mock.return_value = {
            "answer": "Deterministic fallback answer.",
            "confidence": 0.77,
            "review_required": True,
        }

        with self.assertLogs("helpdesk.api.views", level="WARNING") as logs:
            response = self.client.post(
                reverse("answer-question"),
                {
                    "question": "Explain OpRa operational exchange setup sequence.",
                    "standardsScope": ["OpRa"],
                    "generationProfile": "llm-ready",
                },
                format="json",
                HTTP_X_REQUEST_ID="req-llm-fallback-001",
                **self.auth_headers(),
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertEqual(response.data["mode"], "rag")
        self.assertEqual(response.data["answer"], "Deterministic fallback answer. [E1]")
        self.assertTrue(llm_mock.called)
        self.assertTrue(deterministic_mock.called)
        self.assertTrue(any("LLM generation failed; falling back to deterministic answer" in line for line in logs.output))

    def test_promotion_candidates_returns_aggregated_items(self):
        """Ensure repeated questions aggregate into promotion candidates."""
        for index in range(2):
            self.client.post(
                reverse("answer-question"),
                {"question": "How to use NeTEx for exchanging a timetable?"},
                format="json",
                HTTP_X_REQUEST_ID=f"req-prom-{index}",
                **self.auth_headers(),
            )

        response = self.client.get(
            reverse("promotion-candidates"),
            {"windowDays": 30, "minCount": 1},
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("PromotionCandidatesResponse", response.data)
        self.assertEqual(response.data["windowDays"], 30)
        self.assertEqual(response.data["minCount"], 1)
        self.assertGreaterEqual(len(response.data["items"]), 1)

    @patch("helpdesk.services.semantic_clustering.build_text_embeddings_batch")
    def test_editorial_semantic_clusters_groups_paraphrases(self, embedding_batch_mock):
        """Semantic clustering should group related questions and keep outliers as singleton events."""
        now = timezone.now()
        questions = [
            "How do I reset my password?",
            "I forgot my login password",
            "Need account password help",
            "How to export NeTEx line timetable?",
        ]
        for index, question in enumerate(questions):
            event = QuestionEvent.objects.create(
                request_id=f"req-sc-{index}",
                question=question,
                mode="rag",
                confidence=0.5,
                answer="placeholder",
            )
            QuestionEvent.objects.filter(pk=event.pk).update(created_at=now - dt.timedelta(minutes=index))

        embedding_batch_mock.return_value = [
            [1.0, 0.0, 0.0],
            [0.96, 0.04, 0.0],
            [0.9, 0.1, 0.0],
            [0.0, 1.0, 0.0],
        ]

        response = self.client.get(
            reverse("editorial-semantic-clusters"),
            {
                "windowDays": 30,
                "minClusterSize": 2,
                "similarityThreshold": 0.8,
                "maxEvents": 50,
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("EditorialSemanticClustersResponse", response.data)
        self.assertEqual(response.data["totalEvents"], 4)
        self.assertEqual(response.data["clusteredEvents"], 3)
        self.assertEqual(response.data["singletonEvents"], 1)
        self.assertEqual(len(response.data["clusters"]), 1)
        self.assertEqual(response.data["clusters"][0]["memberCount"], 3)
        self.assertIn("keywordAggregation", response.data["clusters"][0])
        self.assertIn("topKeywords", response.data["clusters"][0]["keywordAggregation"])

    def test_answer_feedback_persists_success_and_citation_click_signals(self):
        """Feedback endpoint should persist answer-success and citation-click telemetry."""
        answer_response = self.client.post(
            reverse("answer-question"),
            {"question": "How to use NeTEx for exchanging a timetable?"},
            format="json",
            HTTP_X_REQUEST_ID="req-feedback-extended-source",
            **self.auth_headers(),
        )
        request_id = answer_response.data["trace"]["requestId"]

        response = self.client.post(
            reverse("answer-feedback"),
            {
                "requestId": request_id,
                "userLikes": True,
                "userDislikes": False,
                "answerSuccess": True,
                "citationClicksDelta": 2,
            },
            format="json",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerFeedbackResponse", response.data)
        self.assertTrue(response.data["userLikes"])
        self.assertFalse(response.data["userDislikes"])
        self.assertTrue(response.data["answerSuccess"])
        self.assertEqual(response.data["citationClickCount"], 2)

        metrics_response = self.client.get(
            reverse("editorial-queue-metrics"),
            {"windowDays": 30, "slaHours": 72},
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        self.assertEqual(metrics_response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(metrics_response.data["feedbackWindow"]["answerSuccess"], 1)
        self.assertGreaterEqual(metrics_response.data["feedbackWindow"]["citationClicks"], 2)

    def test_answer_does_not_use_faq_for_single_keyword_overlap(self):
        """Ensure FAQ-first does not trigger on weak single-token overlap like only 'NeTEx'."""

        response = self.client.post(
            reverse("answer-question"),
            {
                "question": "How should NeTEx stop assignments be modeled for complex interchanges?",
                "standardsScope": ["NeTEx"],
            },
            format="json",
            HTTP_X_REQUEST_ID="req-faq-single-token-overlap",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("AnswerResponse", response.data)
        self.assertNotEqual(response.data["mode"], "faq")

    def test_editorial_queue_routes_policy_review_to_review_status(self):
        """Ensure policy-review reasons route queue items directly to review status."""
        answer_response = self.client.post(
            reverse("answer-question"),
            {"question": "Explain OpRa operational exchange setup sequence."},
            format="json",
            HTTP_X_REQUEST_ID="req-editorial-source",
            **self.auth_headers(),
        )
        question_event_id = answer_response.data["trace"]["questionEventId"]

        response = self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id,
                "reason": "POLICY_REVIEW",
                "priority": "high",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_matches_schema("EditorialQueueResponse", response.data)
        self.assertTrue(response.data["queued"])
        self.assertEqual(response.data["status"], "in_review")
        self.assertTrue(response.data["queueItemId"])

    def test_editorial_transition_rejects_missing_role(self):
        """Ensure transition requests fail when caller lacks required workflow role."""
        answer_response = self.client.post(
            reverse("answer-question"),
            {"question": "Explain OpRa operational exchange setup sequence."},
            format="json",
            HTTP_X_REQUEST_ID="req-transition-source-1",
            **self.auth_headers(),
        )
        question_event_id = answer_response.data["trace"]["questionEventId"]

        queue_response = self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id,
                "priority": "normal",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        transition_response = self.client.post(
            reverse("editorial-queue-transition"),
            {
                "queueItemId": queue_response.data["queueItemId"],
                "action": "approve",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-transition-forbidden",
            **self.auth_headers(roles=["viewer"]),
        )

        self.assertEqual(transition_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_matches_schema("ErrorResponse", transition_response.data)
        self.assertEqual(transition_response.data["error"]["code"], "TRANSITION_FORBIDDEN")

    def test_editorial_transition_allows_valid_roles_and_records_audit(self):
        """Ensure valid role-based transitions update state and persist audit entries."""
        answer_response = self.client.post(
            reverse("answer-question"),
            {"question": "Explain OpRa operational exchange setup sequence."},
            format="json",
            HTTP_X_REQUEST_ID="req-transition-source-2",
            **self.auth_headers(),
        )
        question_event_id = answer_response.data["trace"]["questionEventId"]

        queue_response = self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id,
                "priority": "normal",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        approve_response = self.client.post(
            reverse("editorial-queue-transition"),
            {
                "queueItemId": queue_response.data["queueItemId"],
                "action": "approve",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-transition-approve",
            **self.auth_headers(roles=["reviewer"]),
        )
        self.assertEqual(approve_response.status_code, status.HTTP_200_OK)
        self.assertEqual(approve_response.data["status"], "approved")

        publish_response = self.client.post(
            reverse("editorial-queue-transition"),
            {
                "queueItemId": queue_response.data["queueItemId"],
                "action": "publish",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-transition-publish",
            **self.auth_headers(roles=["publisher"]),
        )
        self.assertEqual(publish_response.status_code, status.HTTP_200_OK)
        self.assertEqual(publish_response.data["status"], "published")

        self.assertEqual(
            EditorialQueueTransition.objects.filter(
                queue_item__queue_item_id=queue_response.data["queueItemId"]
            ).count(),
            2,
        )

    def test_editorial_publish_persists_faq_for_future_reuse(self):
        """Ensure publish transition stores a FAQ version from the approved answer."""
        answer_response = self.client.post(
            reverse("answer-question"),
            {"question": "How should NeTEx timetable frames be prepared for exchange?"},
            format="json",
            HTTP_X_REQUEST_ID="req-transition-source-faq-publish",
            **self.auth_headers(),
        )
        question_event_id = answer_response.data["trace"]["questionEventId"]
        answer_text = answer_response.data["answer"]

        queue_response = self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id,
                "priority": "normal",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        self.client.post(
            reverse("editorial-queue-transition"),
            {
                "queueItemId": queue_response.data["queueItemId"],
                "action": "approve",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-transition-faq-approve",
            **self.auth_headers(roles=["reviewer"]),
        )
        publish_response = self.client.post(
            reverse("editorial-queue-transition"),
            {
                "queueItemId": queue_response.data["queueItemId"],
                "action": "publish",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-transition-faq-publish",
            **self.auth_headers(roles=["publisher"]),
        )

        self.assertEqual(publish_response.status_code, status.HTTP_200_OK)
        self.assertEqual(publish_response.data["status"], "published")

        published_version = FAQVersion.objects.filter(answer=answer_text, is_published=True).order_by("-id").first()
        self.assertIsNotNone(published_version)
        self.assertTrue(published_version.faq_entry.is_active)
        self.assertIsInstance(published_version.citations, list)
        self.assertGreaterEqual(len(published_version.faq_entry.keyword_tokens), 1)
        self.assertGreaterEqual(FAQEntry.objects.filter(faq_entry_id=published_version.faq_entry.faq_entry_id).count(), 1)

    def test_editorial_transition_rejects_invalid_state_change(self):
        """Ensure impossible transitions return conflict instead of mutating state."""
        answer_response = self.client.post(
            reverse("answer-question"),
            {"question": "Explain OpRa operational exchange setup sequence."},
            format="json",
            HTTP_X_REQUEST_ID="req-transition-source-3",
            **self.auth_headers(),
        )
        question_event_id = answer_response.data["trace"]["questionEventId"]

        queue_response = self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id,
                "reason": "LOW_CONFIDENCE",
                "priority": "normal",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        invalid_response = self.client.post(
            reverse("editorial-queue-transition"),
            {
                "queueItemId": queue_response.data["queueItemId"],
                "action": "publish",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-transition-invalid",
            **self.auth_headers(roles=["publisher"]),
        )

        self.assertEqual(invalid_response.status_code, status.HTTP_409_CONFLICT)
        self.assert_matches_schema("ErrorResponse", invalid_response.data)
        self.assertEqual(invalid_response.data["error"]["code"], "INVALID_STATE_TRANSITION")

    def test_editorial_queue_list_returns_board_items_with_filters(self):
        """Ensure editorial board endpoint returns paginated queue rows and supports filters."""
        answer_response_1 = self.client.post(
            reverse("answer-question"),
            {"question": "Explain OpRa operational exchange setup sequence."},
            format="json",
            HTTP_X_REQUEST_ID="req-board-source-1",
            **self.auth_headers(),
        )
        question_event_id_1 = answer_response_1.data["trace"]["questionEventId"]

        answer_response_2 = self.client.post(
            reverse("answer-question"),
            {"question": "What is NeTEx operational model?"},
            format="json",
            HTTP_X_REQUEST_ID="req-board-source-2",
            **self.auth_headers(),
        )
        question_event_id_2 = answer_response_2.data["trace"]["questionEventId"]

        self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id_1,
                "reason": "LOW_CONFIDENCE",
                "priority": "normal",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id_2,
                "reason": "POLICY_REVIEW",
                "priority": "high",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        response = self.client.get(
            reverse("editorial-queue"),
            {
                "status": "in_review",
                "priority": "high",
                "search": "operational",
                "page": 1,
                "pageSize": 10,
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["page"], 1)
        self.assertEqual(response.data["pageSize"], 10)
        self.assertGreaterEqual(response.data["total"], 1)
        self.assertGreaterEqual(len(response.data["items"]), 1)
        first = response.data["items"][0]
        self.assertEqual(first["status"], "in_review")
        self.assertEqual(first["priority"], "high")
        self.assertIn("question", first)
        self.assertIn("queueItemId", first)

    def test_editorial_queue_list_includes_role_based_allowed_actions(self):
        """Ensure board rows expose only actions permitted for the caller's roles."""
        answer_response = self.client.post(
            reverse("answer-question"),
            {"question": "Explain OpRa operational exchange setup sequence."},
            format="json",
            HTTP_X_REQUEST_ID="req-board-source-roles",
            **self.auth_headers(),
        )
        question_event_id = answer_response.data["trace"]["questionEventId"]

        self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id,
                "priority": "normal",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        reviewer_response = self.client.get(
            reverse("editorial-queue"),
            {"status": "in_review", "page": 1, "pageSize": 10},
            format="json",
            **self.auth_headers(roles=["reviewer"]),
        )
        self.assertEqual(reviewer_response.status_code, status.HTTP_200_OK)
        self.assertIn("reviewer", reviewer_response.data["actorRoles"])
        self.assertGreaterEqual(len(reviewer_response.data["items"]), 1)
        self.assertCountEqual(
            reviewer_response.data["items"][0]["allowedActions"],
            ["approve", "reject"],
        )

        viewer_response = self.client.get(
            reverse("editorial-queue"),
            {"status": "in_review", "page": 1, "pageSize": 10},
            format="json",
            **self.auth_headers(roles=["viewer"]),
        )
        # A role without editorial rights (the anonymous reader, a viewer) does not see the board.
        self.assertEqual(viewer_response.status_code, status.HTTP_403_FORBIDDEN)

    def test_editorial_queue_metrics_returns_kpi_distributions_and_aging(self):
        """Ensure board metrics endpoint returns status and aging aggregates."""
        answer_response_1 = self.client.post(
            reverse("answer-question"),
            {"question": "Explain OpRa operational exchange setup sequence."},
            format="json",
            HTTP_X_REQUEST_ID="req-metrics-source-1",
            **self.auth_headers(),
        )
        question_event_id_1 = answer_response_1.data["trace"]["questionEventId"]

        answer_response_2 = self.client.post(
            reverse("answer-question"),
            {"question": "What is NeTEx semantic definition?"},
            format="json",
            HTTP_X_REQUEST_ID="req-metrics-source-2",
            **self.auth_headers(),
        )
        question_event_id_2 = answer_response_2.data["trace"]["questionEventId"]

        first_response = self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id_1,
                "priority": "normal",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        second_response = self.client.post(
            reverse("editorial-queue"),
            {
                "questionEventId": question_event_id_2,
                "reason": "POLICY_REVIEW",
                "priority": "high",
            },
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        # Force one item older than SLA threshold to validate overdue and aging counts.
        EditorialQueueItem.objects.filter(queue_item_id=first_response.data["queueItemId"]).update(
            created_at=timezone.now() - dt.timedelta(hours=80)
        )
        EditorialQueueItem.objects.filter(queue_item_id=second_response.data["queueItemId"]).update(
            created_at=timezone.now() - dt.timedelta(hours=10)
        )

        response = self.client.get(
            reverse("editorial-queue-metrics"),
            {"windowDays": 30, "slaHours": 72},
            format="json",
            **self.auth_headers(roles=["editor"]),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["windowDays"], 30)
        self.assertEqual(response.data["slaHours"], 72)
        self.assertGreaterEqual(response.data["totalItems"], 2)
        self.assertGreaterEqual(response.data["unresolvedItems"], 2)
        self.assertGreaterEqual(response.data["overdueItems"], 1)
        self.assertGreaterEqual(response.data["byStatus"]["in_review"], 2)
        self.assertGreaterEqual(response.data["byPriority"]["high"], 1)
        self.assertGreaterEqual(response.data["byReason"]["POLICY_REVIEW"], 1)
        self.assertGreaterEqual(response.data["agingBuckets"]["gt72h"], 1)

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.stream_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_stream_sends_status_before_each_slow_step(self, retrieve_mock, stream_mock):
        """The stream must never stay silent through a whole answer: a status event
        goes out at once, before retrieval and the LLM call, and for an LLM
        retry, so proxies in front of the app do not time the request out."""

        retrieve_mock.return_value = (
            [
                {
                    "text": "OpRa operational exchange starts with a subscription request.",
                    "score": 0.84,
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/OpRa",
                    "commitSha": "abc123",
                    "sourcePath": "docs/exchange.md",
                    "chunkId": "chunk-1",
                    "label": "Exchange",
                    "retrievalEventId": "re-test-stream-001",
                }
            ],
            # A low alignment score used to trigger a wider second pass; it no longer does.
            {
                "graphRagVariant": "control",
                "graphExpansionHops": 0,
                "graphExpansionSource": "none",
                "graphConceptIds": [],
                "graphCandidatesAdded": 0,
                "graphEvidenceCount": 0,
                "graphScoreContribution": 0.0,
                "graphProvenanceChainCount": 0,
                "semanticAlignmentScore": 0.2,
                "retrievalLatencyMs": 5.0,
            },
        )

        def fake_stream(**kwargs):
            yield ("status", "retrying")
            yield ("token", "Exchange starts with a subscription request [E1].")
            yield (
                "done",
                {
                    "answer": "Exchange starts with a subscription request [E1].",
                    "confidence": 0.88,
                    "review_required": False,
                    "provider": "openai-compatible",
                    "model": "test-model",
                    "rejected_answer": None,
                    "rejection_reason": None,
                },
            )

        stream_mock.side_effect = fake_stream

        response = self.client.post(
            reverse("answer-question-stream"),
            {
                "question": "Explain OpRa operational exchange setup sequence.",
                "standardsScope": ["OpRa"],
                "generationProfile": "llm-ready",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-stream-status-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = b"".join(response.streaming_content).decode("utf-8")
        events = [json.loads(part[len("data:"):]) for part in body.split("\n\n") if part.startswith("data:")]
        sequence = [event.get("stage", event["type"]) for event in events]

        self.assertEqual(sequence[0], "received")
        self.assertEqual(
            sequence,
            ["received", "retrieving", "generating", "retrying", "token", "done"],
        )
        self.assertEqual(retrieve_mock.call_count, 1)
        self.assertIn("subscription request", events[-1]["answer"]["answer"])

    @override_settings(LLM_ENABLED=True)
    @patch("helpdesk.api.views.stream_answer_llm")
    @patch("helpdesk.api.views.retrieve_chunks_with_trace")
    def test_answer_stream_drops_markers_without_a_citation(self, retrieve_mock, stream_mock):
        """A retry that cites a block never in its prompt ([E20]) is still used; the
        marker must not reach the answer, because no citation backs it."""

        retrieve_mock.return_value = (
            [
                {
                    "text": "OpRa operational exchange starts with a subscription request.",
                    "score": 0.84,
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/OpRa",
                    "commitSha": "abc123",
                    "sourcePath": "docs/exchange.md",
                    "chunkId": "chunk-1",
                    "label": "Exchange",
                    "retrievalEventId": "re-test-stream-001",
                }
            ],
            # A low alignment score used to trigger a wider second pass; it no longer does.
            {
                "graphRagVariant": "control",
                "graphExpansionHops": 0,
                "graphExpansionSource": "none",
                "graphConceptIds": [],
                "graphCandidatesAdded": 0,
                "graphEvidenceCount": 0,
                "graphScoreContribution": 0.0,
                "graphProvenanceChainCount": 0,
                "semanticAlignmentScore": 0.2,
                "retrievalLatencyMs": 5.0,
            },
        )

        def fake_stream(**kwargs):
            yield ("status", "retrying")
            yield ("token", "Exchange starts with a subscription request [E1] and uses a profile [E20].")
            yield (
                "done",
                {
                    "answer": "Exchange starts with a subscription request [E1] and uses a profile [E20].",
                    "confidence": 0.88,
                    "review_required": False,
                    "provider": "openai-compatible",
                    "model": "test-model",
                    "rejected_answer": None,
                    "rejection_reason": None,
                },
            )

        stream_mock.side_effect = fake_stream

        response = self.client.post(
            reverse("answer-question-stream"),
            {
                "question": "Explain OpRa operational exchange setup sequence.",
                "standardsScope": ["OpRa"],
                "generationProfile": "llm-ready",
            },
            format="json",
            HTTP_X_REQUEST_ID="req-stream-status-001",
            **self.auth_headers(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = b"".join(response.streaming_content).decode("utf-8")
        done = [json.loads(part[len("data:"):]) for part in body.split("\n\n") if part.startswith("data:")][-1]
        answer = done["answer"]["answer"]

        self.assertIn("[E1]", answer)
        self.assertNotIn("[E20]", answer)
        self.assertTrue(answer.endswith("uses a profile."), answer)
        self.assertEqual([c["label"] for c in done["answer"]["citations"]], ["E1"])


class DropMarkersWithoutCitationTests(SimpleTestCase):
    """[E#] is the #-th citation; markers past the citation list are removed."""

    def test_markers_past_the_citation_list_are_removed(self):
        from helpdesk.api.views import _drop_markers_without_citation

        citations = [{"label": "E1"}, {"label": "E2"}]
        self.assertEqual(
            _drop_markers_without_citation("A [E1], B [E2] and C [E20]. D [E0].", citations),
            "A [E1], B [E2] and C. D.",
        )

    def test_without_citations_every_marker_is_removed(self):
        from helpdesk.api.views import _drop_markers_without_citation

        self.assertEqual(_drop_markers_without_citation("Nothing to cite [E1].", []), "Nothing to cite.")


class LackSentenceTests(SimpleTestCase):
    def test_sentences_saying_the_evidence_lacks_something_are_removed_next_to_a_block(self):
        from helpdesk.api.views import _without_lack_sentences

        self.assertEqual(
            _without_lack_sentences(
                "The evidence does not contain a Ljubljana Bus Station example, so I cannot show one. A `StopPlace` lists its quays [E3]."
            ),
            "A `StopPlace` lists its quays [E3].",
        )
        self.assertEqual(
            _without_lack_sentences("A `Quay` sits in `quays` [E1]. The evidence does not state a complete list.\n\n```xml\n<Quay/>\n```"),
            "A `Quay` sits in `quays` [E1].\n\n```xml\n<Quay/>\n```",
        )
        self.assertEqual(_without_lack_sentences("Examples fill `LineRef` [E3]."), "Examples fill `LineRef` [E3].")
        self.assertEqual(
            _without_lack_sentences(
                "A lift is a `LiftEquipment` [E2]. The blocks give only these fragments, not a complete stop place example."
            ),
            "A lift is a `LiftEquipment` [E2].",
        )
        # A negative fact about the standard, not about the evidence, stays.
        self.assertEqual(
            _without_lack_sentences("`WheelchairPlaceCapacity` is not required in a `PassengerCapacity` [E1]."),
            "`WheelchairPlaceCapacity` is not required in a `PassengerCapacity` [E1].",
        )

    def test_negation_first_and_doubt_about_the_shown_example_are_removed(self):
        from helpdesk.api.views import _without_lack_sentences

        # Prod req-diag-ferry-0974 (2026-11-11), next to an example that validated.
        self.assertEqual(
            _without_lack_sentences(
                "`FlexibleServiceProperties` appears for on-demand services [E1]. A fully valid XML file for this ferry "
                "service cannot be produced from the evidence alone, so the example fragment shown above should be "
                "checked against the schema before use."
            ),
            "`FlexibleServiceProperties` appears for on-demand services [E1].",
        )
        for sentence in (
            "A complete two-quay StopPlace example cannot be given from the evidence provided.",
            "I cannot name the elements that would hold the seat count from the evidence.",
            "This example may not be fully valid.",
            "The XML above should be checked against the schema before use.",
        ):
            self.assertEqual(_without_lack_sentences(f"A `Quay` sits in `quays` [E1]. {sentence}"), "A `Quay` sits in `quays` [E1].", sentence)

    def test_contrastive_openings_become_plain_statements(self):
        from helpdesk.api.views import _without_lack_sentences

        cases = {
            # Prod req-diag-ferry-0975 (2026-11-11).
            "What the blocks do show is that a `ServiceJourney` carries a `DepartureTime` [E1].":
                "A `ServiceJourney` carries a `DepartureTime` [E1].",
            "What the evidence does show: a service journey can hold a `calls` element [E1].":
                "A service journey can hold a `calls` element [E1].",
            "**What the evidence does show:** Several blocks contain `StopPlace` elements [E1].":
                "Several blocks contain `StopPlace` elements [E1].",
            "What it does show is how a `VehicleType` is classified [E2].": "It shows how a `VehicleType` is classified [E2].",
            "The evidence does show how such a line is built.": "The evidence shows how such a line is built.",
            "The blocks do show how a `Line` carries its public code [E1].": "The blocks show how a `Line` carries its public code [E1].",
        }
        for before, after in cases.items():
            self.assertEqual(_without_lack_sentences(before), after, before)

    def test_other_text_is_left_as_written(self):
        from helpdesk.api.views import _without_lack_sentences

        for sentence in (
            "**What the evidence defines:** The `VehicleType` element is a classification [E1].",
            "Use e.g. the `Line`. what follows stays lower case.",
            "A `Call` does show times [E1].",
        ):
            self.assertEqual(_without_lack_sentences(sentence), sentence)
        self.assertEqual(
            _without_lack_sentences("A `Line` [E1].\n\n```xml\n<!-- what the evidence does show: -->\n```"),
            "A `Line` [E1].\n\n```xml\n<!-- what the evidence does show: -->\n```",
        )

    def test_cited_and_other_negative_sentences_stay(self):
        from helpdesk.api.views import _without_lack_sentences

        for sentence in (
            "A `Call` cannot hold a `Frequency` [E2].",
            "The file must be checked by the NAP [E3].",
            "Each example in the standard must be validated by the publisher [E2].",
            "Validate the XML file against the XSD before publishing it [E1].",
            "A stop cannot be booked with the evidence given [E1].",
        ):
            self.assertEqual(_without_lack_sentences(sentence), sentence)


class NoDraftSurvivedTests(SimpleTestCase):
    """Empty text next to a block from the schema: rejected drafts (fixed text) vs nothing to add (stays empty)."""

    def test_refused_by_the_sentence_check(self):
        self.assertTrue(_no_draft_survived({"answer": "", "sentence_check": {"outcome": "refused"}}, None))

    def test_unvalidated_text_that_was_dropped(self):
        self.assertTrue(_no_draft_survived({"answer": "x", "answer_validated": False}, "dropped text"))

    def test_nothing_to_add_is_not_a_rejection(self):
        self.assertFalse(_no_draft_survived({"answer": "", "answer_validated": True, "rejection_reason": None}, None))

    def test_served_draft_with_removed_sentences_is_not_a_rejection(self):
        self.assertFalse(_no_draft_survived({"answer": "a", "sentence_check": {"outcome": "rewrite with note"}}, None))
