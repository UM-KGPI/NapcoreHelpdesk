"""
Semantic parsing of natural-language questions into structured query objects.

Extracts intent, core concepts, normativity signals, and candidate standards
from a question string. The resulting SemanticQuery drives SPARQL rule
evaluation and retrieval scope filtering in downstream services.

Requirements & design: Andrej Tibaut, Sara Guerra de Oliveira (UM KGPI)
Created: 2026-04-16  |  Modified: 2026-10-18
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from functools import lru_cache
import unicodedata

from django.conf import settings

from helpdesk.services.graphdb_connector import GraphDBConnector
from helpdesk.services.semantic_graph import (
    GRAPH_CONCEPT_ALIASES,
    expand_graph_concepts,
    extract_graph_concepts,
    get_concept_transmodel_ids,
)
from helpdesk.services.retrieval_gateway import concept_no_boost_kinds, no_boost_question_concepts

TRANSMODEL_NAMESPACE = "https://transmodel-cen.eu/6.2/"
UNKNOWN_CONCEPT_SENTINEL = "unknown-concept"

_IDENTIFIER_PATTERN = re.compile(r"\b[A-Z][A-Za-z0-9]{2,}\b")
_WHITESPACE_PATTERN = re.compile(r"\s+")
_TOKEN_PATTERN = re.compile(r"[^\W_]+")
_MAX_CORE_CONCEPT_CANDIDATES = 6

# (endpoint, repository, term lowered) -> (core concept IRIs, expiry). One GraphDB query per term took ~0.17 s, about
# four per question one after another: 0.64 s of the question's parsing (dev, 2026-11-09). An empty result is kept
# for a shorter time: a failed query also returns nothing.
_ANCHOR_CACHE: dict[tuple[str, str, str], tuple[list[str], float]] = {}
_ANCHOR_TTL_SECONDS = 3600.0
_ANCHOR_EMPTY_TTL_SECONDS = 600.0
_ANCHOR_WORKERS = 4


def _anchor_terms(connector, terms: list[str]) -> dict[str, list[str]]:
    """Each term's core concepts: cached ones from the cache, the rest queried in parallel (HTTP only, no
    database connection), each worker under a copy of the request's context so its timings still count."""
    import contextvars
    import time
    from concurrent.futures import ThreadPoolExecutor

    now = time.monotonic()
    found: dict[str, list[str]] = {}
    missing: list[str] = []
    for term in dict.fromkeys(terms):
        key = (connector.endpoint_url, connector.repository, term.strip().lower())
        cached = _ANCHOR_CACHE.get(key)
        if cached is not None and cached[1] > now:
            found[term] = cached[0]
        else:
            missing.append(term)
    if len(missing) == 1:
        results = [connector.anchor_term_to_core_concepts(missing[0])]
    elif missing:
        with ThreadPoolExecutor(max_workers=min(_ANCHOR_WORKERS, len(missing))) as pool:
            futures = [
                pool.submit(contextvars.copy_context().run, connector.anchor_term_to_core_concepts, term) for term in missing
            ]
            results = [future.result() for future in futures]
    else:
        results = []
    for term, iris in zip(missing, results):
        found[term] = iris
        ttl = _ANCHOR_TTL_SECONDS if iris else _ANCHOR_EMPTY_TTL_SECONDS
        _ANCHOR_CACHE[(connector.endpoint_url, connector.repository, term.strip().lower())] = (iris, now + ttl)
    return found

_LOW_VALUE_TOKENS = {
    "show",
    "give",
    "tell",
    "what",
    "where",
    "when",
    "which",
    "with",
    "from",
    "into",
    "this",
    "that",
    "please",
}

_STANDARD_BY_NAMESPACE = {
    "netex": "NeTEx",
    "opra": "OpRa",
    "siri": "SIRI",
    "transmodel": "Transmodel",
}

