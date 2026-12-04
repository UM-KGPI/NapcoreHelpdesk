from __future__ import annotations

import io
import json
from unittest.mock import patch
from urllib import error

from django.test import SimpleTestCase, override_settings

from helpdesk.services import llm_model_recovery
from helpdesk.services.grounded_generator import generate_answer
from helpdesk.services.llm_generator import (
    _plain_sentence_grounded,
    _validate_citation_grounding,
    COMPOSITION_RULE,
    LLMGenerationError,
    _build_messages,
    _stream_request_chat_completion,
    _validate_no_unsupported_element_purpose_claims,
    _strip_non_evidence_markup,
    _strip_raw_filenames,
    _validate_no_raw_filenames,
    generate_answer_llm,
    question_language,
    stream_answer_llm,
)


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class LLMGeneratorTests(SimpleTestCase):
    def setUp(self):
        # The model-recovery cache is a module-level dict shared across the
        # process; reset it so a correction discovered in one test doesn't
        # leak into the next.
        llm_model_recovery._corrected_model_cache.clear()
        llm_model_recovery._verified_ok_cache.clear()

    def test_build_messages_requests_single_block_verbatim_snippet_when_available(self):
        messages = _build_messages(
            question="Show me a NeTEx XML example for stop points.",
            chunks=[
                {
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc",
                    "sourcePath": "examples/functions/line/NeTEx_01_simple_line.xml",
                    "chunkId": "chunk-1",
                    "text": "<Line id=\"line:1\">...",
                    "score": 0.91,
                }
            ],
            scope=["NeTEx"],
        )

        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("fenced code block", messages[0]["content"])
        self.assertIn("single evidence block", messages[0]["content"])

    def _system_prompt(self, question: str) -> str:
        chunk = {
            "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
            "commitSha": "abc",
            "sourcePath": "xsd/netex_part_1/part1_ifopt/netex_ifopt_stopPlace_version.xsd",
            "chunkId": "chunk-1",
            "text": "StopPlace definition",
            "score": 0.91,
        }
        return _build_messages(question=question, chunks=[chunk], scope=[])[0]["content"]

    def test_definition_question_asks_for_the_definition_first_and_no_code(self):
        for question in ("what is a StopPlace?", "What is a ServiceJourney in NeTEx?", "Define Quay"):
            with self.subTest(question=question):
                prompt = self._system_prompt(question)
                self.assertIn("start with the definition of X", prompt)
                self.assertNotIn("Include a relevant code example", prompt)

    def test_questions_asking_for_structure_or_examples_keep_their_own_instructions(self):
        technical = self._system_prompt("What is the XML structure of a StopPlace?")
        self.assertIn("Include a relevant code example", technical)
        self.assertNotIn("start with the definition of X", technical)

        example = self._system_prompt("Show me a NeTEx XML example for stop points.")
        self.assertIn("single evidence block", example)
        self.assertNotIn("start with the definition of X", example)

    @patch("helpdesk.services.llm_model_recovery.check_gateway_models")
    @patch("helpdesk.services.llm_generator.request.urlopen")
    @patch("helpdesk.services.llm_generator._build_ssl_context")
    @patch("helpdesk.services.llm_generator.settings")
    def test_generate_answer_llm_retries_with_github_token_on_models_401(
        self, settings_mock, ssl_context_mock, urlopen_mock, check_gateway_models_mock
    ):
        # This test is about the 401/GitHub-token fallback, not model-drift
        # preflight resolution -- keep the proactive probe out of the way so
        # it doesn't reach the network or interfere with the urlopen mock.
        check_gateway_models_mock.return_value = {"reachable": False, "modelIds": None, "error": "probe disabled for test"}
        settings_mock.LLM_ENABLED = True
        settings_mock.LLM_PROVIDER = "openai-compatible"
        settings_mock.LLM_API_KEY = "primary-key-without-models-permission"
        settings_mock.GITHUB_API_TOKEN = "github-token-with-models-permission"
        settings_mock.LLM_API_BASE_URL = "https://models.inference.ai.azure.com"
        settings_mock.LLM_TEMPERATURE = 0.0
        settings_mock.LLM_MAX_TOKENS = 220
        settings_mock.LLM_TIMEOUT_SECONDS = 4
        settings_mock.LLM_MODEL = "gpt-4o-mini"
        settings_mock.LLM_VERIFY_SSL = True
        settings_mock.LLM_CA_BUNDLE = ""

        ssl_context_mock.return_value = object()
        unauthorized_body = (
            '{"error":{"code":"unauthorized","message":"The `models` permission is required to access this endpoint"}}'
        ).encode("utf-8")
        urlopen_mock.side_effect = [
            error.HTTPError(
                url="https://models.inference.ai.azure.com/chat/completions",
                code=401,
                msg="Unauthorized",
                hdrs=None,
                fp=io.BytesIO(unauthorized_body),
            ),
            _FakeResponse(
                {
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "message": {
                                "content": "Use ServiceFrame and TimetableFrame with profile validation [E1]."
                            }
                        }
                    ],
                }
            ),
        ]

        result = generate_answer_llm(
            question="How do I exchange timetables in NeTEx?",
            chunks=[
                {
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc",
                    "sourcePath": "README.md",
                    "chunkId": "chunk-1",
                    "text": "Use ServiceFrame and TimetableFrame with profile validation.",
                    "score": 0.88,
                }
            ],
            scope=["NeTEx"],
        )

        self.assertIn("ServiceFrame", result["answer"])
        self.assertEqual(result["model"], "gpt-4o-mini")
        self.assertEqual(urlopen_mock.call_count, 2)
        first_request = urlopen_mock.call_args_list[0].args[0]
        second_request = urlopen_mock.call_args_list[1].args[0]
        self.assertIn("models.inference.ai.azure.com", first_request.full_url)
        self.assertIn("models.inference.ai.azure.com", second_request.full_url)
        self.assertEqual(
            first_request.headers.get("Authorization"),
            "Bearer primary-key-without-models-permission",
        )
        self.assertEqual(
            second_request.headers.get("Authorization"),
            "Bearer github-token-with-models-permission",
        )

    def _key_model_access_denied_error(self, url: str, authorized_model: str) -> error.HTTPError:
        body = (
            '{"error":{"message":"key not allowed to access model. This key can only '
            f"access models=['{authorized_model}']. Tried to access old-model-alias\","
            '"type":"key_model_access_denied","param":"model","code":"403"}}'
        ).encode("utf-8")
        return error.HTTPError(url=url, code=403, msg="Forbidden", hdrs=None, fp=io.BytesIO(body))

    @patch("helpdesk.services.llm_model_recovery.check_gateway_models")
    @patch("helpdesk.services.llm_generator.request.urlopen")
    @patch("helpdesk.services.llm_generator._build_ssl_context")
    @patch("helpdesk.services.llm_generator.settings")
    def test_generate_answer_llm_self_heals_on_model_access_denied_403(
        self, settings_mock, ssl_context_mock, urlopen_mock, check_gateway_models_mock
    ):
        # This test covers the reactive (403-triggered) self-heal path; make
        # the proactive gateway probe report "unreachable" so resolution
        # falls through to it unchanged instead of hitting the network.
        check_gateway_models_mock.return_value = {"reachable": False, "modelIds": None, "error": "probe disabled for test"}
        settings_mock.LLM_ENABLED = True
        settings_mock.LLM_PROVIDER = "openai-compatible"
        settings_mock.LLM_API_KEY = "sk-shared-key"
        settings_mock.GITHUB_API_TOKEN = ""
        settings_mock.LLM_API_BASE_URL = "https://litellm.lhrs.si/v1"
        settings_mock.LLM_TEMPERATURE = 0.0
        settings_mock.LLM_MAX_TOKENS = 220
        settings_mock.LLM_TIMEOUT_SECONDS = 4
        settings_mock.LLM_MODEL = "old-model-alias"
        settings_mock.LLM_VERIFY_SSL = True
        settings_mock.LLM_CA_BUNDLE = ""

        ssl_context_mock.return_value = object()
        url = "https://litellm.lhrs.si/v1/chat/completions"
        urlopen_mock.side_effect = [
            self._key_model_access_denied_error(url, "nvidia/Qwen3.6-35B-A3B-NVFP4"),
            _FakeResponse(
                {
                    "model": "nvidia/Qwen3.6-35B-A3B-NVFP4",
                    "choices": [{"message": {"content": "Use ServiceFrame with profile validation [E1]."}}],
                }
            ),
        ]

        result = generate_answer_llm(
            question="How do I exchange timetables in NeTEx?",
            chunks=[
                {
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc",
                    "sourcePath": "README.md",
                    "chunkId": "chunk-1",
                    "text": "Use ServiceFrame with profile validation.",
                    "score": 0.88,
                }
            ],
            scope=["NeTEx"],
        )

        self.assertIn("ServiceFrame", result["answer"])
        self.assertEqual(urlopen_mock.call_count, 2)
        first_body = json.loads(urlopen_mock.call_args_list[0].args[0].data)
        second_body = json.loads(urlopen_mock.call_args_list[1].args[0].data)
        self.assertEqual(first_body["model"], "old-model-alias")
        self.assertEqual(second_body["model"], "nvidia/Qwen3.6-35B-A3B-NVFP4")

        # A second call should skip straight to the corrected model -- no
        # second 403 round trip -- because the correction is now cached.
        # Echo the chunk's own wording so citation-grounding validation
        # passes cleanly on the first attempt (an unrelated rejection would
        # trigger an internal retry this test isn't mocking a response for).
        urlopen_mock.reset_mock()
        urlopen_mock.side_effect = [
            _FakeResponse(
                {
                    "model": "nvidia/Qwen3.6-35B-A3B-NVFP4",
                    "choices": [{"message": {"content": "Stops are represented as ScheduledStopPoint [E1]."}}],
                }
            ),
        ]
        generate_answer_llm(
            question="How are stops represented in NeTEx?",
            chunks=[
                {
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc",
                    "sourcePath": "README.md",
                    "chunkId": "chunk-1",
                    "text": "Stops are represented as ScheduledStopPoint.",
                    "score": 0.88,
                }
            ],
            scope=["NeTEx"],
        )
        self.assertEqual(urlopen_mock.call_count, 1)
        only_body = json.loads(urlopen_mock.call_args_list[0].args[0].data)
        self.assertEqual(only_body["model"], "nvidia/Qwen3.6-35B-A3B-NVFP4")

    @patch("helpdesk.services.llm_model_recovery.check_gateway_models")
    @patch("helpdesk.services.llm_generator.request.urlopen")
    @patch("helpdesk.services.llm_generator._build_ssl_context")
    def test_stream_request_chat_completion_self_heals_on_model_access_denied_403(
        self, ssl_context_mock, urlopen_mock, check_gateway_models_mock
    ):
        check_gateway_models_mock.return_value = {"reachable": False, "modelIds": None, "error": "probe disabled for test"}
        ssl_context_mock.return_value = object()
        url = "https://litellm.lhrs.si/v1/chat/completions"

        class _FakeStreamResponse:
            def __init__(self, lines: list[bytes]):
                self._lines = lines

            def __iter__(self):
                return iter(self._lines)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        stream_lines = [
            b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n',
            b"data: [DONE]\n",
        ]
        urlopen_mock.side_effect = [
            self._key_model_access_denied_error(url, "nvidia/Qwen3.6-35B-A3B-NVFP4"),
            _FakeStreamResponse(stream_lines),
        ]

        deltas = list(
            _stream_request_chat_completion(
                api_base_url="https://litellm.lhrs.si/v1",
                api_key="sk-shared-key",
                model="old-model-alias",
                timeout_seconds=4,
                temperature=0.0,
                max_tokens=220,
                messages=[{"role": "user", "content": "hi"}],
            )
        )

        self.assertEqual(deltas, ["Hello"])
        self.assertEqual(urlopen_mock.call_count, 2)
        first_body = json.loads(urlopen_mock.call_args_list[0].args[0].data)
        second_body = json.loads(urlopen_mock.call_args_list[1].args[0].data)
        self.assertEqual(first_body["model"], "old-model-alias")
        self.assertEqual(second_body["model"], "nvidia/Qwen3.6-35B-A3B-NVFP4")

    @patch("helpdesk.services.llm_model_recovery.check_gateway_models")
    @patch("helpdesk.services.llm_generator.request.urlopen")
    @patch("helpdesk.services.llm_generator._build_ssl_context")
    @patch("helpdesk.services.llm_generator.settings")
    def test_generate_answer_llm_rejects_fabricated_xml_example(
        self, settings_mock, ssl_context_mock, urlopen_mock, check_gateway_models_mock
    ):
        check_gateway_models_mock.return_value = {"reachable": False, "modelIds": None, "error": "probe disabled for test"}
        settings_mock.LLM_ENABLED = True
        settings_mock.LLM_PROVIDER = "openai-compatible"
        settings_mock.LLM_API_KEY = "test-key"
        settings_mock.LLM_API_BASE_URL = "https://llm.example.test"
        settings_mock.LLM_TEMPERATURE = 0.0
        settings_mock.LLM_MAX_TOKENS = 500
        settings_mock.LLM_TIMEOUT_SECONDS = 10
        settings_mock.LLM_MODEL = "test-model"
        settings_mock.LLM_VERIFY_SSL = True
        settings_mock.LLM_CA_BUNDLE = ""

        ssl_context_mock.return_value = object()
        urlopen_mock.return_value = _FakeResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": (
                                "Here is an example.\n\n"
                                "```xml\n"
                                "<Network>\n"
                                "  <StopPlace id=\"stop_place_001\">\n"
                                "    <Name>Stop Place A</Name>\n"
                                "  </StopPlace>\n"
                                "  <Route id=\"route_001\"/>\n"
                                "</Network>\n"
                                "```"
                            )
                        }
                    }
                ]
            }
        )

        with self.assertRaises(LLMGenerationError):
            generate_answer_llm(
                question="Show me a NeTEx XML example for a simple line with stop points.",
                chunks=[
                    {
                        "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                        "commitSha": "abc",
                        "sourcePath": "examples/functions/line/NeTEx_01_simple_line.xml",
                        "chunkId": "chunk-1",
                        "text": (
                            "<Line id=\"line:1\">\n"
                            "  <Name>Simple line</Name>\n"
                            "</Line>\n"
                            "<ScheduledStopPoint id=\"ssp:1\">\n"
                            "  <Name>Alpha</Name>\n"
                            "</ScheduledStopPoint>"
                        ),
                        "score": 0.91,
                    }
                ],
                scope=["NeTEx"],
            )

    def test_generate_answer_for_structured_example_request_refuses_to_invent_xml(self):
        result = generate_answer(
            question="Show me a NeTEx XML example for a simple line with stop points.",
            chunks=[
                {
                    "text": "Simple line XML example with stop points, StopPlace and ScheduledStopPoint via PassengerStopAssignment.",
                    "score": 0.82,
                    "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                    "commitSha": "abc123",
                    "sourcePath": "examples/functions/line/NeTEx_01_simple_line.xml",
                    "chunkId": "chunk-1",
                    "label": "NeTEx_01_simple_line.xml",
                }
            ],
        )

        # Should list available examples instead of inventing XML
        self.assertIn("Yes, the following examples are available", result["answer"])
        self.assertIn("[E1]", result["answer"])
        self.assertIn("NeTEx_01_simple_line.xml", result["answer"])
        # Should not invent/fabricate XML structures
        self.assertNotIn("<", result["answer"])


    @override_settings(LLM_ENABLED=True, LLM_PROVIDER="openai-compatible", LLM_API_BASE_URL="https://llm.example.test", LLM_STREAMING=True,
                       ANSWER_CHECK_BY_SENTENCE_ENABLED=False)
    @patch("helpdesk.services.llm_generator._validate_grounded_example_output")
    @patch("helpdesk.services.llm_generator._validate_answer_language")
    @patch("helpdesk.services.llm_generator._validate_generated_answer")
    @patch("helpdesk.services.llm_generator._stream_request_chat_completion")
    def test_stream_answer_signals_status_before_validation_retry(
        self, stream_mock, validate_mock, _language_mock, _example_mock
    ):
        """A rejected first answer means a second full LLM call; the generator says so
        before making it, so the caller can keep the client connection active."""
        stream_mock.side_effect = [iter(["First answer."]), iter(["Retry answer [E1]."])]
        validate_mock.side_effect = [LLMGenerationError("not grounded"), None]

        events = list(
            stream_answer_llm(
                question="How do I exchange timetables in NeTEx?",
                chunks=[
                    {
                        "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
                        "commitSha": "abc",
                        "sourcePath": "docs/timetables.md",
                        "chunkId": "chunk-1",
                        "text": "Timetables are exchanged in a TimetableFrame.",
                        "score": 0.9,
                    }
                ],
                scope=["NeTEx"],
            )
        )

        self.assertEqual(events[0], ("status", "retrying"))
        self.assertEqual(stream_mock.call_count, 2)
        self.assertEqual(events[-1][0], "done")
        self.assertEqual(events[-1][1]["answer"], "Retry answer [E1].")


