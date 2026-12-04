"""
Domain models for the NapcoreHelpdesk system.

Covers the source index (SourceChunk, IndexedSourceFile, IndexRunMetric),
question orchestration outcomes (QuestionEvent, RetrievalEvent, AnswerEvidenceLink),
FAQ storage (FAQEntry, FAQVersion), ontology versioning (OntologyAssetVersion),
provenance records (EvidenceProvenance), and the editorial review queue
(EditorialQueueItem, EditorialQueueTransition).

The editorial queue uses a five-state life cycle: in_review → approved/rejected,
approved → revoked, rejected → reopen → in_review. Transition guards and role
constraints live in services/editorial_workflow.py, not here.

Requirements & design: Andrej Tibaut, Sara Guerra de Oliveira (UM KGPI)
Created: 2026-03-28  |  Modified: 2026-10-26
"""

from django.db import models
import uuid

from helpdesk.db_fields import PortableVectorField


class TimestampedModel(models.Model):
    """Shared timestamp fields for future domain models."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class SourceChunk(TimestampedModel):
    """Persisted retrieval index chunks from approved repositories."""

    # Source provenance fields used for policy checks and citation rendering.
    repository_url = models.URLField()
    commit_sha = models.CharField(max_length=64)
    source_path = models.CharField(max_length=512)
    chunk_id = models.CharField(max_length=128, unique=True)
    label = models.CharField(max_length=255, blank=True)

    # Indexed content and retrieval metadata.
    text = models.TextField()
    standards_scope = models.JSONField(default=list, blank=True)
    quality_score = models.FloatField(default=0.5)
    # Structure-aware chunking metadata.
    chunk_type = models.CharField(max_length=32, default="prose", blank=True)
    doc_type = models.CharField(max_length=32, default="guide", blank=True)
    heading = models.CharField(max_length=512, blank=True)
    structured_metadata = models.JSONField(default=dict, blank=True)
    # PostgreSQL uses pgvector; PortableVectorField keeps value normalization centralized.
    embedding_vector = PortableVectorField(dimensions=1536, default=list, blank=True)
    # The vector of the other embedding backend (hash or semantic), filled by reembed_chunks so that
    # switching EMBEDDING_BACKEND is a swap of the two columns; empty after the chunk's text changes.
    alternate_vector = PortableVectorField(dimensions=1536, null=True, blank=True, default=None)

    class Meta:
        ordering = ["-quality_score", "source_path", "chunk_id"]
        indexes = [
            models.Index(fields=["repository_url"]),
            models.Index(fields=["source_path"]),
            models.Index(fields=["quality_score"]),
        ]

    @property
    def source_url(self) -> str:
        """Final link of a source that is not a repository file, e.g. an article on EUR-Lex (issue #91)."""
        return (self.structured_metadata or {}).get("sourceUrl", "")

    def __str__(self):
        return f"SourceChunk(chunk_id={self.chunk_id}, source_path={self.source_path})"


class IndexedSourceFile(TimestampedModel):
    """Tracks per-file hash and commit for incremental index runs."""

    # Uniqueness is enforced on (repository_url, source_path) to represent one tracked file.
    repository_url = models.URLField()
    source_path = models.CharField(max_length=512)
    commit_sha = models.CharField(max_length=64)
    content_hash = models.CharField(max_length=64)
    # For XSD files: {"includes": [...], "uses": {type: [declarations using it]}},
    # written at index time so schema comparisons follow every refresh.
    schema_references = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["repository_url", "source_path"]
        constraints = [
            models.UniqueConstraint(
                fields=["repository_url", "source_path"],
                name="uniq_indexed_source_file_repo_path",
            )
        ]

    def __str__(self):
        return f"IndexedSourceFile(repo={self.repository_url}, path={self.source_path})"


class IndexRunMetric(TimestampedModel):
    """Telemetry for index build executions."""

    STATUS_SUCCESS = "success"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_SUCCESS, "Success"),
        (STATUS_FAILED, "Failed"),
    ]

    MODE_FULL = "full"
    MODE_INCREMENTAL = "incremental"
    MODE_CHOICES = [
        (MODE_FULL, "Full"),
        (MODE_INCREMENTAL, "Incremental"),
    ]

    # Run context.
    repository_url = models.URLField()
    repository_path = models.CharField(max_length=1024)
    profile = models.CharField(max_length=64, default="default")
    mode = models.CharField(max_length=32, choices=MODE_CHOICES)
    status = models.CharField(max_length=32, choices=STATUS_CHOICES)

    # Aggregated counters for this run.
    scanned_files = models.IntegerField(default=0)
    skipped_files = models.IntegerField(default=0)
    created_chunks = models.IntegerField(default=0)
    updated_chunks = models.IntegerField(default=0)
    deleted_chunks = models.IntegerField(default=0)

    # Operational diagnostics.
    duration_ms = models.IntegerField(default=0)
    error_message = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"IndexRunMetric(repo={self.repository_url}, mode={self.mode}, status={self.status})"


