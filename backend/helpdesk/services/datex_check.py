"""
Nightly change check for the DATEX II source (docs.datex2.eu, pinned to one release in services/datex.py).

The check only looks; it never downloads the model file and never indexes. Re-fetching and re-indexing DATEX II
stays a reviewed step on a development machine (index_datex --fetch, review in git, PR), because the model
reduction and the ontology build need review and the DATEX II licence is not clarified.

What is compared, with the baseline recorded in git next to the model (docs/datex/upstream-v<version>.json,
written by the fetch step):

- the model file (.qea, about 15 MB): one HEAD request; ETag, Last-Modified and Content-Length against the baseline;
- the release's sitemap: one GET; pages added and removed against the baseline's page list, and pages whose
  <lastmod> differs from the baseline. A page with a new <lastmod> is fetched (at most MAX_PAGE_FETCHES per run,
  with a pause) and its text compared with the stored snapshot, because the portal stamps one date on every page
  whenever it rebuilds the site; only a text difference counts as a change. Pages beyond the limit are reported as
  "not compared";
- the next releases: one HEAD request each for the sitemap of the next minor and the next major version
  (3.7 -> v3.8, v4.0).

Result: "unchanged", "changed" (a change is not a failure) or "failed" (a network or format error, reported, never
raised by the nightly task). Each run is one IndexRunMetric row (profile "datex", mode "check").

Requirements & design: Andrej Tibaut, Sara Guerra de Oliveira (UM KGPI)
Created: 2026-11-28  |  Modified: 2026-11-28
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from helpdesk.services import datex

PROFILE = "datex"
MODE = "check"
TIMEOUT_SECONDS = 30
MAX_PAGE_FETCHES = 25
PAGE_PAUSE_SECONDS = 0.3
BASELINE_PATH = datex.DATEX_DIR / f"upstream-v{datex.VERSION}.json"


class CheckError(RuntimeError):
    """A request or a document the check could not use."""


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes = b""


def _request(url: str, method: str = "GET") -> Response:
    """One request with the module's user agent and a timeout, no retries. An HTTP error status is returned (a
    missing sitemap is an answer); a network error raises CheckError."""
    request = urllib.request.Request(url, method=method, headers={"User-Agent": datex._USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # nosec B310 - fixed https host
            headers = {key.lower(): value for key, value in response.headers.items()}
            return Response(response.status, headers, response.read() if method == "GET" else b"")
    except urllib.error.HTTPError as error:
        return Response(error.code, {key.lower(): value for key, value in error.headers.items()})
    except (urllib.error.URLError, OSError, TimeoutError) as error:
        raise CheckError(f"{method} {url}: {error}") from error


def model_headers() -> dict:
    """What the portal says about the model file, from a HEAD request."""
    response = _request(datex.MODEL_FILE_URL, "HEAD")
    if response.status != 200:
        raise CheckError(f"HEAD {datex.MODEL_FILE_URL}: HTTP {response.status}")
    length = response.headers.get("content-length")
    return {
        "url": datex.MODEL_FILE_URL,
        "etag": response.headers.get("etag"),
        "last_modified": response.headers.get("last-modified"),
        "content_length": int(length) if length and length.isdigit() else None,
    }


def parse_sitemap(sitemap: bytes) -> dict[str, str | None]:
    """{page URL: lastmod} for the pages of the release, with the URLs datex.sitemap_pages gives."""
    text = sitemap.decode("utf-8")
    lastmods: dict[str, str | None] = {}
    for block in re.findall(r"(?s)<url>(.*?)</url>", text):
        loc = re.search(r"<loc>\s*([^<\s]+)\s*</loc>", block)
        if not loc:
            continue
        mod = re.search(r"<lastmod>\s*([^<\s]+)\s*</lastmod>", block)
        for url in datex.sitemap_pages(f"<loc>{loc.group(1)}</loc>".encode()):
            lastmods.setdefault(url, mod.group(1) if mod else None)
    if not lastmods:
        raise CheckError(f"{datex.SITEMAP_URL}: no pages found")
    return lastmods


def live_sitemap() -> dict[str, str | None]:
    response = _request(datex.SITEMAP_URL)
    if response.status != 200:
        raise CheckError(f"GET {datex.SITEMAP_URL}: HTTP {response.status}")
    return parse_sitemap(response.body)


def next_versions(version: str = datex.VERSION) -> list[str]:
    """The releases that would follow: the next minor and the next major (3.7 -> 3.8, 4.0)."""
    major, minor = (int(part) for part in version.split("."))
    return [f"{major}.{minor + 1}", f"{major + 1}.0"]


def new_releases(version: str = datex.VERSION) -> list[str]:
    """Next versions whose sitemap exists on the portal (a 404 means not published)."""
    found = []
    for candidate in next_versions(version):
        response = _request(f"{datex.PORTAL}/v{candidate}/sitemap.xml", "HEAD")
        if response.status == 200:
            found.append(candidate)
        elif response.status != 404:
            raise CheckError(f"HEAD {datex.PORTAL}/v{candidate}/sitemap.xml: HTTP {response.status}")
    return found


# ---- The baseline ------------------------------------------------------------------------------------


def build_baseline(model: dict | None = None, pages: dict[str, str | None] | None = None, recorded: str | None = None) -> dict:
    """The upstream state as the stored files were fetched: the model file's headers and the sitemap's pages."""
    return {
        "version": datex.VERSION,
        "recorded": recorded or time.strftime("%Y-%m-%d", time.gmtime()),
        "model": model if model is not None else model_headers(),
        "pages": dict(sorted((pages if pages is not None else live_sitemap()).items())),
    }


def write_baseline(out_dir: Path, baseline: dict) -> Path:
    path = out_dir / BASELINE_PATH.name
    out_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(baseline, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return path


def read_baseline(path: Path = BASELINE_PATH) -> dict:
    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CheckError(f"baseline {path.name} is missing or unreadable ({error}); write it with index_datex --fetch") from error
    if baseline.get("version") != datex.VERSION or "model" not in baseline or "pages" not in baseline:
        raise CheckError(f"baseline {path.name} does not match release v{datex.VERSION}")
    return baseline


# ---- The check ---------------------------------------------------------------------------------------


@dataclass
class CheckResult:
    status: str  # "unchanged" | "changed" | "failed"
    version: str = datex.VERSION
    model_changed: list[str] = field(default_factory=list)  # the headers that differ
    pages_added: list[str] = field(default_factory=list)
    pages_removed: list[str] = field(default_factory=list)
    pages_changed: list[str] = field(default_factory=list)  # new lastmod and a different text
    pages_not_compared: int = 0  # new lastmod, over the fetch limit
    pages_total: int = 0
    new_releases: list[str] = field(default_factory=list)
    error: str = ""

    def summary(self) -> str:
        if self.status == "failed":
            return f"check failed: {self.error}"
        parts = []
        if self.model_changed:
            parts.append(f"model file changed ({', '.join(self.model_changed)})")
        for label, items in (("added", self.pages_added), ("removed", self.pages_removed), ("changed", self.pages_changed)):
            if items:
                parts.append(f"{len(items)} pages {label}")
        if self.pages_not_compared:
            parts.append(f"{self.pages_not_compared} pages with a new date, not compared")
        if self.new_releases:
            parts.append("new release " + ", ".join(f"v{v}" for v in self.new_releases))
        return "; ".join(parts) if parts else f"unchanged since the stored v{self.version} files ({self.pages_total} pages)"

    def details(self) -> str:
        """The summary with the URLs behind it, for the run record and the command."""
        lines = [self.summary()]
        for label, items in (("added", self.pages_added), ("removed", self.pages_removed), ("changed", self.pages_changed)):
            lines.extend(f"  page {label}: {url}" for url in items[:20])
            if len(items) > 20:
                lines.append(f"  page {label}: ... and {len(items) - 20} more")
        return "\n".join(lines)


def _live_snapshot(url: str) -> str | None:
    response = _request(url)
    if response.status != 200:
        raise CheckError(f"GET {url}: HTTP {response.status}")
    title, text = datex.page_text(response.body.decode("utf-8", errors="replace"))
    return datex.snapshot_text(url, title, text)


def _stored_snapshot(url: str, pages_dir: Path) -> str | None:
    path = pages_dir / f"{datex.page_name(url)}.md"
    return path.read_text(encoding="utf-8") if path.exists() else None


def run_check(baseline_path: Path = BASELINE_PATH, pages_dir: Path = datex.PAGES_DIR) -> CheckResult:
    """Compare the portal with the baseline. Never raises: a failure is a result with status "failed"."""
    result = CheckResult(status="failed")
    try:
        baseline = read_baseline(baseline_path)
        live_model = model_headers()
        result.model_changed = [
            key for key in ("etag", "last_modified", "content_length") if live_model.get(key) != baseline["model"].get(key)
        ]
        live_pages = live_sitemap()
        known = baseline["pages"]
        result.pages_total = len(live_pages)
        result.pages_added = sorted(set(live_pages) - set(known))
        result.pages_removed = sorted(set(known) - set(live_pages))
        stamped = sorted(url for url in live_pages if url in known and live_pages[url] != known[url])
        for position, url in enumerate(stamped):
            if position >= MAX_PAGE_FETCHES:
                result.pages_not_compared = len(stamped) - MAX_PAGE_FETCHES
                break
            if position:
                time.sleep(PAGE_PAUSE_SECONDS)
            if _live_snapshot(url) != _stored_snapshot(url, pages_dir):
                result.pages_changed.append(url)
        result.new_releases = new_releases()
    except CheckError as error:
        result.status, result.error = "failed", str(error)
        return result
    except Exception as error:  # the nightly task must not fail over this check
        result.status, result.error = "failed", f"{type(error).__name__}: {error}"
        return result
    changed = (
        result.model_changed or result.pages_added or result.pages_removed or result.pages_changed
        or result.pages_not_compared or result.new_releases
    )
    result.status = "changed" if changed else "unchanged"
    return result


def check_and_record() -> CheckResult:
    """Run the check and store it as an IndexRunMetric row (mode "check"). Never raises."""
    from helpdesk.models import IndexRunMetric

    started = time.perf_counter()
    result = run_check()
    try:
        IndexRunMetric.objects.create(
            repository_url=datex.PORTAL,
            repository_path=datex.SITEMAP_URL,
            profile=PROFILE,
            mode=MODE,
            status=result.status,
            scanned_files=result.pages_total,
            duration_ms=int((time.perf_counter() - started) * 1000),
            error_message=result.details()[:4000],
        )
    except Exception:  # a database problem is logged, not raised
        import logging

        logging.getLogger(__name__).warning("DATEX II check not recorded", exc_info=True)
    return result


def latest_check() -> dict:
    """The row the editor shows for DATEX II: the pinned release and the last recorded check."""
    from helpdesk.models import IndexRunMetric

    run = IndexRunMetric.objects.filter(repository_url=datex.PORTAL, mode=MODE).order_by("-created_at").first()
    return {
        "name": "DATEX II",
        "portalUrl": datex.PORTAL,
        "version": datex.VERSION,
        "lastCheckedAt": run.created_at.isoformat() if run else None,
        "result": run.status if run else None,
        "summary": run.error_message.split("\n", 1)[0] if run else None,
        "note": "Checked nightly, not harvested here: re-fetching and re-indexing DATEX II is a reviewed step on a development machine.",
    }