class ElementPurposeClaimValidationTests(SimpleTestCase):
    def _chunks(self):
        return [
            {
                "sourcePath": "xsd/netex_part_2/part2_journeyTimes/netex_serviceJourney_version.xsd",
                "docType": "schema",
                "text": "TemplateServiceJourney: a vehicle journey with frequencies.",
            },
            {
                "sourcePath": "xsd/netex_part_2/part2_journeyTimes/netex_flexibleService_version.xsd",
                "docType": "schema",
                "text": "FlexibleServiceProperties describes a flexible/demand-responsive service and BookingArrangements.",
            },
            {
                "sourcePath": "examples/functions/timetable/Netex_05.2_Bus_TemplateTimetable_RhythmicalFrequency.xml",
                "docType": "example",
                "text": "<TemplateServiceJourney><TimeDemandTypeRef ref=\"hde:TDT_45\"/></TemplateServiceJourney>",
            },
        ]

    def test_rejects_purpose_claim_grounded_only_in_an_example_chunk(self):
        answer = (
            "The <TimeDemandTypeRef> element is used to indicate that the service operates "
            "on demand [E3]."
        )
        with self.assertRaises(LLMGenerationError):
            _validate_no_unsupported_element_purpose_claims(answer=answer, chunks=self._chunks())

    def test_allows_purpose_claim_grounded_in_a_schema_chunk(self):
        answer = "`FlexibleServiceProperties` is used to indicate demand-responsive service [E2]."
        # Should not raise.
        _validate_no_unsupported_element_purpose_claims(answer=answer, chunks=self._chunks())

    def test_allows_mention_without_a_purpose_claim(self):
        answer = "The example [E3] contains a `TimeDemandTypeRef` element referencing `hde:TDT_45`."
        # Should not raise - no purpose/meaning verb attached to the element.
        _validate_no_unsupported_element_purpose_claims(answer=answer, chunks=self._chunks())

    def test_allows_definition_claim_for_element_the_definition_chunk_actually_names(self):
        answer = "`TemplateServiceJourney` is used to represent a vehicle journey with frequencies [E1]."
        # Should not raise - [E1] is a schema chunk that contains the element name.
        _validate_no_unsupported_element_purpose_claims(answer=answer, chunks=self._chunks())

    def test_allows_purpose_claim_when_definition_is_elsewhere_in_evidence_not_the_sentence_citation(self):
        # The sentence cites the example [E3] (where the XML snippet comes from), but a
        # definitional chunk for FlexibleServiceProperties exists elsewhere in the full
        # evidence set ([E2]). This must be accepted — the definition doesn't have to be
        # among this specific sentence's own citations.
        answer = "`FlexibleServiceProperties` is used to indicate demand-responsive service [E3]."
        # Should not raise.
        _validate_no_unsupported_element_purpose_claims(answer=answer, chunks=self._chunks())

    def test_still_rejects_when_no_evidence_block_anywhere_defines_the_element(self):
        # TimeDemandTypeRef has no definitional chunk anywhere in the evidence set (only
        # the example [E3] mentions it) - this must stay rejected regardless of which
        # citation the sentence uses.
        answer = (
            "The `TimeDemandTypeRef` element is used to indicate that the service operates "
            "on demand [E3]."
        )
        with self.assertRaises(LLMGenerationError):
            _validate_no_unsupported_element_purpose_claims(answer=answer, chunks=self._chunks())

    def test_fenced_code_block_elements_do_not_leak_into_a_neighboring_sentence(self):
        # A verbatim XML snippet has no sentence-ending punctuation between its tags, so
        # without stripping the fence first, every tag inside it bleeds into whatever
        # prose sentence surrounds it. None of these child elements (DepartureTime,
        # dayTypes, Arrival, ...) have definitions in this evidence set, so if they leaked
        # in, this would wrongly raise.
        answer = (
            "The TemplateServiceJourney is defined as a vehicle journey with frequencies [E1], "
            "and the following snippet is used to show its structure:\n"
            "```xml\n"
            "<TemplateServiceJourney>\n"
            "    <DepartureTime>10:20:00.0Z</DepartureTime>\n"
            "    <dayTypes><DayTypeRef ref=\"hde:DT_01\"/></dayTypes>\n"
            "    <calls><Call><Arrival><ForAlighting>false</ForAlighting></Arrival></Call></calls>\n"
            "</TemplateServiceJourney>\n"
            "```\n"
            "This matches the example in [E3]."
        )
        # Should not raise - the purpose claim ("is used to show its structure") is about
        # the snippet itself, not about the untagged child elements inside the fence.
        _validate_no_unsupported_element_purpose_claims(answer=answer, chunks=self._chunks())

    def test_retry_feedback_asks_to_cite_definition_and_keep_snippet_not_drop_content(self):
        from helpdesk.services.llm_generator import _append_feedback_message

        messages = _append_feedback_message(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
            rejected_answer="The `TimeDemandTypeRef` element is used to indicate demand [E3].",
            error_msg=(
                "Sentence attributes a purpose/meaning to element(s) ['TimeDemandTypeRef'] but no "
                "evidence block defines them: '...'. An element's name is not its definition — do "
                "not infer what an element means or is used for unless some evidence block actually "
                "defines it."
            ),
        )
        feedback_text = messages[-1]["content"]
        self.assertIn("Check EVERY evidence block", feedback_text)
        self.assertIn("KEEP any verbatim XML snippet", feedback_text)
        self.assertNotIn("either omit that claim", feedback_text)