class QuestionEvent(TimestampedModel):
    """Stores a full answer orchestration outcome for analytics and traceability."""

    MODE_FAQ = "faq"
    MODE_RAG = "rag"
    MODE_ABSTAIN = "abstain"
    MODE_CHOICES = [
        (MODE_FAQ, "FAQ"),
        (MODE_RAG, "RAG"),
        (MODE_ABSTAIN, "Abstain"),
    ]

    REASON_INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    REASON_POLICY_BLOCK = "POLICY_BLOCK"
    REASON_RETRIEVAL_LOW_QUALITY = "RETRIEVAL_LOW_QUALITY"
    REASON_UNKNOWN = "UNKNOWN"
    ABSTENTION_REASON_CHOICES = [
        (REASON_INSUFFICIENT_EVIDENCE, "Insufficient evidence"),
        (REASON_POLICY_BLOCK, "Policy block"),
        (REASON_RETRIEVAL_LOW_QUALITY, "Retrieval low quality"),
        (REASON_UNKNOWN, "Unknown"),
    ]

    # Request identity and caller context.
    request_id = models.CharField(max_length=128, db_index=True)
    question = models.TextField()
    session_id = models.CharField(max_length=128, blank=True)
    user_id = models.CharField(max_length=128, blank=True)
    standards_scope = models.JSONField(default=list, blank=True)
    language = models.CharField(max_length=16, default="en")

    # Final answer result selected by orchestration.
    mode = models.CharField(max_length=16, choices=MODE_CHOICES)
    confidence = models.FloatField(default=0.0)
    answer = models.TextField(blank=True)
    abstained = models.BooleanField(default=False)
    abstention_reason = models.CharField(
        max_length=64,
        choices=ABSTENTION_REASON_CHOICES,
        null=True,
        blank=True,
    )
    review_required = models.BooleanField(default=False)
    user_likes = models.BooleanField(default=False)
    user_dislikes = models.BooleanField(default=False)
    answer_success = models.BooleanField(null=True, blank=True)
    citation_click_count = models.IntegerField(default=0)

    # Trace links used by downstream debugging and editorial workflows.
    matched_faq_entry_id = models.CharField(max_length=128, null=True, blank=True)
    retrieval_event_ids = models.JSONField(default=list, blank=True)
    evidence_link_ids = models.JSONField(default=list, blank=True)
    trace = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"QuestionEvent(id={self.id}, mode={self.mode}, request_id={self.request_id})"


class FAQEntry(TimestampedModel):
    """Canonical FAQ intent entity used by the FAQ-first orchestration path."""

    faq_entry_id = models.CharField(max_length=128, unique=True)
    normalized_intent = models.CharField(max_length=512)
    standards_scope = models.JSONField(default=list, blank=True)
    keyword_tokens = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["faq_entry_id"]
        indexes = [
            models.Index(fields=["faq_entry_id"], name="faqentry_id_idx"),
            models.Index(fields=["is_active"], name="faqentry_active_idx"),
        ]

    def __str__(self):
        return f"FAQEntry(faq_entry_id={self.faq_entry_id})"


