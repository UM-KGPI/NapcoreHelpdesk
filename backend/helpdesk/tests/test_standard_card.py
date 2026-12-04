import tempfile
from pathlib import Path

from django.test import SimpleTestCase, TestCase, override_settings

from helpdesk.models import StandardCard
from helpdesk.services import datex, napcore_site, semantic_path, standard_card
from helpdesk.services.source_refresh import configured_sources
from helpdesk.services.standard_card import AboutPointer, cut_section

README = """# Alpha schema

Intro.

## Overview 🔍

Alpha is for scheduled data.
It builds on Beta.

### Repository content

Files.
"""


class CutSectionTests(SimpleTestCase):
    def test_section_ends_at_the_next_heading_and_heading_has_its_path(self):
        section = cut_section(README, AboutPointer("Alpha", "README.md", r"^## Overview"))
        self.assertEqual(section.heading, "Alpha schema › Overview 🔍")
        self.assertEqual(section.body, "Alpha is for scheduled data.\nIt builds on Beta.")

    def test_end_pattern_closes_a_section_without_a_next_heading(self):
        text = "### What\nOne.\nTwo.\nGo back\nNav."
        section = cut_section(text, AboutPointer("A", "p.md", r"^### What", end=r"^Go back"))
        self.assertEqual(section.body, "One.\nTwo.")

    def test_a_plain_line_has_no_ancestors(self):
        text = "#### Some text\nHeading line\nBody.\nhttps://x.example/\nNext."
        section = cut_section(text, AboutPointer("A", "p.md", r"^Heading line$", end=r"^https?://\S+$"))
        self.assertEqual((section.heading, section.body), ("Heading line", "Body."))

    def test_missing_heading_gives_none(self):
        self.assertIsNone(cut_section(README, AboutPointer("A", "README.md", r"^## Nowhere")))


class StoreTests(TestCase):
    pointer = AboutPointer("Alpha", "README.md", r"^## Overview", doc_type="readme")

    def test_store_cuts_verbatim_and_records_the_source(self):
        status = standard_card.store(self.pointer, README, repository_url="https://example.org/Alpha", source_path="README.md", commit_sha="abc")
        row = StandardCard.objects.get(standard="Alpha")
        self.assertEqual(status, "stored")
        self.assertEqual(row.text, "Alpha schema › Overview 🔍\n\nAlpha is for scheduled data.\nIt builds on Beta.")
        self.assertEqual((row.repository_url, row.source_path, row.commit_sha, row.doc_type), ("https://example.org/Alpha", "README.md", "abc", "readme"))
        again = standard_card.store(self.pointer, README, repository_url="https://example.org/Alpha", source_path="README.md", commit_sha="abc")
        self.assertEqual(again, "unchanged")

    def test_missing_heading_is_logged_and_no_card_built(self):
        with self.assertLogs("helpdesk.services.standard_card", "WARNING"):
            status = standard_card.store(
                AboutPointer("Alpha", "README.md", r"^## Gone"), README, repository_url="https://example.org/Alpha", source_path="README.md", commit_sha="abc"
            )
        self.assertEqual(status, "missing")
        self.assertFalse(StandardCard.objects.exists())

    @override_settings(STANDARD_CARD_MAX_CHARS=20)
    def test_a_section_over_the_limit_is_not_stored(self):
        with self.assertLogs("helpdesk.services.standard_card", "WARNING"):
            status = standard_card.store(self.pointer, README, repository_url="https://example.org/Alpha", source_path="README.md", commit_sha="abc")
        self.assertEqual(status, "too long")

    def test_a_missing_file_does_not_raise(self):
        with tempfile.TemporaryDirectory() as empty, self.assertLogs("helpdesk.services.standard_card", "WARNING"):
            results = standard_card.build_for_checkout([self.pointer], Path(empty), repository_url="https://example.org/Alpha", commit_sha="abc")
        self.assertEqual(results, {"Alpha": "missing"})

    def test_checkout_build_reads_the_file(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "README.md").write_text(README, encoding="utf-8")
            results = standard_card.build_for_checkout([self.pointer], Path(root), repository_url="https://example.org/Alpha", commit_sha="abc")
        self.assertEqual(results, {"Alpha": "stored"})