class UnwrapJsonAnswerTests(SimpleTestCase):
    """Production showed {': ': '...'} as an answer: a JSON response with an
    unexpected key fell through to str(dict), which the UI rendered verbatim."""

    def test_answer_field_is_returned(self):
        from helpdesk.services.llm_generator import _unwrap_json_answer

        self.assertEqual(_unwrap_json_answer('{"answer": "LineRef.", "citations_used": ["E1"]}'), "LineRef.")

    def test_unexpected_key_returns_the_prose_not_the_dict(self):
        from helpdesk.services.llm_generator import _unwrap_json_answer

        result = _unwrap_json_answer('{": ": "The element is LineRef [E1].", "citations_used": "E1"}')

        self.assertEqual(result, "The element is LineRef [E1].")
        self.assertFalse(result.startswith("{"))

    def test_json_without_any_text_value_is_rejected_not_shown(self):
        from helpdesk.services.llm_generator import _unwrap_json_answer

        with self.assertRaises(LLMGenerationError):
            _unwrap_json_answer('{"citations_used": ["E1"]}')

    def test_malformed_json_with_an_intact_answer_field_returns_the_answer(self):
        from helpdesk.services.llm_generator import _unwrap_json_answer

        text = '{"answer": "Use \\"StopPlace\\" with quays [E1].\\nSee [E2].", "citations_used": [1,}'
        self.assertEqual(_unwrap_json_answer(text), 'Use "StopPlace" with quays [E1].\nSee [E2].')

    def test_malformed_json_is_rejected_not_shown(self):
        """Production showed '{": ": "Based on ... xmlns:netex=", "http://...' verbatim."""
        from helpdesk.services.llm_generator import _unwrap_json_answer

        text = '{": ": "Based on the evidence [E1], the attribute `xmlns:netex=", "http://www.netex.org.uk/netex` is declared [E4].'
        with self.assertRaises(LLMGenerationError):
            _unwrap_json_answer(text)

    def test_answer_broken_by_an_unescaped_quote_is_rejected_not_cut_short(self):
        from helpdesk.services.llm_generator import _unwrap_json_answer

        with self.assertRaises(LLMGenerationError):
            _unwrap_json_answer('{"answer": "The "quoted" element [E1].", "citations_used": [1]')

    def test_plain_text_is_unchanged(self):
        from helpdesk.services.llm_generator import _unwrap_json_answer

        self.assertEqual(_unwrap_json_answer("Plain prose."), "Plain prose.")


