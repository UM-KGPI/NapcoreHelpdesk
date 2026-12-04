"""
The standard card: what a standard says about itself, cut verbatim from its own source and added as evidence.

A question that asks what two standards are, or how they differ, needs each standard's own "about" text. Ranking
that text into the six passages does not work (it is one long chunk among many, and the ranking prefers short
chunks holding the question's words), so identity is a lookup: each standard has a pointer to its own "about"
section (README overview, a documentation page, a page of napcore.eu), code cuts that section verbatim, and a
question that names two or more standards gets the cards as extra evidence blocks after the passages, never in
their place.

Where the pointers live. A pointer is data about a standard, not content, and no code names a standard: the three
repositories declare theirs in services/source_refresh.py (SourceRepository.about), the pages that are stored as
text snapshots in the repository declare theirs beside their indexer (services/datex.py, services/napcore_site.py).

When a card is cut. Whenever the source is read anyway: after a repository is indexed or refreshed (refresh_source,
build_source_index) and after the snapshots are indexed (index_datex, index_napcore_site). Nothing is fetched for the
card: it is cut from the checkout or the stored snapshot. The command build_standard_cards cuts them all on demand.
A pointer whose file or heading is missing is logged and its card is absent (an older row stays until the section is
found again or is removed by the command's --prune); nothing here raises into the indexer.

What is stored. One row per standard (models.StandardCard): the section's lines as the source has them, preceded by
the heading path (the document title and the headings above the section), with repository or page URL, path, commit
and heading. No model writes it; a section longer than STANDARD_CARD_MAX_CHARS is not stored (a too long section is
not a card), and the card is never cut at the passage length limit.

At answer time. When STANDARD_CARDS_ENABLED and the question's scope (the standards the question names, as the
retrieval searches them) holds two or more standards that have a card, their cards are added after the passages, in
the scope's order, numbered after the passages like a path block (semantic_path.is_path_block). The citation of a
card is its real source: the README with its repository, or the page.

Off by default: STANDARD_CARDS_ENABLED.

Requirements & design: Andrej Tibaut, Sara Guerra de Oliveira (UM KGPI)
Created: 2026-11-29  |  Modified: 2026-11-29
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)

MIN_CARDS = 2  # a card is added only when the question names this many standards that have one
_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")


@dataclass(frozen=True)
class AboutPointer:
    """Where the "about" text of one standard is, in the source that is read anyway.

    standard: the scope name the question parser gives the standard.
    path: the file, relative to the checkout (or the snapshot directory of its source).
    start: regular expression of the line that opens the section (a Markdown heading, or a plain line).
    end: regular expression of a line that closes the section; the section also ends at the next Markdown heading
        of any level and at the end of the file.
    doc_type: the evidence kind the card has ("readme" or "docs"), as the passages of its source have.
    """

    standard: str
    path: str
    start: str
    end: str = ""
    doc_type: str = "docs"


@dataclass(frozen=True)
class Section:
    heading: str  # the headings above the section and its own, joined with " › "
    body: str


def enabled() -> bool:
    from django.conf import settings

    return bool(getattr(settings, "STANDARD_CARDS_ENABLED", False))


# ---------------------------------------------------------------------------------------------------- cutting


def cut_section(text: str, pointer: AboutPointer) -> Section | None:
    """The section the pointer names, verbatim, or None when its opening line is not in the text."""
    lines = text.split("\n")
    opens = re.compile(pointer.start)
    closes = re.compile(pointer.end) if pointer.end else None
    above: list[tuple[int, str]] = []  # Markdown headings above the current line: (level, title)
    first = None
    for index, line in enumerate(lines):
        match = _HEADING.match(line)
        if opens.search(line):
            first = index
            title = match.group(2) if match else line.strip()
            level = len(match.group(1)) if match else 0
            # A Markdown heading sits under the headings above it; a plain line has no place in that hierarchy.
            heading = " › ".join([t for lv, t in above if lv < level] + [title]) if match else title
            break
        if match:
            level = len(match.group(1))
            above = [item for item in above if item[0] < level] + [(level, match.group(2))]
    if first is None:
        return None
    last = len(lines)
    for index in range(first + 1, len(lines)):
        if _HEADING.match(lines[index]) or (closes and closes.search(lines[index])):
            last = index
            break
    body = "\n".join(lines[first + 1 : last]).strip("\n")
    return Section(heading=heading, body=body) if body.strip() else None


def card_text(section: Section) -> str:
    return f"{section.heading}\n\n{section.body}"


def store(pointer: AboutPointer, text: str, *, repository_url: str, source_path: str, commit_sha: str, source_url: str = "") -> str:
    """Cut the section out of the text and store it. Returns "stored", "unchanged", "missing" or "too long";
    never raises for a source problem."""
    from django.conf import settings

    from helpdesk.models import StandardCard

    section = cut_section(text, pointer)
    if section is None:
        logger.warning("Standard card %s: no section matching %r in %s %s; card not built", pointer.standard, pointer.start, repository_url, source_path)
        return "missing"
    full = card_text(section)
    limit = int(getattr(settings, "STANDARD_CARD_MAX_CHARS", 4000))
    if len(full) > limit:
        logger.warning("Standard card %s: section is %d characters, over the limit %d; card not built", pointer.standard, len(full), limit)
        return "too long"
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()
    existing = StandardCard.objects.filter(standard=pointer.standard).first()
    fields = dict(
        repository_url=repository_url, commit_sha=commit_sha, source_path=source_path, source_url=source_url, heading=section.heading[:512],
        doc_type=pointer.doc_type, text=full, text_hash=digest,
    )
    if existing and all(getattr(existing, key) == value for key, value in fields.items()):
        return "unchanged"
    StandardCard.objects.update_or_create(standard=pointer.standard, defaults=fields)
    return "stored"


def build_for_checkout(pointers, checkout: Path, *, repository_url: str, commit_sha: str) -> dict[str, str]:
    """Cut the cards of one repository from its checkout. A failure is logged and reported per standard."""
    results: dict[str, str] = {}
    for pointer in pointers or ():
        try:
            file = Path(checkout) / pointer.path
            if not file.is_file():
                logger.warning("Standard card %s: %s is not in the checkout %s; card not built", pointer.standard, pointer.path, checkout)
                results[pointer.standard] = "missing"
                continue
            results[pointer.standard] = store(
                pointer, file.read_text(encoding="utf-8", errors="replace"), repository_url=repository_url,
                source_path=pointer.path, commit_sha=commit_sha,
            )
        except Exception:  # the indexer must not stop for a card
            logger.exception("Standard card %s failed", pointer.standard)
            results[pointer.standard] = "failed"
    return results


def build_for_snapshots(pointers, directory: Path, identify) -> dict[str, str]:
    """Cut the cards of a stored page. identify(file name, snapshot text) gives (repository_url, source_path,
    commit_sha) as the indexer of that source records them, so the card cites what the passages cite."""
    results: dict[str, str] = {}
    for pointer in pointers or ():
        try:
            file = Path(directory) / pointer.path
            if not file.is_file():
                logger.warning("Standard card %s: snapshot %s is missing; card not built", pointer.standard, file)
                results[pointer.standard] = "missing"
                continue
            raw = file.read_text(encoding="utf-8")
            header, _, text = raw.partition("\n\n")
            repository_url, source_path, commit_sha = identify(header)
            results[pointer.standard] = store(
                pointer, text, repository_url=repository_url, source_path=source_path, commit_sha=commit_sha, source_url=repository_url
            )
        except Exception:
            logger.exception("Standard card %s failed", pointer.standard)
            results[pointer.standard] = "failed"
    return results


def checkout_commit(checkout: Path) -> str:
    """HEAD of a checkout, or "unknown" when it is not a git checkout."""
    from helpdesk.services.source_refresh import _git

    try:
        return _git(["rev-parse", "HEAD"], cwd=Path(checkout)) if (Path(checkout) / ".git").exists() else "unknown"
    except Exception:
        return "unknown"


def build_all(checkout_root: Path | None = None) -> dict[str, str]:
    """Every card of every registered source: the configured repositories from their checkouts and the stored pages."""
    from django.conf import settings

    from helpdesk.services import datex, napcore_site
    from helpdesk.services.repository_urls import canonical_repository_url
    from helpdesk.services.source_refresh import configured_sources

    root = Path(checkout_root or settings.SOURCE_CHECKOUT_DIR)
    results: dict[str, str] = {}
    for source in configured_sources():
        if not source.about:
            continue
        checkout = root / source.name
        results.update(
            build_for_checkout(source.about, checkout, repository_url=canonical_repository_url(source.url), commit_sha=checkout_commit(checkout))
        )
    results.update(datex.build_about_cards())
    results.update(napcore_site.build_about_cards())
    return results


# ---------------------------------------------------------------------------------------------------- at answer time


def cards_for(scope: list[str] | None) -> list:
    """The stored cards of the standards in the scope, in the scope's order; empty unless two or more have one."""
    from helpdesk.models import StandardCard

    names = list(dict.fromkeys(scope or []))
    if len(names) < MIN_CARDS:
        return []
    rows = {row.standard: row for row in StandardCard.objects.filter(standard__in=names)}
    cards = [rows[name] for name in names if name in rows]
    return cards if len(cards) >= MIN_CARDS else []