_STANDARD_KEYWORD_PATTERNS: dict[str, re.Pattern] = {
    "NeTEx": re.compile(r"\bnetex\b", re.IGNORECASE),
    "SIRI": re.compile(r"\bsiri\b", re.IGNORECASE),
    "OpRa": re.compile(r"\bopra\b", re.IGNORECASE),
    "Transmodel": re.compile(r"\btransmodel\b", re.IGNORECASE),
    # NAPCORE's metadata profile, also asked about as DCAT-AP or DCAT (its base vocabularies).
    "mobilityDCAT-AP": re.compile(r"\b(?:mobility\s*-?\s*)?dcat(?:\s*-?\s*ap)?\b", re.IGNORECASE),
    # The INSPIRE Transport Networks specification and code lists (services/inspire.py). "INSPIRE" as part
    # of the Directive's name ("INSPIRE Directive", "INSPIRE-Richtlinie", "direktiva INSPIRE") names the act,
    # which is in "EU legislation", not the specification.
    "INSPIRE": re.compile(
        r"(?<!directive )(?<!direktiva )(?<!directiva )(?<!direttiva )(?<!directive de la )(?<!richtlinie )"
        r"\binspire\b(?![\s-]*(?:directive|richtlinie|direktiv\w*|directiva|direttiva))",
        re.IGNORECASE,
    ),
    # DATEX II, the road traffic and travel information standard (CEN/TS 16157; services/datex.py).
    "DATEX II": re.compile(r"\bdatex(?:\s*-?\s*(?:ii|2|3))?\b|\b16157\b", re.IGNORECASE),
    # TN-ITS, road attribute updates (CEN/TS 17268; DATEX II Part 14 is CEN/TS 16157-14).
    "TN-ITS": re.compile(r"\btn\s*-?\s*its\b|\b17268\b|\b16157-14\b", re.IGNORECASE),
    # Words for legislation in the languages questions arrive in. The indexed acts themselves (names,
    # acronyms, numbers) and the terms they define come from services/regulations.py, see
    # _legislation_identifier_pattern. Not "legal": NeTEx uses it for organisations (legal entity).
    "EU legislation": re.compile(
        r"\b(?:eur-lex|delegated (?:act|regulation)|implementing (?:act|regulation)|tsi"
        r"|regulations?|directives?|legislation"
        r"|uredb\w*|direktiv\w*|zakonodaj\w*|verordnung\w*|richtlinie\w*|gesetzgebung"
        r"|r[eè]glements?|l[ée]gislation|regolament\w*|direttiv\w*|normativ\w*|reglamentos?|directivas?)\b",
        re.IGNORECASE,
    ),
    # NAPCORE, the coordination platform of the National Access Points and National Bodies: its pages and
    # deliverables on napcore.eu (services/napcore_site.py). Also the NAP / National Body vocabulary in the
    # languages questions arrive in, since those questions are answered from NAPCORE's material.
    "NAPCORE": re.compile(
        r"\b(?:napcore|naps?|national access points?|national bod(?:y|ies)|compliance assessments?"
        r"|self[- ]declarations?|mobility data days|nacionaln\w* dostopn\w* to[čc]k\w*|nacionaln\w* organ\w*"
        r"|nationale[nr]? zugangspunkt\w*|points? d'acc[èe]s nationa\w*|punto de acceso nacional"
        r"|punto di accesso nazionale)\b",
        re.IGNORECASE,
    ),
}

# Scopes in _STANDARD_KEYWORD_PATTERNS that are sources about the standards, not standards themselves.
NAPCORE_SCOPE = "NAPCORE"
_NON_STANDARD_SCOPES = frozenset({"EU legislation", NAPCORE_SCOPE})


def is_standard_name(phrase: str) -> bool:
    """Whether the phrase is, as a whole, the name of one of the standards ("NeTEx", "DATEX II")."""
    phrase = (phrase or "").strip()
    return bool(phrase) and any(
        pattern.fullmatch(phrase) for name, pattern in _STANDARD_KEYWORD_PATTERNS.items() if name not in _NON_STANDARD_SCOPES
    )

def names_standard(text: str) -> bool:
    """Whether the text names one of the standards ("NeTEx", "DATEX II"), by the keywords the question parser uses.

    "EU legislation" and NAPCORE do not count: they are sources about the standards, and "the NAPCORE
    Helpdesk" or "the regulation" names no standard.
    """
    return any(
        pattern.search(text or "") for name, pattern in _STANDARD_KEYWORD_PATTERNS.items() if name not in _NON_STANDARD_SCOPES
    )


