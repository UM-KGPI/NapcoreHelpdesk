"""
Background task definitions for async helpdesk operations.

Wraps long-running operations (repository refresh, semantic clustering) that
can be dispatched via a task queue rather than blocking an API request.

Requirements & design: Andrej Tibaut, Sara Guerra de Oliveira (UM KGPI)
Created: 2026-03-28  |  Modified: 2026-11-28
"""

from __future__ import annotations

import logging

from celery import shared_task
from django.conf import settings

from helpdesk.services.datex_check import check_and_record
from helpdesk.services.source_refresh import SourceRefreshError, refresh_all_sources
from helpdesk.services.semantic_clustering import build_semantic_clusters


@shared_task(
    name="helpdesk.build_concept_vectors",
    autoretry_for=(Exception,),
    retry_backoff=120,
    retry_backoff_max=1800,
    max_retries=6,
)
def build_concept_vectors_task() -> dict:
    """Embed new and changed ontology classes for finding concepts by meaning (services/concept_vectors.py).
    Queued at worker start (so after every deploy) and after the nightly source refresh. Retried with growing
    delays when GraphDB or the embedder is not ready yet; each run continues where the last one stopped."""
    from helpdesk.services.concept_vectors import build_concept_vectors

    return build_concept_vectors()


def _refresh_concept_vectors() -> None:
    """After the nightly refresh the ontology may have changed: bring the concept vectors in line. Inline (this
    already runs in a worker), only with GraphDB, and never at the cost of the refresh's own result."""
    import logging

    if not getattr(settings, "GRAPHDB_ENABLED", False):
        return
    try:
        from helpdesk.services.concept_vectors import build_concept_vectors

        logging.getLogger(__name__).info("concept vectors after refresh: %s", build_concept_vectors())
    except Exception:
        logging.getLogger(__name__).warning("concept vectors not rebuilt after the refresh", exc_info=True)


def _check_datex() -> None:
    """Look for changes at the DATEX II portal and record the result (services/datex_check.py).

    A check only reports: it never indexes, and neither a change nor a failure fails the nightly task, whose
    outcome stays that of the git sources."""
    if not settings.DATEX_CHECK_ENABLED:
        return
    try:
        result = check_and_record()
        logging.getLogger(__name__).info("DATEX II check: %s: %s", result.status, result.summary())
    except Exception:
        logging.getLogger(__name__).warning("DATEX II check not run", exc_info=True)


@shared_task(name="helpdesk.refresh_source_indexes")
def refresh_source_indexes() -> dict:
    """Scheduled refresh of every indexed standards repository (see services/source_refresh.py).

    A repository that fails is reported, the others still run; the task then fails so the
    problem shows up in the worker log instead of passing silently.
    """

    result = refresh_all_sources()
    _refresh_concept_vectors()
    _check_datex()
    if result["status"] in {"partial", "failed"}:
        failures = {name: row.get("error", "unknown error") for name, row in result["results"].items() if row["status"] != "ok"}
        raise SourceRefreshError(f"Source refresh {result['status']}: {failures or result.get('reason')}")
    return result


@shared_task(name="helpdesk.harvest_source", bind=True)
def harvest_source(self, name: str, full: bool = False) -> dict:
    """Harvest one configured source for the editor (Harvest & Index): fetch, index, load its ontology.

    Same path as the scheduled refresh, so both share the checkout and its lock. The result row is
    returned, not raised, so the editor can show why a harvest failed or was skipped.
    """

    if self.request.id and not self.request.is_eager:  # eager runs (tests) have no result backend
        self.update_state(state="STARTED", meta={"source": name})
    return refresh_all_sources(only=[name], full=full)


@shared_task(name="helpdesk.run_semantic_clustering_batch")
def run_semantic_clustering_batch() -> dict:
    """Scheduled semantic clustering batch over recent question events."""

    result = build_semantic_clusters(
        window_days=settings.SEMANTIC_CLUSTER_WINDOW_DAYS,
        min_cluster_size=settings.SEMANTIC_CLUSTER_MIN_SIZE,
        similarity_threshold=settings.SEMANTIC_CLUSTER_SIMILARITY_THRESHOLD,
        max_events=settings.SEMANTIC_CLUSTER_MAX_EVENTS,
    )
    return {
        "status": "ok",
        "generatedAt": result["generatedAt"],
        "windowDays": result["windowDays"],
        "totalEvents": result["totalEvents"],
        "clusteredEvents": result["clusteredEvents"],
        "singletonEvents": result["singletonEvents"],
        "clusterCount": len(result["clusters"]),
    }