class StripRawFilenamesTests(SimpleTestCase):
    CHUNKS = [
        {
            "sourcePath": "examples/ws_siri_request/siri_generic/exa_dataReceived_response.xml",
            "text": '<Siri xsi:schemaLocation="http://www.siri.org.uk/siri ../../../xsd/NeTEx_siri_SG.xsd">',
        }
    ]

    def test_basename_named_by_chunk_text_is_kept(self):
        answer = "its schema location points to a file named NeTEx_siri_SG.xsd [E2], so it is checked."
        self.assertEqual(_strip_raw_filenames(answer, self.CHUNKS), answer)

    def test_path_named_by_chunk_text_is_kept_whole(self):
        answer = "its schemaLocation is ../../../xsd/NeTEx_siri_SG.xsd [E2]."
        self.assertEqual(_strip_raw_filenames(answer, self.CHUNKS), answer)

    def test_path_without_leading_segments_matches_text_path(self):
        answer = "see xsd/NeTEx_siri_SG.xsd [E2]."
        self.assertEqual(_strip_raw_filenames(answer, self.CHUNKS), answer)

    def test_invented_name_is_still_removed(self):
        out = _strip_raw_filenames("see invented_file.xml [E2] and other.xsd.", self.CHUNKS)
        self.assertNotIn("invented_file.xml", out)
        self.assertNotIn("other.xsd", out)

    def test_removed_path_leaves_no_relative_fragment(self):
        out = _strip_raw_filenames("it is ../../../xsd/made_up.xsd [E2] and ./local/made_up.xml [E1].", self.CHUNKS)
        self.assertNotIn("../", out)
        self.assertNotIn("./", out)
        self.assertNotIn("made_up", out)

    def test_path_with_other_folder_for_text_file_is_removed(self):
        out = _strip_raw_filenames("see other/dir/NeTEx_siri_SG.xsd [E2].", self.CHUNKS)
        self.assertNotIn("NeTEx_siri_SG", out)

    def test_source_path_basename_still_kept(self):
        answer = "the file exa_dataReceived_response.xml [E1] shows it."
        self.assertEqual(_strip_raw_filenames(answer, self.CHUNKS), answer)

    def test_fenced_code_block_untouched(self):
        answer = "text\n```xml\n<a href=\"../../nowhere/x.xsd\"/>\n```\nend"
        self.assertEqual(_strip_raw_filenames(answer, self.CHUNKS), answer)