class AddCardsTests(TestCase):
    def setUp(self):
        for name, text in (("Alpha", "Alpha is for scheduled data."), ("Beta", "Beta is for real time data."), ("Gamma", "Gamma.")):
            StandardCard.objects.create(
                standard=name, repository_url=f"https://example.org/{name}", commit_sha="c", source_path="README.md",
                heading=f"{name} › Overview", doc_type="readme", text=text, text_hash=name,
            )
        self.six = [{"chunkId": f"p{i}", "sourcePath": "x.md", "repositoryUrl": "https://example.org/Alpha", "score": 0.5 + i / 100} for i in range(6)]

    @override_settings(STANDARD_CARDS_ENABLED=False)
    def test_off_changes_nothing(self):
        chunks, added = standard_card.with_cards(self.six, ["Alpha", "Beta"])
        self.assertEqual((chunks, added), (self.six, {}))

    @override_settings(STANDARD_CARDS_ENABLED=True)
    def test_two_named_standards_add_two_cards_after_the_six(self):
        chunks, added = standard_card.with_cards(self.six, ["Beta", "Alpha", "NAPCORE"])
        self.assertEqual([c["chunkId"] for c in chunks[:6]], [c["chunkId"] for c in self.six])
        self.assertEqual([c["standardsScope"] for c in chunks[6:]], [["Beta"], ["Alpha"]])
        self.assertEqual(added["standards"], ["Beta", "Alpha"])
        card = chunks[7]
        self.assertEqual((card["repositoryUrl"], card["sourcePath"], card["docType"]), ("https://example.org/Alpha", "README.md", "readme"))
        self.assertTrue(all(semantic_path.is_path_block(c) for c in chunks[6:]))
        self.assertEqual(len(semantic_path.prompt_window(chunks, 6)), 8)

    @override_settings(STANDARD_CARDS_ENABLED=True)
    def test_cards_go_before_path_blocks(self):
        block = {"chunkId": "path", "semanticPath": True}
        chunks, _ = standard_card.with_cards(self.six + [block], ["Alpha", "Beta"])
        self.assertEqual([c["chunkId"] for c in chunks[-1:]], ["path"])
        self.assertEqual(len(chunks), 9)

    @override_settings(STANDARD_CARDS_ENABLED=True)
    def test_one_standard_or_one_card_adds_nothing(self):
        self.assertEqual(standard_card.with_cards(self.six, ["Alpha"])[0], self.six)
        self.assertEqual(standard_card.with_cards(self.six, ["Alpha", "Delta"])[0], self.six)
        self.assertEqual(standard_card.with_cards(self.six, [])[0], self.six)


class PointerTests(SimpleTestCase):
    def test_repositories_declare_their_pointers(self):
        declared = {pointer.standard for source in configured_sources() for pointer in source.about}
        self.assertEqual(declared, {"NeTEx", "SIRI", "OpRa"})

    def test_stored_pages_hold_their_sections(self):
        datex_text = (datex.PAGES_DIR / datex.ABOUT[0].path).read_text(encoding="utf-8").partition("\n\n")[2]
        section = cut_section(datex_text, datex.ABOUT[0])
        self.assertEqual(section.heading, "User Guide - General DATEX II guideline › What is DATEX II?")
        self.assertTrue(section.body.startswith("DATEX II is a standard for the traffic and travel information sector"))
        self.assertNotIn("Go back", section.body)
        napcore_text = (napcore_site.TEXT_DIR / napcore_site.ABOUT[0].path).read_text(encoding="utf-8").partition("\n\n")[2]
        section = cut_section(napcore_text, napcore_site.ABOUT[0])
        self.assertEqual(section.heading, "Multimodal data model")
        self.assertTrue(section.body.startswith("“Transmodel” is the short name"))
        self.assertNotIn("transmodel-cen.eu", section.body)