def card_chunk(row, score: float) -> dict:
    """The card as an evidence block: the real source of its text, numbered after the passages."""
    chunk_id = "standard-card-" + re.sub(r"[^a-z0-9]+", "", row.standard.lower())
    return {
        "id": hash(chunk_id) % (10**8),
        "text": row.text,
        "score": score,
        "repositoryUrl": row.repository_url,
        "sourceUrl": row.source_url,
        "commitSha": row.commit_sha,
        "sourcePath": row.source_path,
        "chunkId": chunk_id,
        "label": "",
        "standardsScope": [row.standard],
        "chunkType": "prose",
        "docType": row.doc_type,
        "heading": row.heading,
        "structuredMetadata": {},
        "standardCard": True,
        "retrievalEventId": f"re-{uuid4().hex[:8]}",
    }


def with_cards(chunks: list[dict], scope: list[str] | None) -> tuple[list[dict], dict]:
    """The chunks with the cards of the named standards added after the passages (before the path blocks, which
    follow the passages too), and a trace entry. Nothing is removed or reordered. Any failure leaves the chunks as
    they are."""
    if not enabled() or any(chunk.get("standardCard") for chunk in chunks):
        return chunks, {}
    try:
        rows = cards_for(scope)
    except Exception:
        logger.exception("Standard cards could not be read")
        return chunks, {}
    if not rows:
        return chunks, {}
    from helpdesk.services import semantic_path

    score = min([float(c.get("score", 0.0)) for c in chunks] or [0.0])
    added = [card_chunk(row, score) for row in rows]
    after_passages = next((i for i, chunk in enumerate(chunks) if semantic_path.is_path_block(chunk)), len(chunks))
    grown = list(chunks[:after_passages]) + added + list(chunks[after_passages:])
    return grown, {"standards": [row.standard for row in rows], "chars": [len(row.text) for row in rows]}