class ValidateRawFilenamesTests(SimpleTestCase):
    """The validator accepts exactly what the strip keeps (one shared allowlist)."""

    CHUNKS = [
        {
            "sourcePath": "examples/ws_siri_request/siri_generic/exa_dataReady_response.xml",
            "text": '<Siri xsi:schemaLocation="http://www.siri.org.uk/siri ../../../xsd/NeTEx_siri_SG.xsd">',
        }
    ]

    def _accepts(self, answer):
        try:
            _validate_no_raw_filenames(answer=answer, chunks=self.CHUNKS)
        except LLMGenerationError:
            return False
        return True

    def test_prod_case_path_named_only_by_chunk_text_passes(self):
        _validate_no_raw_filenames(
            answer="The example points to ../../../xsd/NeTEx_siri_SG.xsd in its schemaLocation [E1].",
            chunks=self.CHUNKS,
        )

    def test_url_run_into_text_path_passes(self):
        # The model dropped the space between the namespace URL and the relative path.
        self.assertTrue(
            self._accepts(
                'Its schema location is `xsi:schemaLocation="http://www.siri.org.uk/siri../../../xsd/NeTEx_siri_SG.xsd"` [E1].'
            )
        )

    def test_dot_segments_do_not_admit_other_folders(self):
        self.assertFalse(self._accepts("It is other/dir/NeTEx_siri_SG.xsd [E1]."))
        self.assertFalse(self._accepts("It is other/../dir/NeTEx_siri_SG.xsd [E1]."))
        self.assertFalse(self._accepts("It is example.org/ns../../../xsd/made_up.xsd [E1]."))

    def test_name_found_only_in_chunk_text_passes(self):
        self.assertTrue(self._accepts("It names NeTEx_siri_SG.xsd [E1]."))

    def test_invented_name_is_rejected(self):
        self.assertFalse(self._accepts("It names invented_file.xsd [E1]."))

    def test_strip_keeps_name_iff_validator_accepts(self):
        cases = [
            "It names NeTEx_siri_SG.xsd [E1].",
            "It points to ../../../xsd/NeTEx_siri_SG.xsd [E1].",
            "It points to xsd/NeTEx_siri_SG.xsd [E1].",
            "It points to other/dir/NeTEx_siri_SG.xsd [E1].",
            "It is in exa_dataReady_response.xml [E1].",
            "It is in elsewhere/exa_dataReady_response.xml [E1].",
            "It names invented_file.xsd [E1].",
            "It points to ../../made_up/invented_file.xml [E1].",
            "Plain prose without a file [E1].",
        ]
        for answer in cases:
            with self.subTest(answer=answer):
                kept = _strip_raw_filenames(answer, self.CHUNKS) == answer
                self.assertEqual(kept, self._accepts(answer))


class StripNonEvidenceMarkupTests(SimpleTestCase):
    """Only [E#] markers are citations; other markers and emptied code spans are removed."""

    def test_candidate_index_markers_and_empty_code_spans_are_removed(self):
        answer = "references to XSD schema files (such as `` [C12], [C15] and `` [E1], [E2])."
        self.assertEqual(
            _strip_non_evidence_markup(answer),
            "references to XSD schema files (such as and [E1], [E2]).",
        )

    def test_evidence_markers_and_real_code_spans_are_kept(self):
        answer = "The attribute `xsi:schemaLocation` pointing to `` [E1]. See [C3]."
        self.assertEqual(
            _strip_non_evidence_markup(answer),
            "The attribute `xsi:schemaLocation` pointing to [E1]. See.",
        )

    def test_code_blocks_and_double_backtick_spans_are_untouched(self):
        answer = 'Code:\n```xml\n<a ref="[C1]">``</a>\n```\nKeep ``a `b` c`` [E1].'
        self.assertEqual(_strip_non_evidence_markup(answer), answer)

    def test_a_citation_repeated_in_a_row_is_kept_once(self):
        answer = "SIRI is a CEN standard [E1] [E1]. It covers stops [E2][E2][E2] and lines [E1] [E12]."
        self.assertEqual(
            _strip_non_evidence_markup(answer),
            "SIRI is a CEN standard [E1]. It covers stops [E2] and lines [E1] [E12].",
        )