# The first intent that matches wins. Comparison comes right after normative_status: a question that
# asks for a difference ("what is X and how does it differ from Y") is a comparison whatever else it asks.
_INTENT_PATTERNS = {
    "normative_status": [r"\bshall\b", r"\bmust\b", r"\bshould\b", r"\bmay\b"],
    "comparison": [
        r"\bcompar(?:e|es|ed|ing|ison|isons)\b",
        r"\bdiffer(?:s|ed|ing|ence|ences)?\b",
        r"\bdifferent (?:from|than|to)\b",
        r"\bvs\b",
        r"\bversus\b",
    ],
    "definition": [r"\bwhat is\b", r"\bdefine\b", r"\bmeaning of\b"],
    "location": [r"\bwhere\b", r"\bin which\b", r"\bwhich file\b"],
    "cross_standard_relation": [r"\brelate\b", r"\bcross[- ]standard\b", r"\bbetween\b"],
}


@dataclass(frozen=True)
class SemanticQuery:
    intent: str
    normativity: str
    core_concept: str
    core_concepts: list[str]
    ambiguous_core_concept: bool
    candidate_standards: list[str]
    original_terms: list[str]
    confidence: dict[str, float]
    # What the ontology associates with the concept. It no longer decides which standards are
    # searched (candidate_standards comes from the question text alone); the abstention rules
    # read it so that their decisions stay as they were.
    discovered_standards: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "intent": self.intent,
            "normativity": self.normativity,
            "coreConcept": self.core_concept,
            "coreConcepts": self.core_concepts,
            "ambiguousCoreConcept": self.ambiguous_core_concept,
            "candidateStandards": self.candidate_standards,
            "originalTerms": self.original_terms,
            "confidence": self.confidence,
        }


