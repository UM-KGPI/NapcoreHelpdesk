"""
Five published FAQ entries about the Helpdesk's own licensing.

The editor console cannot author FAQ entries and the About page is not indexed, so questions such as
"Under what licence is the NAPCORE Helpdesk?" had no source to be answered from. These entries have no
standards scope (they concern the Helpdesk itself), and their keyword lists are kept narrow on purpose:
none of the 276 yardstick questions matches any of them.

Each version is set to be served as written (FAQVersion.serve_as_written): the licensing facts are not in the
index, so the answer API returns the stored text and citations instead of generating a new answer.

Entries are upserted by fixed ids. An existing entry with the same id gets a new version only when
the answer or citations differ; other entries, and the DEFAULT_FAQS seed, are not touched.
"""

from django.db import migrations

CONFIDENCE = 0.9  # above the 0.85 default of faqMinConfidence

FAQS = [
    {
        "faq_entry_id": "helpdesk-licence-code",
        "normalized_intent": "Under what licence is the NAPCORE Helpdesk?",
        "keyword_tokens": ["helpdesk", "licence", "license", "agpl", "source"],
        "answer": "The source code of the NAPCORE Helpdesk is licensed under the GNU Affero General Public License, version 3 only (AGPL-3.0-only), with additional terms under its section 7. The copyright holder is the University of Maribor (UM), Faculty of Civil Engineering, Transportation Engineering and Architecture (FGPA), Chair of Construction and Transportation Informatics (KGPI). The licence covers the source code, not the service you are using.",
        "citations": [
            {
                "repositoryUrl": "https://github.com/UM-KGPI/NapcoreHelpdesk/blob/main/LICENSE",
                "commitSha": "main",
                "sourcePath": "LICENSE",
                "chunkId": "faq-helpdesk-license",
                "label": "LICENSE"
            },
            {
                "repositoryUrl": "https://github.com/UM-KGPI/NapcoreHelpdesk/blob/main/NOTICE",
                "commitSha": "main",
                "sourcePath": "NOTICE",
                "chunkId": "faq-helpdesk-notice",
                "label": "NOTICE"
            },
            {
                "repositoryUrl": "https://kgpi.fgpa.um.si/napcore-helpdesk/about",
                "commitSha": "live",
                "sourcePath": "napcore-helpdesk/about",
                "chunkId": "faq-helpdesk-about",
                "label": "About the NAPCORE Helpdesk"
            }
        ],
    },
    {
        "faq_entry_id": "helpdesk-licence-terms",
        "normalized_intent": "What are the additional terms of the Helpdesk licence?",
        "keyword_tokens": ["helpdesk", "attribution", "fork", "modified"],
        "answer": "Three terms are added under section 7 of the AGPL-3.0 and must be kept with every copy and modified version:\n\n1. Author attribution: a copy or modified version that shows an About page or comparable information must keep the notice \"Originally designed and developed by Andrej Tibaut and Sara Guerra de Oliveira at the University of Maribor (UM), Faculty of Civil Engineering, Transportation Engineering and Architecture (FGPA), Chair of Construction and Transportation Informatics (KGPI)\", with a link to https://kgpi.fgpa.um.si/.\n2. No misrepresentation of origin: modified versions must be marked as changed and must not be presented as the original NAPCORE Helpdesk or as endorsed by the University of Maribor.\n3. Names and marks: the licence gives no right to use the names or logos of the University of Maribor, FGPA or KGPI to promote derived works.\n\nIf you run a modified version that users reach over a network, section 13 of the licence requires you to offer those users the source code of your version.",
        "citations": [
            {
                "repositoryUrl": "https://github.com/UM-KGPI/NapcoreHelpdesk/blob/main/NOTICE",
                "commitSha": "main",
                "sourcePath": "NOTICE",
                "chunkId": "faq-helpdesk-notice",
                "label": "NOTICE"
            }
        ],
    },
    {
        "faq_entry_id": "helpdesk-service-terms",
        "normalized_intent": "Does the code licence cover the Helpdesk service and its answers?",
        "keyword_tokens": ["helpdesk", "reuse", "answers", "harvest"],
        "answer": "No. The AGPL-3.0 applies to the source code. The service that the University of Maribor operates at https://kgpi.fgpa.um.si/napcore-helpdesk is not distributed under it, and the licence gives no right to the service, its index, data, answers or logs. Use of the service is governed by its terms of use on the About page: it is provided as is, for information and without warranty; answers are generated and can be wrong, so check them against the cited sources; do not rely on it for legal or compliance decisions; and no automated bulk querying or harvesting of answers or of the index.",
        "citations": [
            {
                "repositoryUrl": "https://github.com/UM-KGPI/NapcoreHelpdesk/blob/main/NOTICE",
                "commitSha": "main",
                "sourcePath": "NOTICE",
                "chunkId": "faq-helpdesk-notice",
                "label": "NOTICE"
            },
            {
                "repositoryUrl": "https://kgpi.fgpa.um.si/napcore-helpdesk/about",
                "commitSha": "live",
                "sourcePath": "napcore-helpdesk/about",
                "chunkId": "faq-helpdesk-about",
                "label": "About the NAPCORE Helpdesk"
            }
        ],
    },
    {
        "faq_entry_id": "helpdesk-quoted-content-terms",
        "normalized_intent": "Under what terms are the standards and legislation quoted in the answers?",
        "keyword_tokens": ["quoted", "copyright", "licence", "standards"],
        "answer": "They keep their own licences and terms. The Helpdesk's licence covers only its own code. Content derived from or copied from other sources remains under its original terms: for example NeTEx and OpRa definitions (GPL-3.0), SIRI and Transmodel (CEN), EU legislation from EUR-Lex, and pages and documents from napcore.eu. Follow the cited source for its terms.",
        "citations": [
            {
                "repositoryUrl": "https://github.com/UM-KGPI/NapcoreHelpdesk/blob/main/NOTICE",
                "commitSha": "main",
                "sourcePath": "NOTICE",
                "chunkId": "faq-helpdesk-notice",
                "label": "NOTICE"
            },
            {
                "repositoryUrl": "https://kgpi.fgpa.um.si/napcore-helpdesk/about",
                "commitSha": "live",
                "sourcePath": "napcore-helpdesk/about",
                "chunkId": "faq-helpdesk-about",
                "label": "About the NAPCORE Helpdesk"
            }
        ],
    },
    {
        "faq_entry_id": "helpdesk-authors-source",
        "normalized_intent": "Who develops the NAPCORE Helpdesk, and where is its source code?",
        "keyword_tokens": ["helpdesk", "developed", "authors", "github"],
        "answer": "The Helpdesk was originally designed and developed by Andrej Tibaut and Sara Guerra de Oliveira at the University of Maribor (UM), Faculty of Civil Engineering, Transportation Engineering and Architecture (FGPA), Chair of Construction and Transportation Informatics (KGPI) (https://kgpi.fgpa.um.si/). Its source code is published at https://github.com/UM-KGPI/NapcoreHelpdesk as snapshots of released versions. Feedback on answers is welcome through the thumbs up and thumbs down buttons under each answer.",
        "citations": [
            {
                "repositoryUrl": "https://kgpi.fgpa.um.si/napcore-helpdesk/about",
                "commitSha": "live",
                "sourcePath": "napcore-helpdesk/about",
                "chunkId": "faq-helpdesk-about",
                "label": "About the NAPCORE Helpdesk"
            },
            {
                "repositoryUrl": "https://github.com/UM-KGPI/NapcoreHelpdesk/blob/main/NOTICE",
                "commitSha": "main",
                "sourcePath": "NOTICE",
                "chunkId": "faq-helpdesk-notice",
                "label": "NOTICE"
            }
        ],
    },
]