class FAQVersion(TimestampedModel):
    """Versioned FAQ answer record to preserve history of canonical responses."""

    faq_entry = models.ForeignKey(
        FAQEntry,
        on_delete=models.CASCADE,
        related_name="versions",
    )
    version = models.IntegerField(default=1)
    answer = models.TextField()
    citations = models.JSONField(default=list, blank=True)
    confidence = models.FloatField(default=0.85)
    review_required = models.BooleanField(default=False)
    is_published = models.BooleanField(default=True)
    # True: the answer API serves this text and its citations as stored when the entry matches (no retrieval,
    # no model call). False: the stored text is only a hint for a generated answer (see views.py).
    serve_as_written = models.BooleanField(default=False)

    class Meta:
        ordering = ["faq_entry", "-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["faq_entry", "version"],
                name="uniq_faq_version_per_entry",
            )
        ]
        indexes = [
            models.Index(fields=["is_published"], name="faqversion_pub_idx"),
        ]

    def __str__(self):
        return f"FAQVersion(entry={self.faq_entry.faq_entry_id}, version={self.version})"


class RetrievalEvent(TimestampedModel):
    """Per-chunk retrieval telemetry emitted by the RAG fallback flow."""

    retrieval_event_id = models.CharField(max_length=128, unique=True)
    question_event = models.ForeignKey(
        QuestionEvent,
        on_delete=models.CASCADE,
        related_name="retrieval_events",
    )
    repository_url = models.URLField()
    commit_sha = models.CharField(max_length=64)
    source_path = models.CharField(max_length=512)
    chunk_id = models.CharField(max_length=128)
    score = models.FloatField(default=0.0)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["retrieval_event_id"], name="ret_event_id_idx"),
            models.Index(fields=["repository_url"], name="ret_repo_idx"),
            models.Index(fields=["source_path"], name="ret_source_idx"),
        ]

    def __str__(self):
        return (
            f"RetrievalEvent(retrieval_event_id={self.retrieval_event_id}, "
            f"chunk_id={self.chunk_id})"
        )


class AnswerEvidenceLink(TimestampedModel):
    """Persisted claim/evidence links to support answer auditability."""

    evidence_link_id = models.CharField(max_length=128, unique=True)
    question_event = models.ForeignKey(
        QuestionEvent,
        on_delete=models.CASCADE,
        related_name="answer_evidence_links",
    )
    answer_id = models.CharField(max_length=128)
    repository_url = models.URLField()
    commit_sha = models.CharField(max_length=64)
    source_path = models.CharField(max_length=512)
    chunk_id = models.CharField(max_length=128)
    label = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["evidence_link_id"], name="evlink_id_idx"),
            models.Index(fields=["answer_id"], name="evlink_answer_idx"),
            models.Index(fields=["source_path"], name="evlink_source_idx"),
        ]

    def __str__(self):
        return (
            f"AnswerEvidenceLink(evidence_link_id={self.evidence_link_id}, "
            f"answer_id={self.answer_id})"
        )


class OntologyAssetVersion(TimestampedModel):
    """Tracks versioned ontology assets loaded into the semantic layer."""

    ontology_key = models.CharField(max_length=64, unique=True)
    file_path = models.CharField(max_length=512)
    graph_uri = models.CharField(max_length=255)
    version = models.CharField(max_length=64)
    content_hash = models.CharField(max_length=64)
    graphdb_repository = models.CharField(max_length=255, blank=True)
    last_loaded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["ontology_key"]
        indexes = [
            models.Index(fields=["version"], name="ontology_version_idx"),
            models.Index(fields=["content_hash"], name="ontology_hash_idx"),
        ]

    def __str__(self):
        return f"OntologyAssetVersion(key={self.ontology_key}, version={self.version})"