class QuestionParsingService:
    """Deterministic semantic preprocessing before retrieval and generation.

    This service intentionally avoids statistical NLP steps and instead uses
    controlled normalization, rule-first intent detection, and ontology-driven
    concept extraction.
    """

    def parse(self, text: str, requested_scope: list[str] | None = None) -> SemanticQuery:
        normalized = self._normalize_text(text)
        intent = self._detect_intent(normalized)
        normativity = self._detect_normativity(normalized)

        # Opt-in sources' concepts (TN-ITS) only when the question's scope names the source.
        concept_scope = requested_scope or self._scan_standard_keywords(normalized)
        direct_concepts = extract_graph_concepts(normalized, word_variants=True, scope=concept_scope)
        expanded_concepts = expand_graph_concepts(direct_concepts, hops=1)
        all_concepts = direct_concepts | expanded_concepts
        # A concept whose every matching label is a function word ("from", "with", "is for": relation names of
        # Transmodel) names nothing in the question. Retrieval already ignores it (no concept boost, kind "stop");
        # it must not become a core concept either, or it lowers the concept confidence and makes the question
        # look ambiguous. Standards are still discovered from all the concepts, as before.
        function_word_concepts = self._function_word_concepts(normalized, direct_concepts)
        if function_word_concepts:
            kept = direct_concepts - function_word_concepts
            core_basis = (kept | expand_graph_concepts(kept, hops=1)) if kept else set()
        else:
            core_basis = all_concepts

        original_terms = self._extract_original_terms(normalized)
        graphdb_core_concepts = self._anchor_with_graphdb(original_terms)
        raw_core_concepts = graphdb_core_concepts or self._anchor_candidates_to_concepts(core_basis)
        core_concepts = self._rank_and_cap_core_concepts(raw_core_concepts, normalized)
        core_concept = core_concepts[0] if core_concepts else UNKNOWN_CONCEPT_SENTINEL
        ambiguous_core_concept = len(core_concepts) > 1
        discovered_standards = self._discover_standards(
            concept_ids=all_concepts,
            requested_scope=requested_scope,
            core_concepts=core_concepts,
        )

        # The standards searched come from the question alone: the requested scope, else the
        # standards it names, else none (all standards). The ontology's idea of which standards
        # realise the concept used to decide this, and for most concepts it listed NeTEx first:
        # a question that said "SIRI" was answered from NeTEx's copies of SIRI files (#42), and a
        # question naming no standard was cut to NeTEx whatever it was about (#43).
        if requested_scope:
            candidate_standards = list(dict.fromkeys(requested_scope))
        else:
            candidate_standards = self._scan_standard_keywords(normalized)
            # A term the EU acts define ("static travel and traffic data") points to the legislation when
            # nothing else points to a standard: no standard named, and every word the standards concepts
            # matched lies inside that term ("travel" in "travel data", "service" in "travel information
            # service"). "Show example for transport operator in NeTEx" and "How are transport operators
            # linked to lines?" stay standards questions.
            # NAPCORE is not a standard: "What is a national access point?" gets NAPCORE's pages and the acts.
            names_standard = any(c not in _NON_STANDARD_SCOPES for c in candidate_standards)
            if (
                not names_standard
                and LEGISLATION_SCOPE not in candidate_standards
                and _legislation_term_covers(text, direct_concepts)
            ):
                candidate_standards = [*candidate_standards, LEGISLATION_SCOPE]

        concept_confidence = self._concept_confidence(core_concepts)
        intent_confidence = self._intent_confidence(intent=intent, requested_scope=requested_scope)
        confidence = {
            "intent": intent_confidence,
            "concept": concept_confidence,
        }

        return SemanticQuery(
            intent=intent,
            normativity=normativity,
            core_concept=core_concept,
            core_concepts=core_concepts,
            ambiguous_core_concept=ambiguous_core_concept,
            candidate_standards=candidate_standards,
            original_terms=original_terms,
            confidence=confidence,
            discovered_standards=discovered_standards,
        )

    def _normalize_text(self, text: str) -> str:
        canonical = unicodedata.normalize("NFKC", text or "")
        canonical = canonical.replace("\u00a0", " ")
        return _WHITESPACE_PATTERN.sub(" ", canonical).strip()

    def _detect_intent(self, text: str) -> str:
        lowered = text.lower()
        for intent, patterns in _INTENT_PATTERNS.items():
            if any(re.search(pattern, lowered) for pattern in patterns):
                return intent
        return "unknown"

    def _detect_normativity(self, text: str) -> str:
        lowered = text.lower()
        if re.search(r"\b(shall|must|required)\b", lowered):
            return "mandatory"
        if re.search(r"\bshould\b", lowered):
            return "recommended"
        if re.search(r"\bmay\b", lowered):
            return "optional"
        return "unspecified"

    def _extract_original_terms(self, text: str) -> list[str]:
        # Keep important identifier-like terms (e.g., NeTEx, ServiceJourneyPattern)
        # but also include meaningful lowercase intent tokens such as line/stop/example.
        ordered_terms: list[str] = []
        seen: set[str] = set()

        for token in _IDENTIFIER_PATTERN.findall(text):
            normalized = token.strip()
            key = normalized.lower()
            if key in _LOW_VALUE_TOKENS:
                continue
            if normalized and key not in seen:
                ordered_terms.append(normalized)
                seen.add(key)

        for token in re.split(r"[\W_]+", text):
            normalized = token.strip()
            if len(normalized) < 4:
                continue
            key = normalized.lower()
            if key in _LOW_VALUE_TOKENS:
                continue
            if key not in seen:
                ordered_terms.append(normalized)
                seen.add(key)

        return ordered_terms[:12]

    def _rank_and_cap_core_concepts(self, core_concepts: list[str], text: str) -> list[str]:
        if not core_concepts:
            return []

        question_tokens = set(_TOKEN_PATTERN.findall(text.lower()))

        def score(candidate: str) -> tuple[int, int, int]:
            local = candidate.split(":", 1)[-1].lower()
            local_tokens = set(_TOKEN_PATTERN.findall(local.replace("-", " ").replace("_", " ")))
            overlap = len(question_tokens.intersection(local_tokens))
            substring_hit = 1 if local and local in text.lower() else 0
            # Prefer shorter canonical IDs when all else is equal.
            return (overlap, substring_hit, -len(local))

        ranked = sorted(set(core_concepts), key=score, reverse=True)
        return ranked[:_MAX_CORE_CONCEPT_CANDIDATES]

    def _concept_confidence(self, core_concepts: list[str]) -> float:
        if not core_concepts:
            return 0.45
        if len(core_concepts) == 1:
            return 0.95
        if len(core_concepts) <= 3:
            return 0.78
        return 0.62

    def _intent_confidence(self, intent: str, requested_scope: list[str] | None) -> float:
        if intent == "unknown":
            return 0.6
        if not requested_scope and intent in {"cross_standard_relation", "comparison"}:
            return 0.85
        return 0.9

    def _function_word_concepts(self, text: str, concept_ids: set[str]) -> set[str]:
        """The concepts all of whose matching labels hold no search term (retrieval's "stop" kind). Follows
        RETRIEVAL_CONCEPT_NO_BOOST_MATCHES: with "stop" left out of it, no concept is set aside."""
        if not concept_ids or "stop" not in concept_no_boost_kinds():
            return set()
        return no_boost_question_concepts(text, concept_ids, frozenset({"stop"}))

    def _anchor_candidates_to_concepts(self, concept_ids: set[str]) -> list[str]:
        """Resolve recognized glossary concepts to a core-concept identity.

        Tries the static, GraphDB-independent Transmodel pivot first. If it
        resolves nothing -- e.g. the concept has no Transmodel alignment yet
        -- fall back to the glossary concept IDs themselves rather than
        returning nothing: a recognized concept with no cross-standard
        alignment is not the same as recognizing nothing at all, and
        treating it as such previously made the sentinel fire even when
        extract_graph_concepts had matched something (e.g. "vehicle
        journey" -> netex:VehicleJourney).
        """
        transmodel_ids = sorted(get_concept_transmodel_ids(concept_ids))
        if transmodel_ids:
            return [f"transmodel:{tm_id.split(':', 1)[-1]}" for tm_id in transmodel_ids]
        return sorted(concept_ids)

    def _discover_standards(
        self,
        concept_ids: set[str],
        requested_scope: list[str] | None,
        core_concepts: list[str],
    ) -> list[str]:
        if requested_scope:
            return list(dict.fromkeys(requested_scope))

        graphdb_standards = self._discover_standards_with_graphdb(core_concepts)
        if graphdb_standards:
            return graphdb_standards

        discovered: list[str] = []
        for concept_id in sorted(concept_ids):
            namespace = concept_id.split(":", 1)[0].lower() if ":" in concept_id else ""
            standard = _STANDARD_BY_NAMESPACE.get(namespace)
            if standard and standard not in discovered:
                discovered.append(standard)
        return discovered

    def _graphdb_connector(self) -> GraphDBConnector | None:
        if not getattr(settings, "GRAPHDB_ENABLED", False):
            return None
        endpoint = getattr(settings, "GRAPHDB_SPARQL_ENDPOINT", "").strip()
        if not endpoint:
            return None
        return GraphDBConnector(
            endpoint_url=endpoint,
            repository=getattr(settings, "GRAPHDB_REPOSITORY", ""),
            timeout_seconds=getattr(settings, "GRAPHDB_TIMEOUT_SECONDS", 5),
        )

    def _anchor_with_graphdb(self, original_terms: list[str]) -> list[str]:
        connector = self._graphdb_connector()
        if connector is None:
            return []

        anchors = _anchor_terms(connector, original_terms)
        discovered: list[str] = []
        for term in original_terms:
            for iri in anchors.get(term, []):
                if not iri or not iri.startswith(TRANSMODEL_NAMESPACE):
                    continue
                # Present GraphDB anchors in the app core namespace expected by runtime trace.
                local = iri.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
                candidate = f"transmodel:{local}"
                if candidate not in discovered:
                    discovered.append(candidate)
                if len(discovered) >= _MAX_CORE_CONCEPT_CANDIDATES:
                    return discovered
        return discovered

    def _scan_standard_keywords(self, text: str) -> list[str]:
        """Return standards whose name appears verbatim in the question text."""
        found: list[str] = []
        for standard, pattern in _STANDARD_KEYWORD_PATTERNS.items():
            if pattern.search(text) or (standard == LEGISLATION_SCOPE and names_indexed_act(text)):
                found.append(standard)
        return found

    def _discover_standards_with_graphdb(self, core_concepts: list[str]) -> list[str]:
        connector = self._graphdb_connector()
        if connector is None:
            return []

        discovered: list[str] = []
        for core_concept in core_concepts:
            if core_concept.startswith("transmodel:"):
                local = core_concept.split(":", 1)[1]
                # The local name is already the exact Transmodel class (e.g.
                # STOP_PLACE), so there is a real IRI to query directly.
                iri = f"{TRANSMODEL_NAMESPACE}{local}"
                standards = connector.discover_standards_for_core_concept(iri)
            else:
                continue

            for standard in standards:
                normalized = standard.strip()
                if normalized and normalized not in discovered:
                    discovered.append(normalized)
        return discovered