FAQ_IDS = [faq["faq_entry_id"] for faq in FAQS]


def add_licensing_faqs(apps, schema_editor):
    FAQEntry = apps.get_model("helpdesk", "FAQEntry")
    FAQVersion = apps.get_model("helpdesk", "FAQVersion")

    for faq in FAQS:
        entry, _ = FAQEntry.objects.update_or_create(
            faq_entry_id=faq["faq_entry_id"],
            defaults={
                "normalized_intent": faq["normalized_intent"],
                "standards_scope": [],
                "keyword_tokens": faq["keyword_tokens"],
                "is_active": True,
            },
        )
        latest = FAQVersion.objects.filter(faq_entry=entry).order_by("-version").first()
        if latest is not None and latest.answer == faq["answer"] and latest.citations == faq["citations"]:
            if not latest.is_published or not latest.serve_as_written:
                latest.is_published = True
                latest.serve_as_written = True
                latest.save(update_fields=["is_published", "serve_as_written"])
            continue
        FAQVersion.objects.create(
            faq_entry=entry,
            version=(latest.version + 1) if latest else 1,
            answer=faq["answer"],
            citations=faq["citations"],
            confidence=CONFIDENCE,
            review_required=False,
            is_published=True,
            serve_as_written=True,
        )


def remove_licensing_faqs(apps, schema_editor):
    FAQEntry = apps.get_model("helpdesk", "FAQEntry")
    # Versions go with their entry (cascade); only these five ids are touched.
    FAQEntry.objects.filter(faq_entry_id__in=FAQ_IDS).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("helpdesk", "0024_faqversion_serve_as_written"),
    ]

    operations = [
        migrations.RunPython(add_licensing_faqs, remove_licensing_faqs),
    ]