class EvidenceProvenance(TimestampedModel):
    """Persisted provenance payload for answer evidence and rule derivations."""

    provenance_id = models.CharField(max_length=128, unique=True)
    question_event = models.ForeignKey(
        QuestionEvent,
        on_delete=models.CASCADE,
        related_name="evidence_provenance_records",
    )
    evidence_link = models.ForeignKey(
        AnswerEvidenceLink,
        on_delete=models.CASCADE,
        related_name="provenance_records",
    )
    core_concepts = models.JSONField(default=list, blank=True)
    ontology_versions = models.JSONField(default=list, blank=True)
    rule_conclusions = models.JSONField(default=list, blank=True)
    provenance_payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["provenance_id"], name="prov_id_idx"),
            models.Index(fields=["question_event"], name="prov_qevent_idx"),
        ]

    def __str__(self):
        return f"EvidenceProvenance(provenance_id={self.provenance_id})"


class EditorialQueueItem(TimestampedModel):
    """Represents a review unit routed to the editorial workflow."""

    REASON_LOW_CONFIDENCE = "LOW_CONFIDENCE"
    REASON_CITATION_GAP = "CITATION_GAP"
    REASON_POLICY_REVIEW = "POLICY_REVIEW"
    REASON_USER_ESCALATION = "USER_ESCALATION"
    REASON_CHOICES = [
        (REASON_LOW_CONFIDENCE, "Low confidence"),
        (REASON_CITATION_GAP, "Citation gap"),
        (REASON_POLICY_REVIEW, "Policy review"),
        (REASON_USER_ESCALATION, "User escalation"),
    ]

    PRIORITY_LOW = "low"
    PRIORITY_NORMAL = "normal"
    PRIORITY_HIGH = "high"
    PRIORITY_CHOICES = [
        (PRIORITY_LOW, "Low"),
        (PRIORITY_NORMAL, "Normal"),
        (PRIORITY_HIGH, "High"),
    ]

    STATUS_IN_REVIEW = "in_review"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_REVOKED = "revoked"
    STATUS_PUBLISHED = "published"
    STATUS_CHOICES = [
        (STATUS_IN_REVIEW, "In Review"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_REVOKED, "Revoked"),
        (STATUS_PUBLISHED, "Published"),
    ]

    # External/public identifier for queue integrations.
    queue_item_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    # Link back to the originating answer outcome.
    question_event = models.ForeignKey(
        QuestionEvent,
        on_delete=models.CASCADE,
        related_name="editorial_queue_items",
    )

    # Editorial routing metadata.
    reason = models.CharField(max_length=32, choices=REASON_CHOICES)
    priority = models.CharField(max_length=8, choices=PRIORITY_CHOICES, default=PRIORITY_NORMAL)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_IN_REVIEW)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"EditorialQueueItem(queue_item_id={self.queue_item_id}, status={self.status})"


class EditorialQueueTransition(TimestampedModel):
    """Audit record for state transitions performed on editorial queue items."""

    ACTION_REQUEST_CHANGES = "request_changes"
    ACTION_APPROVE = "approve"
    ACTION_REJECT = "reject"
    ACTION_REVOKE = "revoke"
    ACTION_PUBLISH = "publish"
    ACTION_REOPEN = "reopen"
    ACTION_CHOICES = [
        (ACTION_REQUEST_CHANGES, "Request changes"),
        (ACTION_APPROVE, "Approve"),
        (ACTION_REJECT, "Reject"),
        (ACTION_REVOKE, "Revoke"),
        (ACTION_PUBLISH, "Publish"),
        (ACTION_REOPEN, "Reopen"),
    ]

    queue_item = models.ForeignKey(
        EditorialQueueItem,
        on_delete=models.CASCADE,
        related_name="transitions",
    )
    action = models.CharField(max_length=32, choices=ACTION_CHOICES)
    from_status = models.CharField(max_length=16, choices=EditorialQueueItem.STATUS_CHOICES)
    to_status = models.CharField(max_length=16, choices=EditorialQueueItem.STATUS_CHOICES)
    actor_id = models.CharField(max_length=128, blank=True)
    actor_roles = models.JSONField(default=list, blank=True)
    comment = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return (
            f"EditorialQueueTransition(queue_item_id={self.queue_item.queue_item_id}, "
            f"action={self.action}, from={self.from_status}, to={self.to_status})"
        )