# English function words (articles, pronouns, possessives, prepositions, conjunctions, auxiliaries).
_FUNCTION_WORDS = frozenset(
    "a an the it its it's he she we us you they them his her our your their this that these those i me my "
    "in on at to of for by as is am are was be been or and but if so no not do does did can may has had "
    "up out off via per".split()
)

LEGISLATION_SCOPE = "EU legislation"


@lru_cache(maxsize=1)
def _legislation_term_patterns() -> tuple[re.Pattern, re.Pattern, re.Pattern] | None:
    """(acronyms in capitals only, other acronyms, phrases) of the terms the indexed EU acts define."""
    from helpdesk.services.regulations import vocabulary_terms

    terms = sorted(set(vocabulary_terms()), key=len, reverse=True)
    if not terms:
        return None
    # An acronym whose lowercase form is an ordinary function word ("ITS" / "its") matches only in capitals;
    # other terms match in any case ("nap" in a Slovenian question), also in the plural.
    case_sensitive = [t for t in terms if t.isupper() and t.lower() in _FUNCTION_WORDS]
    any_case = [t for t in terms if t not in case_sensitive]

    def build(items, flags):
        joined = "|".join(re.escape(t) for t in items) or r"(?!x)x"
        return re.compile(rf"(?<![\w-])(?:{joined})s?(?![\w-])", flags)

    return build(case_sensitive, 0), build([t for t in any_case if t.isupper()], re.IGNORECASE), build(
        [t for t in any_case if not t.isupper()], re.IGNORECASE
    )