class StreamMalformedJsonTests(SimpleTestCase):
    """A malformed JSON answer is retried, and a malformed retry falls back instead of being shown."""

    CHUNKS = [
        {
            "repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx",
            "commitSha": "abc",
            "sourcePath": "docs/timetables.md",
            "chunkId": "chunk-1",
            "text": "Timetables are exchanged in a TimetableFrame.",
            "score": 0.9,
        }
    ]
    BROKEN = '{": ": "Timetables use a frame, see `xmlns:netex=", "http://www.netex.org.uk/netex` [E1].'

    def _events(self, responses):
        with override_settings(LLM_ENABLED=True, LLM_PROVIDER="openai-compatible", LLM_API_BASE_URL="https://llm.example.test", LLM_STREAMING=True), \
                patch("helpdesk.services.llm_generator._stream_request_chat_completion", side_effect=[iter([r]) for r in responses]), \
                patch("helpdesk.services.llm_generator._validate_generated_answer"), \
                patch("helpdesk.services.llm_generator._validate_answer_language"), \
                patch("helpdesk.services.llm_generator._validate_grounded_example_output"):
            return list(stream_answer_llm(question="How are timetables exchanged in NeTEx?", chunks=self.CHUNKS, scope=["NeTEx"]))

    def test_malformed_first_answer_is_retried(self):
        events = self._events([self.BROKEN, '{"answer": "Timetables are exchanged in a TimetableFrame [E1]."}'])

        self.assertEqual(events[0], ("status", "retrying"))
        self.assertEqual(events[-1][1]["answer"], "Timetables are exchanged in a TimetableFrame [E1].")

    def test_malformed_retry_raises_so_the_caller_falls_back(self):
        with self.assertRaises(LLMGenerationError):
            self._events([self.BROKEN, self.BROKEN])


@override_settings(LLM_API_BASE_URL="http://llm.test/v1", LLM_API_KEY="", LLM_MODEL="m")
class QuestionLanguageTests(SimpleTestCase):
    """Short questions keep too few words for the detector once schema names are removed;
    the LLM names their language so the answer prompt can require it."""

    def _llm_says(self, content: str):
        return patch(
            "helpdesk.services.llm_generator._request_chat_completion",
            return_value={"choices": [{"message": {"content": content}}]},
        )

    def test_a_long_detectable_question_does_not_call_the_llm(self):
        # Short non-English detections are confirmed by the LLM (MIN_TRUSTED_DETECTION_WORDS); long ones are not.
        with self._llm_says('{"language": "English"}') as llm:
            self.assertEqual(
                question_language("Wofür wird SIRI im öffentlichen Verkehr verwendet und wer setzt es ein?"), "German"
            )
        llm.assert_not_called()

    def test_a_short_question_gets_its_language_from_the_llm(self):
        with self._llm_says('{"language": "German"}') as llm:
            language = question_language("Wie verwendet SIRI NeTEx?")
        self.assertEqual(language, "German")
        self.assertEqual(llm.call_args.kwargs["messages"][-1]["content"], "Wie verwendet SIRI NeTEx?")
        self.assertIn("Respond in German.", _build_messages(
            question="Wie verwendet SIRI NeTEx?", chunks=[], scope=[], detected_language=language
        )[0]["content"])

    def test_the_first_json_object_counts_and_the_classifier_model_is_used(self):
        reply = '{"evidence": "Ali, zamude", "language": "Slovenian"} Wait, {"language": "Croatian"}'
        with self._llm_says(reply) as llm, self.settings(LANGUAGE_CLASSIFIER_MODEL="claude-sonnet-5-5"):
            self.assertEqual(question_language("Kako SIRI opisuje zamude?"), "Slovenian")
        self.assertEqual(llm.call_args.kwargs["model"], "claude-sonnet-5-5")

    def test_an_unknown_name_or_a_failed_call_keeps_the_generic_instruction(self):
        with self._llm_says('{"language": "Klingon"}'):
            self.assertIsNone(question_language("Wie verwendet SIRI NeTEx?"))
        with patch("helpdesk.services.llm_generator._request_chat_completion", side_effect=OSError("down")):
            self.assertIsNone(question_language("Wie verwendet SIRI NeTEx?"))


class EvidenceAnswersQuestionTests(SimpleTestCase):
    """The model's verdict on its own answer, read from the JSON it returns (language-independent)."""

    def test_reads_the_verdict_from_the_json_response(self):
        from helpdesk.services.llm_generator import _evidence_answers_question

        self.assertIs(
            _evidence_answers_question('{"answer": "Die Evidenz enthält keine Definition.", "evidence_answers_question": false}'),
            False,
        )
        self.assertIs(_evidence_answers_question('{"answer": "LineRef [E1].", "evidence_answers_question": true}'), True)

    def test_recovers_the_verdict_from_malformed_json(self):
        from helpdesk.services.llm_generator import _evidence_answers_question

        self.assertIs(_evidence_answers_question('{"answer": "an "unescaped" quote", "evidence_answers_question": false}'), False)

    def test_no_verdict_is_none(self):
        from helpdesk.services.llm_generator import _evidence_answers_question

        self.assertIsNone(_evidence_answers_question('{"answer": "LineRef [E1].", "citations_used": ["E1"]}'))
        self.assertIsNone(_evidence_answers_question("Plain prose answer [E1]."))
        self.assertIsNone(_evidence_answers_question('{"answer": "x", "evidence_answers_question": "no"}'))

    def test_prompt_asks_for_the_verdict(self):
        prompt = _build_messages(
            question="What is a SituationRecord?",
            chunks=[{"repositoryUrl": "r", "commitSha": "c", "sourcePath": "p", "chunkId": "1", "text": "t", "score": 0.9}],
            scope=[],
        )[0]["content"]
        self.assertIn('"evidence_answers_question": true', prompt)
        self.assertIn("do not answer the question at all", prompt)


class AnswerCompositionPromptTests(SimpleTestCase):
    CHUNK = {"repositoryUrl": "r", "commitSha": "c", "sourcePath": "a.xsd", "chunkId": "1", "text": "t"}

    def _messages(self):
        return _build_messages(question="What is X?", chunks=[self.CHUNK], scope=[], detected_language="en")

    @override_settings(ANSWER_COMPOSITION_ENABLED=True)
    def test_rules_are_the_last_instructions_before_the_answer(self):
        user_prompt = self._messages()[1]["content"]
        self.assertIn(COMPOSITION_RULE, user_prompt)
        self.assertLess(user_prompt.index(COMPOSITION_RULE), user_prompt.index("Write your answer:"))

    @override_settings(ANSWER_COMPOSITION_ENABLED=True)
    def test_element_names_only_for_the_question_subject(self):
        system_prompt = self._messages()[0]["content"]
        self.assertIn("that the evidence gives for the question's subject", system_prompt)
        self.assertNotIn("Do NOT paraphrase", system_prompt)

    @override_settings(ANSWER_COMPOSITION_ENABLED=False)
    def test_off_restores_the_previous_prompt(self):
        system_prompt, user_prompt = (message["content"] for message in self._messages())
        self.assertNotIn("ANSWER COMPOSITION", user_prompt)
        self.assertIn("6. Do NOT paraphrase or infer beyond what is explicitly stated in the evidence", system_prompt)
        self.assertIn("   - Specific attribute names (e.g., scheduleRelationship, time)", system_prompt)


