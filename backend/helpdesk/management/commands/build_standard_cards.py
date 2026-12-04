"""
Cut the standard cards (services/standard_card.py): the own "about" text of each standard, verbatim from its
checkout or stored page, stored with its repository or page URL, path, commit and heading. No model call.

Usage:
    python manage.py build_standard_cards [--checkout-root DIR]

Requirements & design: Andrej Tibaut, Sara Guerra de Oliveira (UM KGPI)
Created: 2026-11-29  |  Modified: 2026-11-29
"""

from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand

from helpdesk.services import standard_card


class Command(BaseCommand):
    help = "Cut the standard cards from the checkouts and the stored pages."

    def add_arguments(self, parser):
        parser.add_argument("--checkout-root", help="Where the repositories are checked out (default: SOURCE_CHECKOUT_DIR).")

    def handle(self, *args, **options):
        root = Path(options["checkout_root"]) if options.get("checkout_root") else None
        for standard, status in standard_card.build_all(root).items():
            self.stdout.write(f"{standard}: {status}")