def _act_identifiers(act) -> set[str]:
    """How a question names an act: its names in parentheses ("MMTIS", "ITS Directive") and its number."""
    # Numbers: year first since 2015 ("2017/1926", "2007/2/EC"), number first before ("885/2013").
    numbers = re.findall(r"\d{4}/\d+(?:/E[UC])?|\b\d{1,4}/(?:19|20)\d\d\b", act.name)
    identifiers = set(re.findall(r"\(([^()]*[A-Za-z][^()]*)\)", act.name)) | set(numbers)
    identifiers.discard("EU")
    return identifiers


def _identifier_source(identifiers: set[str]) -> str | None:
    if not identifiers:
        return None
    alternatives = "|".join(re.escape(i).replace(r"\ ", r"[\s-]?") for i in sorted(identifiers, key=len, reverse=True))
    return rf"(?<![\w/])(?:{alternatives})(?![\w/])"


# Hyphens (also the non-breaking U+2011 and U+2010) and spaces separate the words of an act's subject alike.
_SUBJECT_SEPARATOR = r"[\s\-\u2010\u2011]+"


def _act_subject(act) -> str | None:
    """The act's subject, the words after "on" in its name: "safety-related traffic information" in
    "Delegated Regulation (EU) No 886/2013 on safety-related traffic information (SRTI)"."""
    match = re.search(r"\son ([^(),]+?)\s*(?:\(|,|$)", act.name)
    return match.group(1) if match else None


def _subject_source(subject: str | None) -> str | None:
    """The whole subject phrase, in any case and with any separator between its words, also in the plural."""
    if not subject:
        return None
    words = [w for w in re.split(_SUBJECT_SEPARATOR, subject) if w]
    return rf"(?<![\w\-\u2010\u2011])(?:{_SUBJECT_SEPARATOR.join(map(re.escape, words))})s?(?![\w\-\u2010\u2011])"


def _act_source(act) -> str | None:
    """How a question names the act: an identifier (_act_identifiers) or the act's whole subject phrase."""
    sources = [s for s in (_identifier_source(_act_identifiers(act)), _subject_source(_act_subject(act))) if s]
    return "|".join(sources) or None