class PlainSentenceGroundingTests(SimpleTestCase):
    DEFINITION = {
        "sourcePath": "xsd/netex_part_1/part1_networkDescription/netex_route_version.xsd",
        "text": "Concept definition: FerryCrossing. Definition: A special waterway aimed at supporting the transport "
        "of passengers, vehicles or other cargo/freight across a water body.",
    }
    OTHER = {
        "sourcePath": "xsd/netex_part_2/part2_journeyTimes/netex_vehicleJourney_version.xsd",
        "text": "Elements for a VEHICLE JOURNEY. Departure time of the journey at its first point.",
    }

    def test_a_definition_in_plain_words_is_grounded(self):
        sentence = "A ferry crossing is defined as a special waterway aimed at supporting the transport of passengers [E1]."
        self.assertTrue(_plain_sentence_grounded(sentence, [self.DEFINITION]))
        _validate_citation_grounding(sentence, [self.DEFINITION])  # no longer rejected as unspecific

    def test_the_same_sentence_citing_another_block_is_not(self):
        sentence = "A ferry crossing is defined as a special waterway aimed at supporting the transport of passengers [E1]."
        self.assertFalse(_plain_sentence_grounded(sentence, [self.OTHER]))
        with self.assertRaises(LLMGenerationError):
            _validate_citation_grounding(sentence, [self.OTHER])

    def test_shared_words_without_a_shared_word_run_are_not_enough(self):
        sentence = "Every special vehicle may transport passengers across water [E1]."
        self.assertFalse(_plain_sentence_grounded(sentence, [self.DEFINITION]))

    def test_a_loose_paraphrase_is_not(self):
        sentence = "It offers boats so people can get over a lake or a river [E1]."
        self.assertFalse(_plain_sentence_grounded(sentence, [self.DEFINITION]))



class InflectedNameGroundingTests(SimpleTestCase):
    EXAMPLE = {
        "sourcePath": "examples/functions/timetable/Netex_09.2_Bus_SimpleTimetable_Slovenia.xml",
        "text": "<Description>a simple bus timetable (from Slovenia) for a linear route in NeTex XML</Description>",
    }
    SENTENCE = "Dokazi vsebujejo primer voznega reda iz Slovenije: datoteka je označena kot primer za Slovenijo [E1]."

    def test_an_inflected_name_in_a_non_english_answer_is_found_by_its_stem(self):
        _validate_citation_grounding(self.SENTENCE, [self.EXAMPLE], inflected=True)

    def test_english_answers_and_identifiers_are_compared_as_written(self):
        with self.assertRaises(LLMGenerationError):
            _validate_citation_grounding(self.SENTENCE, [self.EXAMPLE])
        # An identifier is not inflected: TimetableFrameRef is not grounded by TimetableFrame.
        with self.assertRaises(LLMGenerationError):
            _validate_citation_grounding(
                "Primer vsebuje TimetableFrameRef [E1].", [{"sourcePath": "x.xml", "text": "<TimetableFrame/>"}], inflected=True
            )
        # A name sharing only its first letters with the block's word is not found: Slovakia is not Slovenia.
        with self.assertRaises(LLMGenerationError):
            _validate_citation_grounding("Primer je iz Slovakije [E1].", [self.EXAMPLE], inflected=True)


class GeneratedExamplePromptTests(SimpleTestCase):
    QUESTION = "Show me a NeTEx example for Ljubljana Bus Station with two quays"
    CHUNK = {"repositoryUrl": "https://github.com/TransmodelEcosystem/NeTEx", "commitSha": "abc",
             "sourcePath": "examples/stop.xml", "chunkId": "c1", "text": "<StopPlace><quays><Quay/></quays></StopPlace>"}

    def test_rule_replaces_the_quote_only_example_rule(self):
        from helpdesk.services.llm_generator import _build_messages, generated_example_rule

        elements = ["SiteFrame", "StopPlace", "Quay"]
        system, user = (m["content"] for m in _build_messages(self.QUESTION, [self.CHUNK], example_elements=elements))
        self.assertTrue(user.endswith(generated_example_rule(elements) + "\n\nWrite your answer:"))
        with_fragment = _build_messages(self.QUESTION, [self.CHUNK], example_elements=elements, example_fragment="<SiteFrame/>")[1]["content"]
        self.assertIn("```xml\n<SiteFrame/>\n```", with_fragment)
        self.assertIn("It uses these elements: SiteFrame, StopPlace, Quay.", user)
        self.assertIn('return exactly: {"answer": ""', user)
        self.assertNotIn("Never synthesize or invent examples", system)

        system, user = (m["content"] for m in _build_messages(self.QUESTION, [self.CHUNK]))
        self.assertNotIn("EXAMPLE ALREADY SHOWN", user)
        self.assertIn("Never synthesize or invent examples", system)

    @override_settings(LLM_ENABLED=True, LLM_PROVIDER="openai-compatible", LLM_API_BASE_URL="http://llm", LLM_API_KEY="k")
    def test_an_empty_answer_next_to_an_example_is_nothing_to_add(self):
        from unittest.mock import patch

        from helpdesk.services import llm_generator

        reply = {"choices": [{"message": {"content": '{"answer": "", "citations_used": [], "evidence_answers_question": true}'}}]}
        with patch.object(llm_generator, "_request_chat_completion", return_value=reply), patch.object(
            llm_generator, "question_language", return_value="en"
        ):
            result = llm_generator.generate_answer_llm(self.QUESTION, [dict(self.CHUNK, score=0.9)], example_elements=["Quay"])
        self.assertEqual(result["answer"], "")
        self.assertTrue(result["answer_validated"])
        self.assertFalse(result["review_required"])
        self.assertEqual(result["confidence"], 0.9)


