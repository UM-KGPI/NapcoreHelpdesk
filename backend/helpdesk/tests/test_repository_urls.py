from __future__ import annotations

from django.test import SimpleTestCase

from helpdesk.services.repository_urls import canonical_repository_url, file_key

SIRI = "https://github.com/TransmodelEcosystem/SIRI"
OPRA = "https://github.com/TransmodelEcosystem/OpRa"


class CanonicalRepositoryUrlTests(SimpleTestCase):
    def test_siri_aliases_map_to_the_main_source(self):
        for spelling in (
            SIRI,
            "https://github.com/SIRI-CEN/SIRI",
            "https://github.com/siri-cen/siri/",
            "https://github.com/transmodelecosystem/siri",
        ):
            self.assertEqual(canonical_repository_url(spelling), SIRI, spelling)

    def test_netex_aliases_map_to_transmodel_ecosystem(self):
        self.assertEqual(
            canonical_repository_url("https://github.com/NeTEx-CEN/NeTEx"),
            "https://github.com/TransmodelEcosystem/NeTEx",
        )

    def test_file_urls_reduce_to_the_repository_root(self):
        self.assertEqual(
            canonical_repository_url("https://github.com/SIRI-CEN/SIRI/blob/abc123/xsd/siri.xsd"),
            SIRI,
        )

    def test_opra_aliases_map_to_transmodel_ecosystem(self):
        for spelling in (
            OPRA,
            "https://github.com/OpRa-CEN/OpRa",
            "https://github.com/opra-cen/opra/",
            "https://github.com/OpRa-CEN/OpRa/blob/abc123/xsd/opra.xsd",
        ):
            self.assertEqual(canonical_repository_url(spelling), OPRA, spelling)

    def test_unknown_repositories_keep_their_own_spelling(self):
        self.assertEqual(
            canonical_repository_url("https://github.com/SomeOrg/Other/"), "https://github.com/SomeOrg/Other"
        )
        self.assertEqual(canonical_repository_url("https://example.org/repo/"), "https://example.org/repo")
        self.assertEqual(canonical_repository_url("not a url/"), "not a url")


class FileKeyTests(SimpleTestCase):
    def test_the_same_path_in_two_repositories_is_two_files(self):
        self.assertNotEqual(file_key(SIRI, "README.md"), file_key(OPRA, "README.md"))

    def test_spellings_of_one_repository_are_one_file(self):
        self.assertEqual(
            file_key("https://github.com/SIRI-CEN/SIRI", "a.xsd"),
            file_key("https://github.com/transmodelecosystem/siri/blob/abc/a.xsd", "a.xsd"),
        )

    def test_no_repository_falls_back_to_the_path_alone(self):
        self.assertEqual(file_key("", "README.md"), ("", "README.md"))
        self.assertEqual(file_key(None, "README.md"), ("", "README.md"))
        self.assertEqual(file_key(None, None), ("", ""))
