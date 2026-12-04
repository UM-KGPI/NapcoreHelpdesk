from django.test import SimpleTestCase, override_settings

from helpdesk.services.llm_generator import _sentence_grounding_error

CHUNKS = [
    {"chunkId": "a", "sourcePath": "one.md", "chunkType": "prose", "text": "Alpha is a standard for scheduled timetable data."},
    {"chunkId": "b", "sourcePath": "two.md", "chunkType": "prose", "text": "Bravo is a standard for road traffic information, in the BravoGuide."},
]
SENTENCE = "Alpha is oriented to scheduled timetable data [E1], whereas Bravo is oriented to road traffic information [E2]."
UNGROUNDED = "Alpha is oriented to scheduled timetable data [E1], whereas Zulu is oriented to road traffic information [E2]."


class SentenceCheckUnionTests(SimpleTestCase):
    @override_settings(SENTENCE_CHECK_UNION_ENABLED=True)
    def test_terms_may_be_found_in_any_cited_block(self):
        self.assertIsNone(_sentence_grounding_error(SENTENCE, CHUNKS))

    @override_settings(SENTENCE_CHECK_UNION_ENABLED=True)
    def test_a_term_in_no_cited_block_still_fails(self):
        self.assertIn("does not ground", _sentence_grounding_error(UNGROUNDED, CHUNKS) or "")

    @override_settings(SENTENCE_CHECK_UNION_ENABLED=False)
    def test_off_changes_nothing(self):
        self.assertIsNotNone(_sentence_grounding_error(SENTENCE, CHUNKS))