class ValidatorFalsePositiveTests(SimpleTestCase):
    """Sentences rejected on 2026-11-09 that state facts (prod/dev lift and two-quay answers), next to the
    claims that must stay rejected."""

    EXAMPLE = {"sourcePath": "examples/x.xml", "docType": "example", "text": "<Quay><Covered>indoors</Covered></Quay>"}

    def test_values_and_noun_uses_are_not_purpose_claims(self):
        from helpdesk.services.llm_generator import _validate_no_unsupported_element_purpose_claims

        for sentence in (
            "Each `Quay` has a `Name`, a `Covered` value (both are `indoors`), and `BoardingUse` and `AlightingUse` flags [E1].",
            "The means of calling a lift, such as button height, is a separate concept, `LiftCallEquipment` [E1].",
            "The quay sets `Covered` to `indoors` [E1].",
        ):
            _validate_no_unsupported_element_purpose_claims(answer=sentence, chunks=[self.EXAMPLE])

    def test_verb_uses_stay_purpose_claims(self):
        from helpdesk.services.llm_generator import LLMGenerationError, _validate_no_unsupported_element_purpose_claims

        for sentence in (
            "`AlightingUse` flags whether passengers may leave the vehicle [E1].",
            "`TimeDemandTypeRef` marks the service as on demand [E1].",
            "`Covered` indicates whether the quay has a roof [E1].",
            "`Covered` is used to show the roof [E1].",
        ):
            with self.assertRaises(LLMGenerationError, msg=sentence):
                _validate_no_unsupported_element_purpose_claims(answer=sentence, chunks=[self.EXAMPLE])

    def test_a_transmodel_definition_counts_as_a_definition(self):
        from helpdesk.services.llm_generator import _element_has_definition_in_evidence
        from helpdesk.services.ontology_evidence import format_definitions_as_chunks

        chunks = format_definitions_as_chunks(
            [{"concept": "https://w3id.org/transmodel/LIFT_CALL_EQUIPMENT", "pref_label": "LIFT CALL EQUIPMENT",
              "definition": "Specialisation of PLACE ACCESS EQUIPMENT for LiftCallEquipment, button height."}]
        )
        self.assertTrue(chunks)
        self.assertTrue(_element_has_definition_in_evidence("LiftCallEquipment", chunks))

    def test_quoting_the_shown_example_is_grounded(self):
        from helpdesk.services.llm_generator import LLMGenerationError, _validate_grounded_example_output

        fragment = '<LiftEquipment version="any" id="x:L1">\n  <Name>Station lift</Name>\n  <Width>2.3</Width>\n  <Depth>2.6</Depth>\n</LiftEquipment>'
        answer = "The lift:\n```xml\n" + fragment + "\n```"
        question = "Show me an example of a lift in NeTEx XML."
        with self.assertRaises(LLMGenerationError):
            _validate_grounded_example_output(question=question, answer=answer, chunks=[])
        _validate_grounded_example_output(question=question, answer=answer, chunks=[], shown_fragment=fragment)
        invented = "```xml\n<LiftEquipment id=\"y\">\n  <Name>Invented lift</Name>\n  <Width>9.9</Width>\n  <Depth>9.9</Depth>\n</LiftEquipment>\n```"
        with self.assertRaises(LLMGenerationError):
            _validate_grounded_example_output(question=question, answer=invented, chunks=[], shown_fragment=fragment)


@override_settings(LLM_ENABLED=True, SEARCH_TRANSLATION_ENABLED=True, LLM_API_BASE_URL="https://llm.example.test/v1")
class TranslatorConfirmsEnglishTests(SimpleTestCase):
    """An English question langdetect misreads is answered in English (prod 2026-11-09: Romanian answer)."""

    QUESTION = "Create a NeTEx XML example for a fare product for adult for 5 EUR."

    def setUp(self):
        from helpdesk.services import llm_generator

        llm_generator._CONFIRMED_ENGLISH.clear()

    def _reply(self, payload: dict):
        import json

        return {"choices": [{"message": {"content": json.dumps(payload)}}]}

    def test_the_translator_saying_english_makes_the_question_english(self):
        from helpdesk.services import llm_generator

        with patch.object(llm_generator, "detect_question_language", return_value="Romanian"), patch.object(
            llm_generator, "_request_chat_completion",
            return_value=self._reply({"language": "English", "text": "Create a NeTEx XML example for an adult fare product for 5 EUR."}),
        ):
            self.assertIsNone(llm_generator.english_search_query(self.QUESTION))
            self.assertEqual(llm_generator.question_language(self.QUESTION), "English")

    def test_a_real_translation_keeps_the_question_language(self):
        from helpdesk.services import llm_generator

        question = "Kako se v NeTEx opiše vstop na postajališče?"
        with patch.object(llm_generator, "detect_question_language", return_value="Slovenian"), patch.object(
            llm_generator, "_request_chat_completion",
            return_value=self._reply({"language": "Slovenian", "text": "How is a stop place entrance described in NeTEx?"}),
        ):
            self.assertEqual(llm_generator.english_search_query(question), "How is a stop place entrance described in NeTEx?")
            self.assertEqual(llm_generator.question_language(question), "Slovenian")


class EvidenceBlockCountTests(SimpleTestCase):
    """The model reads LLM_MAX_EVIDENCE_CHUNKS blocks, 6 since 2026-11-15 (the web page's retrievalTopK), and the
    citation list mirrors them (an internal plan (kept outside the repository), Q3)."""

    def test_the_default_is_six(self):
        from config import settings as project_settings

        # The default of the setting, not the value: a server's settings file may set it.
        self.assertEqual(project_settings.env.scheme["LLM_MAX_EVIDENCE_CHUNKS"], (int, 6))

    @override_settings(LLM_MAX_EVIDENCE_CHUNKS=6)
    def test_six_blocks_and_the_citations_follow_them(self):
        from helpdesk.api.views import _citations_from_prompt_order, _min_evidence_results

        self.assertEqual(_min_evidence_results(), 6)
        chunks = [
            {"repositoryUrl": "https://github.com/NeTEx-CEN/NeTEx", "commitSha": "a" * 40, "sourcePath": f"xsd/f{n}.xsd", "chunkId": f"c{n}"}
            for n in range(1, 8)
        ]
        citations = _citations_from_prompt_order(chunks, "From the fifth and sixth blocks [E5] [E6].")
        self.assertEqual([c["label"] for c in citations], ["E1", "E2", "E3", "E4", "E5", "E6"])
        self.assertEqual(citations[-1]["chunkId"], "c6")