@lru_cache(maxsize=1)
def _legislation_identifier_pattern() -> re.Pattern | None:
    """The indexed acts by their names in parentheses ("MMTIS", "ITS Directive"), numbers ("2017/1926") and
    subjects ("safety-related traffic information")."""
    from helpdesk.services.regulations import ACTS

    sources = [s for s in (_act_source(act) for act in ACTS) if s]
    return re.compile("|".join(sources), re.IGNORECASE) if sources else None


@lru_cache(maxsize=1)
def _act_patterns() -> tuple[tuple[str, re.Pattern], ...]:
    from helpdesk.services.regulations import ACTS

    sources = ((act.celex, _act_source(act)) for act in ACTS)
    return tuple((celex, re.compile(source, re.IGNORECASE)) for celex, source in sources if source)


def named_acts(text: str) -> list[str]:
    """CELEX numbers of the indexed acts the question names ("MMTIS" names the consolidated 2017/1926)."""
    return [celex for celex, pattern in _act_patterns() if pattern.search(text or "")]


def without_act_names(text: str) -> str:
    """The question with the words that name an indexed act taken out ("Which metadata does MMTIS require?" ->
    "Which metadata does require?"): what it asks of the act, not which act."""
    for _celex, pattern in _act_patterns():
        text = pattern.sub(" ", text or "")
    return re.sub(r"\s{2,}", " ", text or "").strip()


def names_indexed_act(text: str) -> bool:
    """Whether the question names one of the indexed EU acts. Terms the acts define (NAP, data holder) go
    through the conditional rule in parse instead."""
    pattern = _legislation_identifier_pattern()
    return bool(pattern and pattern.search(text or ""))


# Obligation language in the languages questions arrive in, and words that put a question in a legal frame.
_OBLIGATION_PATTERN = re.compile(
    r"\b(?:mandatory|compulsory|obligator\w*|obligations?|required|requires?|requirements?|must|have to|has to"
    r"|need to|pflicht\w*|verpflicht\w*|vorgeschrieben|obligatoire|exig\w*|obbligator\w*|obvez\w*|zahtev\w*"
    r"|obligatori\w*)\b",
    re.IGNORECASE,
)
# CamelCase schema artifact names, as in relevance_check.
_ARTIFACT_TERM = re.compile(r"\b[A-Z][a-z]+[A-Z][A-Za-z]+\b")
_LEGAL_FRAME_PATTERN = re.compile(r"\b(?:legal(?:ly)?|laws?|EU|European Union|union)\b", re.IGNORECASE)


def legal_status_standards(text: str, concept_ids, scope: list[str] | None) -> list[str]:
    """Standards in the scope whose legal status the question asks about ("Is NeTEx mandatory in the EU?").

    The question names the standard, uses obligation language, and is about the standard as a whole: it
    has a legal frame (legal, law, EU), or no standards concept matched anything but the standard's own
    name and relations ("for", "required by"). "Which elements are mandatory in a NeTEx StopPlace?"
    matches StopPlace, so it is a schema question.
    """
    named = [s for s in (scope or []) if s in _STANDARD_KEYWORD_PATTERNS and s not in _NON_STANDARD_SCOPES]
    if not named or LEGISLATION_SCOPE in (scope or []) or not _OBLIGATION_PATTERN.search(text or ""):
        return []
    if _LEGAL_FRAME_PATTERN.search(text):
        return named
    # A schema artifact named in the question (VehicleActivity) makes it a schema question. "NeTEx" has the
    # same CamelCase shape, so the standards' own names do not count.
    for artifact in _ARTIFACT_TERM.findall(text):
        if not any(pattern.fullmatch(artifact) for pattern in _STANDARD_KEYWORD_PATTERNS.values()):
            return []
    for concept_id in concept_ids:
        local = concept_id.split(":", 1)[-1]
        if local[:1].islower():  # a relation (linkedTo, for, requiredBy), not a thing
            continue
        for alias in GRAPH_CONCEPT_ALIASES.get(concept_id, ()):
            match = re.search(rf"(?<![\w-]){re.escape(alias)}s?(?![\w-])", text, re.IGNORECASE)
            if match and not any(_STANDARD_KEYWORD_PATTERNS[s].fullmatch(match.group(0)) for s in named):
                return []
    return named


