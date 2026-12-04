"""Unit tests for the fallback that adds an [E1] marker after the first sentence of an answer."""

from django.test import SimpleTestCase

from helpdesk.api.views import _inject_evidence_markers_if_missing

CITATIONS = [{"chunkId": "c1", "sourcePath": "x.md"}]


def inject(text: str, citations=CITATIONS) -> str:
    return _inject_evidence_markers_if_missing(answer_text=text, citations=citations)


class InjectEvidenceMarkerTests(SimpleTestCase):
    def test_marker_after_the_first_sentence(self):
        self.assertEqual(inject("First one. Second one."), "First one. [E1] Second one.")
        self.assertEqual(inject("Is it? Yes."), "Is it? [E1] Yes.")

    def test_a_dot_between_digits_is_not_a_sentence_end(self):
        self.assertEqual(inject("AGPL-3.0 applies. More."), "AGPL-3.0 applies. [E1] More.")
        self.assertEqual(inject("Transmodel v3.7 is used. More."), "Transmodel v3.7 is used. [E1] More.")
        self.assertEqual(inject("Version 2.1"), "Version 2.1")

    def test_a_dot_inside_a_url_or_name_is_not_a_sentence_end(self):
        self.assertEqual(
            inject("See https://kgpi.fgpa.um.si/ for details. More."),
            "See https://kgpi.fgpa.um.si/ for details. [E1] More.",
        )

    def test_a_list_number_is_not_a_sentence_end(self):
        self.assertEqual(inject("Three terms:\n\n1. One.\n2. Two."), "Three terms:\n\n1. One. [E1]\n2. Two.")

    def test_sentence_end_at_the_end_of_the_text(self):
        self.assertEqual(inject("One sentence."), "One sentence. [E1]")

    def test_unchanged_when_there_is_nothing_to_do(self):
        self.assertEqual(inject("Has a marker [E2]. Next."), "Has a marker [E2]. Next.")
        self.assertEqual(inject("No citations. Next.", citations=[]), "No citations. Next.")
        self.assertEqual(inject("", citations=CITATIONS), "")
