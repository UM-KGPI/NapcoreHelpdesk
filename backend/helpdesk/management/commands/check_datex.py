"""
Check the DATEX II portal for changes against the stored release files, read-only.

Usage:
    python manage.py check_datex           # print the result; nothing is stored or indexed
    python manage.py check_datex --record  # also store it as the editor's last DATEX II check

Compares the model file's headers (HEAD, no download), the release's sitemap with the stored baseline
(docs/datex/upstream-v<version>.json), and looks for the next releases. The nightly refresh runs the same check.
Exit status 1 when the check failed (network or baseline error); "changed" is a result, not a failure.
Re-fetching and re-indexing stays a reviewed step: index_datex --fetch --out DIR, review the diff, open a PR.

Requirements & design: Andrej Tibaut, Sara Guerra de Oliveira (UM KGPI)
Created: 2026-11-28  |  Modified: 2026-11-28
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from helpdesk.services import datex_check


class Command(BaseCommand):
    help = "Check the DATEX II portal for changes against the stored release files (read-only)."

    def add_arguments(self, parser):
        parser.add_argument("--record", action="store_true", help="Store the result as the editor's last check.")

    def handle(self, *args, **options):
        result = datex_check.check_and_record() if options["record"] else datex_check.run_check()
        self.stdout.write(f"DATEX II v{result.version}: {result.status}")
        self.stdout.write(result.details())
        if result.status == "failed":
            raise CommandError("DATEX II check failed")