# "Standard(s)" in the languages questions arrive in ("normes", "Normen", "norma", "estándares", "standardi").
_STANDARD_WORD_PATTERN = re.compile(r"\b(?:standard\w*|norms?|normes?|normen|norma|normas|estándar(?:es)?)\b", re.IGNORECASE)


def asks_for_named_standards(text: str, scope: list[str] | None) -> bool:
    """Whether a legislation question asks which standards the acts name ("Which standards are mentioned in
    the MMTIS regulation?"), without naming one: by similarity, "standards" alone finds the acts' scope
    articles, not the provisions that list NeTEx or SIRI."""
    if LEGISLATION_SCOPE not in (scope or []) or not _STANDARD_WORD_PATTERN.search(text or ""):
        return False
    return not any(
        pattern.search(text) for name, pattern in _STANDARD_KEYWORD_PATTERNS.items() if name not in _NON_STANDARD_SCOPES
    )


def standards_named_in_legislation_question(text: str, scope: list[str] | None) -> list[str]:
    """Standards a legislation question names ("Does the TEL TSI reference Transmodel?"), in the order of
    _STANDARD_KEYWORD_PATTERNS. An act may name a standard only by its number and formal title, which
    similarity does not connect to the name the question uses."""
    if LEGISLATION_SCOPE not in (scope or []):
        return []
    return [
        name
        for name, pattern in _STANDARD_KEYWORD_PATTERNS.items()
        if name not in _NON_STANDARD_SCOPES and pattern.search(text or "")
    ]


def legislation_terms_in(text: str) -> list[str]:
    """Terms the indexed EU acts define that the question uses (docs/regulations/eu-legislation-definitions.ttl)."""
    patterns = _legislation_term_patterns()
    if not patterns:
        return []
    return [match.group(0) for pattern in patterns for match in pattern.finditer(text or "")]


def _legislation_term_covers(text: str, concept_ids) -> bool:
    """Whether a defined legal term is the question's most specific match: it is used, and every span the
    standards concepts matched (any alias of a concept found in the question's words) lies inside it."""
    patterns = _legislation_term_patterns()
    if not patterns:
        return False
    legal_spans = [match.span() for pattern in patterns for match in pattern.finditer(text or "")]
    if not legal_spans:
        return False
    for concept_id in concept_ids:
        for alias in GRAPH_CONCEPT_ALIASES.get(concept_id, ()):
            pattern = rf"(?<![\w-]){re.escape(alias)}s?(?![\w-])"
            for match in re.finditer(pattern, text or "", re.IGNORECASE):
                start, end = match.span()
                if not any(legal_start <= start and end <= legal_end for legal_start, legal_end in legal_spans):
                    return False
    return True


def parse_question_to_semantic_query(text: str, requested_scope: list[str] | None = None) -> SemanticQuery:
    return QuestionParsingService().parse(text=text, requested_scope=requested_scope)


def select_effective_scope(
    semantic_query: SemanticQuery, requested_scope: list[str] | None
) -> tuple[list[str], bool]:
    """Return the standards an answer searches, and whether to ask the user to clarify.

    An explicit scope always wins. Otherwise the question's candidate standards are used.
    They are the standards the question names, so none is ever dropped: "How does SIRI
    use NeTEx?" is about both. When the core concept is ambiguous and several standards
    are named, the caller still adds a clarification note. The answer endpoints and the
    benchmark's --app-scope mode both call this, so they cannot drift apart.
    """

    if requested_scope:
        return list(requested_scope), False
    candidates = list(semantic_query.candidate_standards)
    return candidates, bool(semantic_query.ambiguous_core_concept and len(candidates) > 1)


def has_scope_hint(semantic_query, effective_scope: list[str]) -> bool:
    """Whether the question gave any hint of the standards it concerns.

    True when a scope was requested or named, or the ontology recognised a standard for the concept.
    The abstention rules use it (not the searched scope) so that dropping the ontology from scope
    selection does not make them refuse questions they used to answer.
    """

    return bool(effective_scope) or bool(getattr(semantic_query, "discovered_standards", None))