class EditorAccount(TimestampedModel):
    """A person allowed into the editor, signed in with GitHub (services/editor_accounts.py).

    An admin invites a GitHub login with roles; the first sign-in binds the account to the GitHub
    user id, so a later rename of the login keeps the account. Disabling an account (is_active)
    ends its access at the next request, as roles are read from here, not from the token.
    """

    ROLE_EDITOR = "editor"
    ROLE_REVIEWER = "reviewer"
    ROLE_PUBLISHER = "publisher"
    ROLE_ADMIN = "admin"
    ROLES = (ROLE_EDITOR, ROLE_REVIEWER, ROLE_PUBLISHER, ROLE_ADMIN)

    github_login = models.CharField(max_length=39, unique=True)  # stored lower-case; GitHub logins are case-insensitive
    github_id = models.BigIntegerField(null=True, blank=True, unique=True)
    name = models.CharField(max_length=255, blank=True)
    avatar_url = models.URLField(blank=True)
    roles = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    invited_by = models.CharField(max_length=39, blank=True)
    last_login_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["github_login"]

    def __str__(self):
        return f"EditorAccount({self.github_login}, roles={self.roles}, active={self.is_active})"


class ConceptVector(TimestampedModel):
    """A class of the ontology (Transmodel, NeTEx, SIRI, OpRa …) with its meaning as a vector, for finding the
    concepts a question is about by meaning rather than by label words (services/concept_vectors.py).

    Built from GraphDB (label, alternative labels, definition) and the alignment files (which standards
    implement a Transmodel class); embedded with the semantic embedder as a passage. text_hash lets a rebuild
    re-embed only concepts whose text changed.
    """

    concept_id = models.CharField(max_length=255, unique=True)  # "transmodel:DISTRIBUTION_CHANNEL"
    standard = models.CharField(max_length=32, db_index=True)  # "transmodel", "netex", …
    label = models.CharField(max_length=255)
    definition = models.TextField(blank=True)
    implemented_by = models.JSONField(default=list, blank=True)  # ["netex:DistributionChannel"]
    text_hash = models.CharField(max_length=64)
    vector = PortableVectorField(dimensions=384, null=True, blank=True, default=None)

    class Meta:
        ordering = ["concept_id"]

    def __str__(self):
        return f"ConceptVector({self.concept_id})"


class StandardCard(TimestampedModel):
    """The "about" text of one standard, cut verbatim from its own source by code (services/standard_card.py).

    One row per standard. A question that names two or more standards gets these texts as extra evidence blocks.
    The row records where the text comes from (repository or page URL, path, commit, heading) so the citation is the
    real README or page. No model writes it.
    """

    standard = models.CharField(max_length=64, unique=True)  # the scope name: "NeTEx", "DATEX II"
    repository_url = models.URLField(max_length=512)
    commit_sha = models.CharField(max_length=64)
    source_path = models.CharField(max_length=512)
    # The link of a page that is not a repository file; empty for a README, whose link is built from repository, commit and path.
    source_url = models.URLField(max_length=512, blank=True)
    heading = models.CharField(max_length=512)
    doc_type = models.CharField(max_length=32, default="docs", blank=True)
    text = models.TextField()  # the heading, a blank line, the section as the source has it
    text_hash = models.CharField(max_length=64)

    class Meta:
        ordering = ["standard"]

    def __str__(self):
        return f"StandardCard({self.standard}, {self.repository_url} {self.source_path})"
