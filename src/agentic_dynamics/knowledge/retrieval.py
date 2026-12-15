"""Deterministic retrieval and evidence-card derivation for the runtime-RAG layer.

The retrieval pipeline is deterministic from the raw work item up to the prompt
constructor call — no LLM query-rewriting in v1, because rewriting would entangle
candidate *recall* with constructor *quality* and add latency before any evidence
exists. The flow:

    raw work item ── planner ──▶ dense (Chroma) + lexical (Neo4j full-text) legs
        │                            (parallel, top-40 each)
        ▼
    rank fusion (RRF base × authority × freshness × exact-id × conflict)
        │
        ▼
    bounded graph expansion (decayed boost, NOT a third ranked peer)
        │
        ▼
    deduplicate + retain conflicts
        │
        ▼
    token-budgeted whole-chunk selection  ──▶ RetrievalAttempt (recorded BEFORE any LLM)

The math constants are *policy* constants, not learned truths: they are versioned
via ``WEIGHTS_VERSION`` and tagged ``[H]`` so a future ablation (the six-arm grid
in the design) can swap them.

Design: ``code_reviews/2026-08-15_rag-knowledge-base-proposal-review.md`` §7 and the
companion ``docs/rag_design.md`` §2.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from agentic_dynamics.knowledge.knowledge import Authority, compute_content_hash

# ── Versioned weights (policy constants, [H]) ───────────────────

WEIGHTS_VERSION = (
    "retrieval-weights/v2"  # [H] v2 = k3 adds the intent-conditional source-type priors.
)

RRF_K = 60.0  # [H] rank-smoothing constant in the RRF base.
LEXICAL_LEG_WEIGHT = 1.2  # [H] lexical leg is weighted above dense in the base.
DENSE_LEG_WEIGHT = 1.0  # [H]
EXACT_IDENTIFIER_MULTIPLIER = 1.15  # [H] quoted path/symbol/error/test-name match.
CONFLICT_MULTIPLIER = 0.70  # [H] unresolved contradictory evidence penalty.
EXACT_COMMIT_MULTIPLIER = 1.10  # [H] freshness bonus for the exact commit.

#: Authorities exempt from the store-level commit pre-filter (design B1). The commit
#: gate exists to keep another branch's **code** (``SOURCE``) from surfacing; the
#: knowledge authorities remain reachable across revisions because a measured finding
#: or a minted pattern is revision-independent. The values are the persisted metadata
#: strings — ``record.authority.name`` written by ``scripts/kb_worker.py``'s chroma and
#: kb-neo4j handlers — so the equality clauses match what is actually stored.
COMMIT_EXEMPT_AUTHORITY_NAMES: tuple[str, ...] = (
    Authority.MEASURED.name,
    Authority.DERIVED.name,
    Authority.ADVISORY.name,
)

GRAPH_DECAY = 0.7  # [H] 0.7 ** depth — a structural neighbor is categorically weaker.

DEFAULT_TOP_K = 40
DEFAULT_SEED_COUNT = 12
DEFAULT_RAG_TOKEN_LIMIT = 8000
DEFAULT_EXECUTOR_RAG_RATIO = 0.20

#: The declared overall wall-clock budget for one retrieval pass (delivery-simplification
#: Units 4-5). Legs are bounded at their transports too (ChromaStore session timeout /
#: ollama client timeout); this budget is the outer bound that keeps a leg which is stuck
#: below its transport from extending the pass. ``FINOPS_RETRIEVAL_BUDGET_S`` overrides.
RETRIEVAL_BUDGET_ENV = "FINOPS_RETRIEVAL_BUDGET_S"
DEFAULT_RETRIEVAL_BUDGET_S = 20.0

#: Graph expansion is part of the SAME declared budget (review finding P1): it receives the
#: remaining wall-clock as its own timeout and is skipped when less than this remains, with
#: a named cause — a blocked database request must never outlive the pass.
EXPANSION_MIN_BUDGET_S = 0.05

#: Per-DEPENDENCY in-flight capacity (review finding P1): one failed backend must never
#: monopolize the capacity a healthy fallback needs — dense and lexical have SEPARATE pools,
#: so stalled dense calls cannot refuse lexical launches. Workers are daemon threads, so a
#: leg stuck below its transport can never block process shutdown either.
RETRIEVAL_LEG_CAPACITY = {
    "dense": 2,
    "lexical": 2,
    "expansion": 1,
    "embedding": 2,
}
_LEG_SLOTS = {
    name: threading.BoundedSemaphore(capacity) for name, capacity in RETRIEVAL_LEG_CAPACITY.items()
}
REDUNDANCY_THRESHOLD = 0.92
#: The cosine-collapse embeds only the top-K candidates (by list order — the fused list is
#: score-ordered). Pairs beyond the cap default to 0.0 in the collapse (no dedupe), which is
#: semantically safe — a tail candidate is kept, it just never collapses a top candidate's
#: near-duplicate. The cap exists because the embed fan-out dominated the retrieve profile
#: (73 sequential HTTP embeds ≈ 29s of a 31.5s pass); without it every retrieve paid O(N)
#: round-trips for a dedupe that rarely fires beyond the head of the list.
COLLAPSE_EMBED_CAP = 24
DENSE_QUERY_MAX_TOKENS = 512  # [H] truncate the dense query at a recorded limit.

#: Authority trust multipliers for *retrieval fusion* (not a ranking of relevance).
#: POLICY is absent — pinned policy is read directly from the checkout, never
#: probabilistically retrieved, so it never appears in a candidate.
AUTHORITY_MULTIPLIER: dict[Authority, float] = {
    Authority.SOURCE: 1.15,
    Authority.MEASURED: 1.05,
    Authority.DERIVED: 1.00,
    Authority.ADVISORY: 0.80,
}

#: Freshness multipliers for advisory evidence by observed age.
ADVISORY_FRESH_30D = 0.90  # [H]
ADVISORY_FRESH_90D = 0.75  # [H] older advisory evidence is excluded entirely.

#: Graph-expansion relationship weights ([H]). CONTRADICTS always carries a conflict label.
#: CONTAINS + AFFECTS (design §5.5) let the executor traverse the versioned graph
#: (module/symbol containment, issue→symbol).
RELATIONSHIP_WEIGHTS: dict[str, float] = {
    "TESTED_BY": 1.0,
    "DEFINES": 1.0,
    "SUPERSEDES": 1.0,
    "CONTAINS": 0.9,
    "IMPORTS": 0.8,
    "CALLS": 0.8,
    "PRODUCED_BY": 0.8,
    "PRECEDES": 0.7,
    "AFFECTS": 0.7,
    "CONTRADICTS": 0.6,
}

CONFLICT_RELATIONSHIPS = frozenset({"CONTRADICTS"})

# ── Retrieval-ordering buckets (k3 — the finding-layer wave) ────
#
# The fusion ordering signal re-ranks *within comparable relevance* by query shape +
# source_type + evidence_class: a distilled finding/review surfaces above a bare code
# signature for a phase-objective/findings-shaped query, while a code-shaped query keeps
# code first. The buckets below are the unit the priors apply to (see
# :func:`source_ordering_bucket` for the mapping):
#
#   evidence  — typed distilled content carrying measured/derived evidence ([M]/[C]/[P]).
#   advisory  — typed distilled content carrying heuristic weight ([H] or unmarked).
#   code      — a bare code signature (``source_type == "code"``).
#   untyped   — an EMPTY ``source_type`` only. A typed record of an unknown type is still
#               a typed record and is never demoted into this bucket.
#
# The priors are intent-conditional (they only apply when the query classified as
# FINDINGS or CODE) and finite — a re-rank, never a filter, so no type is suppressed.

#: Code-shaped query priors ([H]): code stays first; distilled content is mildly de-ranked
#: so a code question keeps returning code signatures at comparable relevance. The untyped
#: bucket ties the LOWEST typed prior (0.85) so an empty-source_type record can never
#: out-rank a typed record it ties with (hard rule 4 — the equal-score tie-break finishes it).
CODE_QUERY_TYPE_PRIORS: dict[str, float] = {
    "code": 1.00,
    "evidence": 0.85,
    "advisory": 0.85,
    "untyped": 0.85,
}

#: Findings-shaped query priors ([H]): the untyped bucket ties ``code`` (the lowest typed
#: prior), so an empty-source_type record can never out-rank a code signature it ties with;
#: distilled content is boosted above both.
FINDINGS_QUERY_TYPE_PRIORS: dict[str, float] = {
    "evidence": 1.60,
    "advisory": 1.40,
    "code": 1.00,
    "untyped": 1.00,
}

#: Equal-score tie-break tiers (hard rule 4: an untyped record never outranks a typed one
#: at an equal fused score). Lower tier ranks first; tier 0 is the shape's preferred surface.
_FINDINGS_QUERY_TIERS: dict[str, int] = {"evidence": 0, "advisory": 1, "code": 2, "untyped": 3}
_CODE_QUERY_TIERS: dict[str, int] = {"code": 0, "evidence": 1, "advisory": 2, "untyped": 3}
_NEUTRAL_QUERY_TIERS: dict[str, int] = {"evidence": 1, "advisory": 1, "code": 1, "untyped": 2}

#: The k4 no-silent-empties reason (hard rule 4): a candidate whose store metadata carries no
#: ``source_type`` AND that no authoritative source typed (a ``source_type_resolver`` returned
#: nothing) is excluded from the top-K whenever the pool holds a typed candidate — an untyped
#: record never participates in selection ahead of a typed one. Recorded on the attempt so the
#: exclusion is audible, never silent.
UNTYPED_EXCLUDED_REASON = (
    "empty source_type: store metadata carries no type and no authoritative resolver typed it; "
    "excluded from selection because a typed candidate exists (hard rule 4 — an untyped record "
    "never participates in selection ahead of a typed one)"
)

#: The u2 source-type prefilter reason (F2 repair): the phase's resolved layer route named an
#: explicit type set, and this candidate's ``source_type`` is outside it, so the candidate never
#: entered fusion. Recorded (never silent) because a routed pass that narrows material must be
#: auditable; an unrouted pass (empty type set) is the identity and records nothing. This is the
#: prefilter twin of :data:`UNTYPED_EXCLUDED_REASON`: k4 excludes the untyped from *selection*
#: when typed material exists; u2 excludes the off-route from *fusion* when a route exists. [C]
SOURCE_TYPE_EXCLUDED_REASON = (
    "source_type outside the resolved layer route's type set; excluded before fusion "
    "(u2 source-type prefilter)"
)

#: The F3 repair's named diagnostic: a ``source_type_resolver`` that RAISED is recorded under
#: this ``leg_errors`` key, so a resolver FAILURE (durable-artifact store offline, a bug in the
#: resolver) is distinguishable from an authoritative ``None``/empty return (a clean absence —
#: the record genuinely has no type). Before this repair both collapsed to ``""``: a throwing
#: resolver was swallowed into a clean absence, which is exactly the silent-empty the k4 rule
#: forbids. The candidate still stays untyped and the phase is never failed (the resolver is
#: best-effort), so this key widens ``leg_errors`` from "legs down" to "named causes of a
#: degraded pass" — a failure is recorded, never fabricated, and an honest empty stays silent.
SOURCE_TYPE_RESOLVER_ERROR_KEY = "source_type_resolver"

#: The A9-R2b repair's named diagnostic: a PROJECTED store-metadata ``source_type`` whose JSON
#: type is not a string (dict, nonempty OR empty list, bool, number) is MALFORMED, not a type.
#: Before the repair ``_source_type`` coerced the field with ``str(...)``, which FABRICATED a
#: type string from a truthy non-string (``{"bad": 1}`` → ``"{'bad': 1}"``) and silently
#: collapsed ``[]``/``false`` to clean absence, then handed the collapsed field to the
#: authoritative resolver as if it were legitimately missing. The projected field is storage
#: METADATA (the Chroma/Neo4j property that reaches ``retrieve`` directly), distinct from the
#: durable artifact field that A8-R2b validated. A malformed value is recorded under this key
#: and the candidate is left UNTYPED; the resolver is NOT consulted, so a malformed projection
#: can never become a fabricated type nor be laundered as an authoritative absence. [M]
SOURCE_TYPE_METADATA_ERROR_KEY = "source_type_metadata"

#: The A10-R2 repair's named diagnostic: the dense store's KNOWN incomplete-search signal —
#: a bounded candidate expansion that hit :data:`~agentic_dynamics.knowledge.neo4j_vectors.
#: EXPANSION_CAP` before exhausting the possible scoped corpus — is carried into
#: ``leg_errors`` under this key. Before the repair the dense leg ignored the store's
#: ``search``-side signal entirely, so a capped scan that returned zero scoped hits looked
#: exactly like a genuinely empty scoped corpus: the affected layer recorded a clean
#: ``empty`` instead of a named absence. The reason names the scanned count and the corpus
#: bound, so an auditor can see HOW MUCH of the scoped corpus went unexamined. The per-call
#: ``search_with_stats`` result is preferred; the legacy shared ``last_search_incomplete``
#: attribute is read only as a named fallback for a store without the per-call method, so
#: the pre-refactor production shape is not re-lost. [M]
DENSE_SEARCH_INCOMPLETE_KEY = "dense_search_incomplete"

# ── The embedder leg's named diagnostics (retrieval-serving u4) ──
# The dense leg embeds its QUERY (neo4j_vectors.search_with_stats) and the redundancy-collapse
# leg embeds candidate texts; both can fail on the embedder. The embedder declares a stable
# ``token`` on its typed failures so the seam records NAMED states rather than a collapsed
# traceback. These two literals are the seam's vocabulary; a guard test pins them to the
# embedder's own class attributes, so the words cannot drift apart.
#: A configured-but-unreachable endpoint (refused / timed out / DNS / transport).
EMBEDDER_UNREACHABLE_TOKEN = "embedder-unreachable"
#: An explicitly-selected optional transport whose package is not installed.
EMBEDDER_MODULE_ABSENT_TOKEN = "embedder-module-absent"


def _embedder_failure_token(exc: BaseException) -> str:
    """Return the stable named token for a TYPED embedder failure, else ``""``.

    Duck-types a ``token`` attribute and walks ONE ``__cause__`` level, so a wrapper that
    re-raises a typed embedder failure (e.g. the dense store's construction stand-in) still
    yields the token instead of collapsing the three distinct states — module absent vs
    endpoint unreachable vs clean empty — into one string. A generic failure (a plain
    ``RuntimeError`` from a non-embedder leg) returns ``""`` and keeps its own message: the
    seam never fabricates an embedder token for an unrelated failure.
    """
    for candidate in (exc, getattr(exc, "__cause__", None)):
        token = getattr(candidate, "token", "")
        if isinstance(token, str) and token.startswith("embedder-"):
            return token
    return ""


def _named_leg_error(exc: BaseException) -> str:
    """Format a leg failure, PREFIXING the stable token when the cause is a typed embedder failure.

    The token prefix is what makes ``leg_errors["embedding"]`` (and a dense leg whose query
    embedding failed) machine-distinguishable: ``embedder-unreachable`` (no endpoint),
    ``embedder-module-absent`` (optional transport package missing), and
    ``embedder-response-error`` (bad payload) stay SEPARATE, and a clean empty pass records
    NO ``embedding`` key at all. A non-embedder failure formats exactly as before.
    """
    token = _embedder_failure_token(exc)
    detail = f"{type(exc).__name__}: {exc}"
    return f"{token}: {detail}" if token else detail


class QueryShape(str, Enum):
    """The deterministic query-intent shape that conditions the source-type ordering signal.

    ``FINDINGS`` = a phase-objective/findings-shaped question (what was concluded /
    measured / decided); ``CODE`` = a code-shaped question (identifiers, signatures,
    structure); ``NEUTRAL`` = neither clearly (the pre-existing behaviour — no
    source-type re-rank, only the untyped tie-break). Derived by
    :func:`classify_query_shape` with regexes + vocabulary only — never an LLM.
    """

    FINDINGS = "findings"
    CODE = "code"
    NEUTRAL = "neutral"


class FallbackMode(str, Enum):
    """Named degradation modes — a degraded run must never silently pool with full-RAG."""

    FULL = "full"
    LEXICAL_GRAPH_ONLY = "lexical_graph_only"
    DENSE_LOCAL_EXACT = "dense_local_exact"
    NO_RAG = "no_rag"


# ── The deterministic query planner ─────────────────────────────

_QUOTED_RE = re.compile(r'["\'`]([^"\'`]+)["\'`]')
_FILE_PATH_RE = re.compile(r"(?<![\w])(?:\.{0,2}/)?[\w.-]+(?:/[\w.-]+)+\.\w+")
_STACK_FRAME_RE = re.compile(r'File\s+"([^"]+)",\s*line\s+(\d+)|at\s+([\w./-]+\.\w+):(\d+)')
_TEST_NAME_RE = re.compile(r"\b(?:test[a-zA-Z0-9_]*|[a-zA-Z0-9_]+_test)\b")
_TEST_FILE_RE = re.compile(r"\b(?:test_[a-zA-Z0-9_-]*|[a-zA-Z0-9_-]*_test)\.py\b")
_PYTEST_NODE_RE = re.compile(r"([\w./-]+\.py)::([\w\[\]-]+)")
_CLI_LONG_RE = re.compile(r"(?<![\w-])--[a-zA-Z][a-zA-Z0-9_-]*")
_CLI_SHORT_RE = re.compile(r"(?<![\w-])-[a-zA-Z]\b")
_DOTTED_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b")
# CamelCase with an internal lower→upper transition (excludes sentence-leading
# capitalised words like "Fix"); ALL_CAPS constants; snake_case symbols.
_CAMEL_SYMBOL_RE = re.compile(r"\b[A-Z][a-zA-Z0-9]*[a-z][A-Z][a-zA-Z0-9]*\b")
_CAPS_SYMBOL_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
_SNAKE_SYMBOL_RE = re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b")
_CODE_EXT_RE = re.compile(r"\.(py|ts|js|jsx|tsx|rs|go|java|rb|c|h|cpp|yaml|yml|json|toml|md|txt)$")


@dataclass
class QueryPlan:
    """The deterministic extraction of structured terms from a raw work item.

    Produced by :func:`build_query_plan` with regexes only — never an LLM — so the
    plan is reproducible and auditable.
    """

    raw: str
    quoted_strings: list[str]
    file_paths: list[str]
    stack_frames: list[str]
    test_names: list[str]
    cli_flags: list[str]
    dotted_identifiers: list[str]
    symbols: list[str]
    dense_query: str
    lexical_query: str
    pattern_projection: bool = False
    #: The explicit source-type prefilter the phase's layer route resolved (L1..L3). An
    #: empty tuple is the identity — NO prefilter, the pre-existing retrieval path. A
    #: non-empty tuple restricts fusion to exactly these ``source_type`` values (the
    #: resolved layers' positive material). Absence is not a prohibition: an unrouted phase
    #: keeps every type eligible, while a routed phase is bounded to its layers. [C]
    source_types: tuple[str, ...] = ()

    @property
    def exact_terms(self) -> list[str]:
        """All exact-identifier terms, in deterministic order, for exact-match scoring."""
        return _dedupe_in_order(
            self.quoted_strings
            + self.file_paths
            + self.test_names
            + self.cli_flags
            + self.dotted_identifiers
            + self.symbols
        )


def _dedupe_in_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _estimate_tokens(text: str) -> int:
    """Deterministic token estimate (whitespace tokens). [H]."""
    return max(1, len(text.split()))


def _normalize_source_types(source_types: Any) -> tuple[str, ...]:
    """Normalise an explicit source-type prefilter to a lower-cased, de-duped tuple.

    The input may be any iterable of strings, a bare string (one type), or ``None``. Empty
    entries are dropped and duplicates collapse in first-seen order, so the result is
    deterministic for a given input. An EMPTY result means *no prefilter* — the identity
    shaping of the pre-existing retrieval path — never "match nothing": an absent route is
    not a prohibition (measured-or-absent, [C]).
    """
    if source_types is None:
        return ()
    if isinstance(source_types, str):
        raw: tuple[Any, ...] = (source_types,)
    else:
        try:
            raw = tuple(source_types)
        except TypeError:
            return ()
    normalized = _dedupe_in_order(
        [str(item).strip().lower() for item in raw if str(item or "").strip()]
    )
    return tuple(normalized)


def build_query_plan(
    raw_work_item: str,
    phase_objective: str = "",
    *,
    pattern_projection: bool = False,
    source_types: Any = (),
) -> QueryPlan:
    """Extract a deterministic query plan from a raw work item (no LLM).

    Extracts quoted strings, file paths, stack frames, test names, CLI flags,
    dotted identifiers, and language symbols, then builds the dense and lexical
    queries. The dense query is the raw item plus the phase objective truncated at
    ``DENSE_QUERY_MAX_TOKENS``; the lexical query ORs the exact terms followed by
    the remaining normalized (lower-cased) terms.

    ``source_types`` is the optional phase-shaping prefilter (u2/F2): the resolved context
    layers' source-type set, threaded onto the plan so the retrieval pass fuses only that
    positive material. Its default ``()`` is the identity — the pre-existing retrieval path.
    """
    quoted = _QUOTED_RE.findall(raw_work_item)
    file_paths = _FILE_PATH_RE.findall(raw_work_item)
    test_names = _TEST_NAME_RE.findall(raw_work_item) + _TEST_FILE_RE.findall(raw_work_item)
    test_names += [f"{m[0]}::{m[1]}" for m in _PYTEST_NODE_RE.findall(raw_work_item)]
    cli_flags = _CLI_LONG_RE.findall(raw_work_item) + _CLI_SHORT_RE.findall(raw_work_item)
    dotted = [d for d in _DOTTED_IDENT_RE.findall(raw_work_item) if not _CODE_EXT_RE.search(d)]
    camel = _CAMEL_SYMBOL_RE.findall(raw_work_item)
    caps = _CAPS_SYMBOL_RE.findall(raw_work_item)
    snake = _SNAKE_SYMBOL_RE.findall(raw_work_item)

    # Normalize stack frames into strings; also lift their file paths.
    frames: list[str] = []
    for m in _STACK_FRAME_RE.finditer(raw_work_item):
        if m.group(1):
            frames.append(f'File "{m.group(1)}", line {m.group(2)}')
        else:
            frames.append(f"{m.group(3)}:{m.group(4)}")
    # Remove the file/line of a frame from the bare file-path list to avoid double count.
    bare_file_paths = [p for p in file_paths if not any(p in f for f in frames)]

    # Symbols: camel/caps/snake identifiers that are not already captured as a dotted
    # identifier, test name, or file path (a dotted identifier's trailing symbol is
    # already carried by the dotted term).
    symbols = _dedupe_in_order(camel + caps + snake)
    captured = set(dotted) | set(test_names) | set(bare_file_paths)
    symbols = [s for s in symbols if s not in captured and not any(s in d for d in dotted)]

    quoted = _dedupe_in_order(quoted)
    bare_file_paths = _dedupe_in_order(bare_file_paths)
    frames = _dedupe_in_order(frames)
    test_names = _dedupe_in_order(test_names)
    cli_flags = _dedupe_in_order(cli_flags)
    dotted = _dedupe_in_order(dotted)
    symbols = _dedupe_in_order(symbols)

    # Dense query: raw item + objective, truncated at the recorded token limit.
    dense_query = f"{raw_work_item}\n{phase_objective}".strip()
    dense_query = " ".join(dense_query.split()[:DENSE_QUERY_MAX_TOKENS])

    # Lexical query: exact terms first (OR semantics upstream), then normalized tail.
    exact_terms = quoted + bare_file_paths + test_names + cli_flags + dotted + symbols
    exact_set = {t.lower() for t in exact_terms}
    normalized = [
        w
        for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", raw_work_item.lower())
        if w not in exact_set
    ]
    lexical_query = " ".join(_dedupe_in_order(exact_terms + normalized))

    return QueryPlan(
        raw=raw_work_item,
        quoted_strings=quoted,
        file_paths=bare_file_paths,
        stack_frames=frames,
        test_names=test_names,
        cli_flags=cli_flags,
        dotted_identifiers=dotted,
        symbols=symbols,
        dense_query=dense_query,
        lexical_query=lexical_query,
        pattern_projection=pattern_projection,
        source_types=_normalize_source_types(source_types),
    )


# ── Query-shape classification + source-type ordering (k3) ──────
#
# The discriminator for the retrieval-ordering signal is deliberately small and
# deterministic: a vocabulary + structured-term heuristic over the query plan
# (``QueryShape``) plus the candidate's own ``source_type`` + ``evidence_class``
# (``source_ordering_bucket``). It is never a global code-suppression — every type stays
# retrievable, and a NEUTRAL query (or a caller that does not classify) keeps the exact
# pre-existing fusion behaviour.

#: Findings/phase-objective markers ([H]): words that ask what a phase/wave concluded,
#: measured, or decided — matched as whole lower-cased tokens against the raw work item
#: plus the phase objective.
_FINDINGS_MARKERS = frozenset(
    {
        "what",
        "was",
        "were",
        "did",
        "does",
        "how",
        "why",
        "whether",
        "conclusion",
        "conclusions",
        "conclude",
        "concluded",
        "verdict",
        "verdicts",
        "finding",
        "findings",
        "evidence",
        "determine",
        "determined",
        "determining",
        "outcome",
        "outcomes",
        "result",
        "results",
        "distilled",
        "summary",
        "resolved",
        "resolution",
        "measured",
        "inferred",
    }
)

#: Code-structure markers ([H]): the handful of natural-language words that signal a
#: code-shaped question. Structured plan terms (file paths, stack frames, test names,
#: CLI flags, dotted identifiers, identifier symbols) are the stronger code signals and
#: are counted separately in :func:`_query_shape_scores`.
_CODE_MARKERS = frozenset(
    {
        "function",
        "functions",
        "class",
        "classes",
        "method",
        "methods",
        "signature",
        "signatures",
        "returns",
        "parameter",
        "parameters",
        "argument",
        "arguments",
        "implement",
        "implementation",
        "refactor",
        "def",
        "identifier",
        "identifiers",
        "variable",
        "struct",
        "symbol",
        "symbols",
        "calls",
        "call",
        "invoke",
        "invoked",
    }
)


def _query_shape_scores(plan: QueryPlan, phase_objective: str) -> tuple[int, int]:
    """Return ``(findings_signals, code_signals)`` for a query plan + objective."""
    tokens = re.findall(r"[a-z][a-z0-9_]*", f"{plan.raw}\n{phase_objective}".lower())
    token_set = set(tokens)
    findings = sum(1 for marker in _FINDINGS_MARKERS if marker in token_set)
    code = 0
    if plan.file_paths or plan.stack_frames:
        code += 2
    if plan.test_names or plan.cli_flags or plan.dotted_identifiers:
        code += 1
    code += sum(1 for s in plan.symbols if "_" in s)  # snake_case identifiers read code-shaped
    code += sum(1 for marker in _CODE_MARKERS if marker in token_set)
    return findings, code


def classify_query_shape(plan: QueryPlan, *, phase_objective: str = "") -> QueryShape:
    """Classify the deterministic query intent: FINDINGS / CODE / NEUTRAL.

    A findings-shaped question is one dominated by conclusion/verdict/evidence
    vocabulary (``what did the wave conclude``); a code-shaped question is one
    dominated by structured code terms (paths, frames, test names, identifier
    symbols, structure words). A tie between the two, or a query with neither,
    is NEUTRAL — the shape that preserves the pre-existing fusion behaviour.
    """
    findings, code = _query_shape_scores(plan, phase_objective)
    if findings and findings >= code:
        return QueryShape.FINDINGS
    if code and code > findings:
        return QueryShape.CODE
    return QueryShape.NEUTRAL


def source_ordering_bucket(*, source_type: str, evidence_class: str = "") -> str:
    """Map a candidate's ``source_type`` + ``evidence_class`` to its ordering bucket.

    ``untyped`` means an EMPTY ``source_type`` only — a typed record of an unknown type
    stays typed and is never demoted into the untyped bucket. ``code`` is the bare
    code-signature surface. Every other typed record is distilled content, split into
    ``evidence`` (measured/derived/computed evidence class, ``[M]``/``[C]``/``[P]``)
    vs ``advisory`` (heuristic ``[H]`` or unmarked) by its evidence class.
    """
    st = (source_type or "").strip().lower()
    if not st:
        return "untyped"
    if st == "code":
        return "code"
    ec = (evidence_class or "").strip().upper()
    if ec.startswith("[M]") or ec.startswith("[C]") or ec.startswith("[P]"):
        return "evidence"
    return "advisory"


def source_type_prior(bucket: str, query_shape: QueryShape | None) -> float:
    """The intent-conditional source-type prior for a candidate's ordering bucket.

    ``None`` and NEUTRAL both resolve to the identity (1.0) — an unclassified or
    neutral query applies no source-type re-rank, preserving the pre-existing scores.
    """
    if query_shape is QueryShape.FINDINGS:
        return FINDINGS_QUERY_TYPE_PRIORS.get(bucket, 1.0)
    if query_shape is QueryShape.CODE:
        return CODE_QUERY_TYPE_PRIORS.get(bucket, 1.0)
    return 1.0


def ordering_tiebreak_tier(bucket: str, query_shape: QueryShape | None) -> int:
    """The equal-score tie-break tier for a bucket under a query shape.

    Lower ranks first. Hard rule 4 lives here: under every shape (including NEUTRAL)
    the ``untyped`` bucket ties after every typed bucket, so an untyped record never
    outranks a typed one at an equal fused score.
    """
    if query_shape is QueryShape.FINDINGS:
        return _FINDINGS_QUERY_TIERS.get(bucket, 2)
    if query_shape is QueryShape.CODE:
        return _CODE_QUERY_TIERS.get(bucket, 1)
    return _NEUTRAL_QUERY_TIERS.get(bucket, 1)


# ── Candidate + fusion ──────────────────────────────────────────


@dataclass
class Candidate:
    """One fused retrieval candidate, carrying the raw leg signals and provenance."""

    id: str  # canonical knowledge_id (or step_doc_id) — the cross-store key.
    text: str
    content_hash: str
    authority: Authority
    locator: str  # durable source locator (for the citation).
    commit_sha: str = ""
    repository_id: str = ""  # the cell scope a candidate belongs to ("" = unscoped/legacy).
    observed_at: str | None = None
    lexical_rank: int | None = None  # None = absent from the lexical leg.
    dense_rank: int | None = None  # None = absent from the dense leg.
    lexical_score: float | None = None
    dense_score: float | None = None
    exact_identifier_match: bool = False
    conflict: bool = False
    graph_depth: int = 0
    graph_path: list[str] = field(default_factory=list)
    relationship_weight: float = 1.0
    token_count: int = 0
    provenance: list[str] = field(default_factory=list)  # merged provenance on dedupe.
    fused_score: float = 0.0
    source_type: str = ""  # knowledge surface; "pattern" is the opt-in I9 projection.
    pattern_payload: dict[str, Any] | None = None
    evidence_class: str = ""
    # The join-consistent content identity: sha256 of the candidate's stored TEXT
    # (``knowledge.compute_content_hash``), derived identically on BOTH legs. This is
    # the per-candidate content key for the cross-leg overlap join (the fusion-quality
    # census) — deliberately NOT the persisted ``content_hash`` (which is
    # ``sha256(record_to_artifact)`` and is not persisted on the Neo4j leg). It never
    # feeds ``deduplicate``/``collapse_redundant``/fusion, so the fusion-off path is
    # byte-identical (no-regression rule).
    join_content_hash: str = ""

    @property
    def is_pattern(self) -> bool:
        """Whether this candidate is the reducer-minted pattern projection surface."""
        return self.source_type == "pattern" or self.pattern_payload is not None

    @property
    def legs(self) -> str:
        """The leg(s) that surfaced this candidate: ``dense`` / ``lexical`` / ``both``.

        A graph-expanded candidate (``graph_depth > 0``) that reached the list through
        expansion rather than a direct leg hit reports ``"expansion"`` — it is a
        structural neighbor, never a third ranked peer, so it must not count toward
        the dense/lexical/both attribution.
        """
        has_dense = self.dense_rank is not None
        has_lexical = self.lexical_rank is not None
        if has_dense and has_lexical:
            return "both"
        if has_dense:
            return "dense"
        if has_lexical:
            return "lexical"
        return "expansion"

    def citation(self) -> str:
        """Render the audit citation ``[K:<id>@<commit>:<locator>]``."""
        return f"[K:{self.id}@{self.commit_sha}:{self.locator}]"


def rrf_base(lexical_rank: int | None, dense_rank: int | None) -> float:
    """Reciprocal-rank-fusion base; a missing leg contributes zero."""
    score = 0.0
    if lexical_rank is not None:
        score += LEXICAL_LEG_WEIGHT / (RRF_K + lexical_rank)
    if dense_rank is not None:
        score += DENSE_LEG_WEIGHT / (RRF_K + dense_rank)
    return score


def freshness_multiplier(
    *,
    authority: Authority,
    commit_sha: str,
    observed_at: str | None,
    current_commit: str,
    now: datetime | None = None,
) -> float | None:
    """Return the freshness multiplier, or ``None`` to *exclude* the candidate.

    POLICY is never retrieved (returns None). The commit gate exists to keep another
    branch's **code** from surfacing: only ``SOURCE`` is hard-excluded when
    ``current_commit`` is known and the candidate carries a *different, non-empty*
    ``commit_sha``. Knowledge authorities are NOT commit-gated — ``MEASURED`` and
    ``DERIVED`` fall through to neutral (1.00) regardless of commit, because a
    measured finding or a minted pattern holds across revisions; ``ADVISORY`` keeps
    its time-based 30/90-day windows. A candidate with an *empty* ``commit_sha`` is
    treated as current/unknown and stays eligible. The exact-commit boost
    (``EXACT_COMMIT_MULTIPLIER``) is preserved.
    """
    if authority is Authority.POLICY:
        return None
    # Hard commit pre-filter (the safety rationale). ONLY SOURCE code is gated — another
    # branch's code can be semantically similar and operationally wrong. Knowledge
    # (MEASURED/DERIVED) is revision-independent and stays reachable across commits;
    # ADVISORY is time-bucketed below. Only enforced when the current commit is known AND
    # the candidate names a *different*, non-empty commit; an empty commit_sha is
    # unknown/current and therefore eligible.
    if (
        current_commit
        and authority is Authority.SOURCE
        and commit_sha
        and commit_sha != current_commit
    ):
        return None
    # Exact-commit match remains a soft boost (eligible, scored above current).
    if current_commit and commit_sha and commit_sha == current_commit:
        return EXACT_COMMIT_MULTIPLIER
    # Current/unknown source/measured/derived evidence is neutral (1.00).
    if authority in (Authority.SOURCE, Authority.MEASURED, Authority.DERIVED):
        return 1.00
    if authority is Authority.ADVISORY:
        if observed_at is None:
            return ADVISORY_FRESH_90D
        observed = _parse_timestamp(observed_at)
        if observed is None:
            return ADVISORY_FRESH_90D
        # ISO strings without an offset parse NAIVE while the reference clock is aware —
        # subtracting them raised TypeError on the first live dense probe (2026-09-10).
        # Treat a naive timestamp as UTC; normalize the injected reference clock the same way.
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        reference = now or datetime.now(timezone.utc)
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=timezone.utc)
        age_days = (reference - observed).days
        if age_days <= 30:
            return ADVISORY_FRESH_30D
        if age_days <= 90:
            return ADVISORY_FRESH_90D
        return None  # stale advisory — excluded from online retrieval
    return 1.00


def _parse_timestamp(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp, tolerating a trailing 'Z'."""
    if not value:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def compute_fused_score(
    *,
    lexical_rank: int | None,
    dense_rank: int | None,
    authority: Authority,
    freshness: float,
    exact_identifier_match: bool,
    conflict: bool,
    pattern_uncertainty: float | None = None,
) -> float:
    """Fuse ranks and multiply by the trust factors.

    ``score = base * authority * freshness * exact_identifier * conflict`` where the
    base is the RRF of the two legs. ``authority``/``freshness``/``exact``/``conflict``
    are already the numeric multipliers (computed by the callers).
    """
    base = rrf_base(lexical_rank, dense_rank)
    multiplier = AUTHORITY_MULTIPLIER.get(authority, 1.00)
    multiplier *= freshness
    if exact_identifier_match:
        multiplier *= EXACT_IDENTIFIER_MULTIPLIER
    if conflict:
        multiplier *= CONFLICT_MULTIPLIER
    # ``uncertainty`` is a measured interval width in [0, 1]. A low-uncertainty pattern
    # therefore receives more of the same RRF/authority/freshness score at equal relevance;
    # an absent interval remains neutral because it means "not estimable", not "certain".
    multiplier *= pattern_uncertainty_multiplier(pattern_uncertainty)
    return base * multiplier


def pattern_uncertainty_multiplier(uncertainty: Any) -> float:
    """Convert a measured interval width into a pattern-only ranking multiplier.

    ``None`` is neutral because an unestimable interval is unknown, not evidence of certainty.
    Values are clamped defensively to the reducer's proportion domain so malformed index metadata
    cannot produce a score inversion or a negative rank.
    """
    if uncertainty is None:
        return 1.0
    try:
        value = float(uncertainty)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(value):
        return 1.0
    return max(0.0, 1.0 - min(1.0, max(0.0, value)))


def exact_identifier_hit(candidate: Candidate, exact_terms: list[str]) -> bool:
    """True when a quoted path/symbol/error/test name matches the candidate exactly.

    Compares lower-cased exact terms against the candidate's locator, id, and text
    (substring for paths/symbols, so ``graph.py`` matches ``src/instrument/graph.py``).
    """
    lowered_text = candidate.text.lower()
    lowered_locator = candidate.locator.lower()
    lowered_id = candidate.id.lower()
    for term in exact_terms:
        t = term.lower()
        if not t:
            continue
        if t in (lowered_locator, lowered_id, lowered_text):
            return True
        # allow exact path/symbol containment (never a bare word substring)
        if ("/" in t or "." in t or "_" in t) and (t in lowered_locator or t in lowered_text):
            return True
    return False


def _normalize_shared_repository_ids(shared_repository_ids: Any) -> tuple[str, ...]:
    """Normalise explicit shared repository ids; default empty, never global.

    Accepts a bare string (one id) or any iterable. Entries are stripped, empty entries
    dropped, duplicates collapsed first-seen, and the explicit global wildcards ``*`` /
    ``global`` / ``all`` REFUSED — a cell can never widen its scope to the whole KB by
    accident ([P], mirroring ``context_layers.shared_history_scopes``). An empty result
    means "the cell's own scope only", never "every scope". [C]
    """
    if shared_repository_ids is None:
        return ()
    if isinstance(shared_repository_ids, str):
        raw: tuple[Any, ...] = (shared_repository_ids,)
    else:
        try:
            raw = tuple(shared_repository_ids)
        except TypeError:
            return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        scope = str(item or "").strip()
        if not scope or scope.lower() in {"*", "global", "all"} or scope in seen:
            continue
        seen.add(scope)
        out.append(scope)
    return tuple(out)


def _repository_scope_union(requested_scope: Any, shared_repository_ids: Any) -> list[str]:
    """The dense where-expression's repository set: requested ∪ explicit shared ids.

    Ordered, de-duplicated, empties dropped; ``requested_scope`` first so a single-scope
    pass keeps its historical equality clause. Shared ids are normalised by
    :func:`_normalize_shared_repository_ids`, so global wildcards cannot enter the union.
    This helper is the ONE definition of the repository union — the dense where-expression
    and the local hard pre-filter both read from it, so they cannot disagree. [C]
    """
    union: list[str] = []
    requested = str(requested_scope or "").strip()
    if requested:
        union.append(requested)
    for scope in _normalize_shared_repository_ids(shared_repository_ids):
        if scope not in union:
            union.append(scope)
    return union


def _acl_scope_union(requested_acl: Any, shared_acl_scopes: Any) -> list[str]:
    """The allowed ACL set: requested ACL ∪ AUTHORIZED shared ACL scopes.

    The cell convention sets ``repository_id == acl_scope`` (see ``workflow_runner``'s
    ``ChangeInput`` and ``_resolve_rag_params``), so an EXPLICITLY shared repository scope
    authorizes that scope's OWN ACL namespace. Without this arm the normal runner config —
    which defaults ``acl_scope`` to the private cell scope — would combine the repository
    union with an *equality* to that one ACL and therefore hide precisely the shared records
    the union exposes (the F2/R3 gap). This delegates to the ONE scope-union definition, so
    the repository clause and the authorized-ACL clause can never disagree, and the shared
    ids are already normalised (``*`` / ``global`` / ``all`` refused — never a wildcard). [C]
    """
    return _repository_scope_union(requested_acl, shared_acl_scopes)


def _source_type_allowed(source_type: str, allowed: tuple[str, ...]) -> bool:
    """Return True when a candidate's ``source_type`` passes the resolved-layer prefilter.

    An empty ``allowed`` is the identity — every type (including an untyped record) is
    eligible, preserving the pre-existing retrieval path. A non-empty ``allowed`` is a HARD
    prefilter: only the resolved layers' positive material enters fusion. An untyped record
    (empty ``source_type``) is NOT a member, so a routed phase never fuses material it
    cannot attribute to a layer. [C]
    """
    if not allowed:
        return True
    return str(source_type or "").strip().lower() in allowed


def scope_excluded(
    candidate_repository_id: str,
    requested_scope: str,
    *,
    shared_repository_ids: Any = (),
) -> bool:
    """Return True when a candidate is hard-excluded by the requested repository scope.

    Mirrors the commit pre-filter: the requested scope is the cell's ``repository_id``. A
    candidate carrying a *different, non-empty* scope is excluded — another cell's knowledge
    must never surface, even when its text is near-identical. An *empty* candidate scope is
    treated as unknown/legacy and stays eligible (back-compatible): it is unscoped data, not
    "global".

    ``shared_repository_ids`` is the EXPLICIT shared-scope union arm (the F2 repair): a
    candidate in the requested scope OR any explicitly shared scope stays eligible, so a
    phase that declared shared history can retrieve it. A foreign private scope (non-empty,
    neither requested nor shared) is still excluded — the union never widens to "all". The
    filter is disabled only when the requested scope is empty AND no shared scope is named.
    """
    candidate = str(candidate_repository_id or "").strip()
    requested = str(requested_scope or "").strip()
    shared = set(_normalize_shared_repository_ids(shared_repository_ids))
    if not requested and not shared:
        return False
    if not candidate:
        return False
    if requested and candidate == requested:
        return False
    return candidate not in shared


def acl_excluded(
    candidate_acl: str,
    requested_acl: str,
    *,
    shared_acl_scopes: Any = (),
) -> bool:
    """Return True when a candidate is hard-excluded by the requested ACL scope.

    The lexical leg's mirror of :func:`scope_excluded`: a candidate carrying a different,
    non-empty ``acl_scope`` never surfaces; an empty candidate scope is unknown/legacy and
    stays eligible; an empty requested scope disables the filter. Closes the pre-existing
    direct-lexical ACL leak (review-5 F3).

    ``shared_acl_scopes`` is the EXPLICIT authorized-shared arm (the F2/R3 repair): an
    explicitly shared repository scope authorizes that scope's own ACL namespace, so a
    candidate whose ACL is the requested ACL OR any authorized shared ACL stays eligible while
    a FOREIGN private ACL is still excluded. Shared scopes are normalised by
    :func:`_normalize_shared_repository_ids` (wildcards refused), so the ACL contract can never
    widen to the whole KB. The arm is inert unless a requested ACL is present — an unrouted,
    ACL-free pass keeps its historical behavior exactly.
    """
    requested = str(requested_acl or "").strip()
    if not requested:
        return False
    candidate = str(candidate_acl or "").strip()
    if not candidate:
        return False
    # The requested ACL is authorized too, so the union is the full allowed set. A candidate
    # in neither the requested ACL nor an authorized shared ACL is foreign and is excluded.
    return candidate not in set(_acl_scope_union(requested, shared_acl_scopes))


def graph_boost(seed_score: float, depth: int, relationship: str) -> float:
    """Decayed boost for a graph-expanded node: ``seed_score * weight * 0.7**depth``."""
    weight = RELATIONSHIP_WEIGHTS.get(relationship, 0.0)
    return seed_score * weight * (GRAPH_DECAY**depth)


def is_conflict_relationship(relationship: str) -> bool:
    return relationship in CONFLICT_RELATIONSHIPS


# ── Fusion + dedupe + selection (pure, testable) ────────────────


def fuse_candidates(
    candidates: list[Candidate],
    *,
    exact_terms: list[str],
    current_commit: str = "",
    now: datetime | None = None,
    query_shape: QueryShape | None = None,
) -> list[Candidate]:
    """Score every candidate and drop excluded (stale/policy) ones.

    Sets ``fused_score`` and ``exact_identifier_match``; returns only candidates
    with a valid freshness multiplier, in descending score order.

    ``query_shape`` carries the k3 intent-conditional source-type ordering signal: the
    candidate's ``fused_score`` is multiplied by its bucket's prior under the shape
    (findings-shaped queries promote distilled content above bare code; code-shaped
    queries keep code first), and equal scores are tie-broken by the shape's bucket
    tiers so an untyped record never outranks a typed one. ``None`` (or a NEUTRAL
    shape) applies the identity prior — the pre-existing fusion scores are unchanged.
    """
    scored: list[Candidate] = []
    for c in candidates:
        freshness = freshness_multiplier(
            authority=c.authority,
            commit_sha=c.commit_sha,
            observed_at=c.observed_at,
            current_commit=current_commit,
            now=now,
        )
        if freshness is None:
            continue
        exact = exact_identifier_hit(c, exact_terms)
        bucket = source_ordering_bucket(source_type=c.source_type, evidence_class=c.evidence_class)
        prior = source_type_prior(bucket, query_shape)
        score = compute_fused_score(
            lexical_rank=c.lexical_rank,
            dense_rank=c.dense_rank,
            authority=c.authority,
            freshness=freshness,
            exact_identifier_match=exact,
            conflict=c.conflict,
            pattern_uncertainty=(
                c.pattern_payload.get("uncertainty")
                if c.is_pattern and c.pattern_payload is not None
                else None
            ),
        )
        scored.append(replace(c, fused_score=score * prior, exact_identifier_match=exact))
    scored.sort(
        key=lambda c: (
            -c.fused_score,
            ordering_tiebreak_tier(
                source_ordering_bucket(source_type=c.source_type, evidence_class=c.evidence_class),
                query_shape,
            ),
        )
    )
    return scored


def deduplicate(candidates: list[Candidate]) -> list[Candidate]:
    """Collapse exact content-hash duplicates, keeping the best and merging provenance.

    Two candidates with the same ``content_hash`` (identical bytes) are the same
    knowledge; the higher-authority one wins (tie-broken by freshness), and the
    dropped candidate's locators are merged into the survivor's provenance.
    """
    groups: dict[str, list[Candidate]] = {}
    order: list[str] = []
    for c in candidates:
        key = c.content_hash or c.id
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(c)

    out: list[Candidate] = []
    for key in order:
        group = groups[key]
        if len(group) == 1:
            out.append(group[0])
            continue
        survivor = max(group, key=lambda c: (c.authority, c.observed_at or ""))
        merged_provenance = _dedupe_in_order(
            [p for c in group for p in ([c.locator] if c.locator else []) + c.provenance]
        )
        out.append(replace(survivor, provenance=merged_provenance))
    return out


def collapse_redundant(
    candidates: list[Candidate],
    similarities: dict[tuple[str, str], float],
    *,
    threshold: float = REDUNDANCY_THRESHOLD,
) -> list[Candidate]:
    """Collapse near-duplicates (cosine > threshold), but retain both sides of a conflict.

    ``similarities`` maps ``(id_a, id_b)`` to a cosine similarity in [0, 1]. A pair
    above ``threshold`` collapses to the higher-authority/fresher one — *unless*
    either side is ``conflict=True``, because deleting the lower-ranked side of a
    genuine contradiction would hide uncertainty from the executor.
    """
    dropped: set[str] = set()
    for i, a in enumerate(candidates):
        if a.id in dropped:
            continue
        for j in range(i + 1, len(candidates)):
            b = candidates[j]
            if b.id in dropped:
                continue
            sim = similarities.get((a.id, b.id), similarities.get((b.id, a.id), 0.0))
            if sim > threshold:
                if a.conflict or b.conflict:
                    continue  # keep both sides of a contradiction
                if (a.authority, a.observed_at or "") >= (b.authority, b.observed_at or ""):
                    dropped.add(b.id)
                else:
                    dropped.add(a.id)
    return [c for c in candidates if c.id not in dropped]


def _pairwise_similarities(
    candidates: list[Candidate],
    embedder: Any = None,
    *,
    timeout_s: float | None = None,
) -> tuple[dict[tuple[str, str], float], str, str]:
    """Compute pairwise cosine similarities among candidates (or degrade to a no-op).

    Returns ``(similarities, path, error)``. ``similarities`` maps ``(id_a, id_b)`` to a
    similarity in ``[0, 1]`` (``1.0`` = identical) computed as ``1 - cosine_distance``
    over the embedder's vectors. When no embedder is supplied, fewer than two candidates
    survive, or embedding fails/times out, returns ``({}, "none", <cause or "">)`` so
    :func:`collapse_redundant` degrades to a no-op AND the caller can record why.
    ``path`` is ``"embedding"`` or ``"none"`` (which dedupe leg actually ran).

    Bounded like every other leg (review finding P2): ONE daemon worker under the
    per-dependency embedding capacity — never a fresh executor whose non-daemon threads
    outlive a timeout or block process shutdown. The embed calls are transport-bounded at
    the ollama client; the deadline here is the outer guarantee.
    """
    if len(candidates) < 2 or embedder is None:
        return {}, "none", ""
    if timeout_s is not None and timeout_s <= 0:
        return (
            {},
            "none",
            (f"retrieval budget exhausted before the embedding leg ({timeout_s:g}s left)"),
        )
    embedded = candidates[:COLLAPSE_EMBED_CAP]
    budget_label = timeout_s if timeout_s is not None else DEFAULT_RETRIEVAL_BUDGET_S

    def _embed_all() -> list[Any]:
        return [embedder.embed(c.text) for c in embedded]

    deadline = time.monotonic() + budget_label
    handle, refusal = _launch_leg("embedding", _embed_all)
    if handle is None:
        return {}, "none", refusal
    ok, error = _await_leg(handle, deadline)
    if not ok:
        if handle["done"].is_set():
            return {}, "none", f"embedding leg failed: {error}"
        return {}, "none", f"embedding leg exceeded its {budget_label:g}s deadline"
    embeddings: list[Any] = list(handle["value"] or [])
    try:
        sims: dict[tuple[str, str], float] = {}
        for i in range(len(embedded)):
            for j in range(i + 1, len(embedded)):
                dist = embedder.cosine_distance(embeddings[i], embeddings[j])
                sims[(embedded[i].id, embedded[j].id)] = 1.0 - dist
        return sims, "embedding", ""
    except Exception as exc:
        # Embedding infra unavailable (Ollama down, embedder module absent, etc.) — the
        # collapse must degrade to a no-op, never crash the phase; the cause is returned
        # for the caller to record (a failure state must never be readable as success).
        # A TYPED embedder failure is returned with its stable token so the named state
        # survives (embedder-unreachable vs embedder-module-absent vs a clean empty).
        return {}, "none", _named_leg_error(exc)


def compute_token_budget(
    *,
    executor_context_tokens: int = 200_000,
    remaining_input_tokens: int = 200_000,
    rag_token_limit: int = DEFAULT_RAG_TOKEN_LIMIT,
) -> int:
    """Evidence budget = min(rag limit, 8000 default, 20% executor context, remaining input)."""
    return max(
        0,
        min(
            rag_token_limit,
            int(executor_context_tokens * DEFAULT_EXECUTOR_RAG_RATIO),
            remaining_input_tokens,
        ),
    )


def select_evidence(
    candidates: list[Candidate],
    *,
    token_budget: int,
    max_chunks_per_source: int | None = None,
) -> list[Candidate]:
    """Greedily select whole chunks under a token budget; never split a chunk.

    Candidates are already score-ordered; a chunk that does not fit is skipped, not
    truncated (splitting a symbol or dropping a citation would make the evidence
    unauditable). ``max_chunks_per_source`` bounds how many chunks one source may
    contribute, enforcing source diversity.
    """
    selected: list[Candidate] = []
    remaining = token_budget
    source_counts: dict[str, int] = {}
    for c in candidates:
        if c.token_count <= 0 or c.token_count > remaining:
            continue
        source = c.locator or c.id
        if (
            max_chunks_per_source is not None
            and source_counts.get(source, 0) >= max_chunks_per_source
        ):
            continue
        selected.append(c)
        remaining -= c.token_count
        source_counts[source] = source_counts.get(source, 0) + 1
    return selected


def resolve_fallback_mode(*, dense_ok: bool, lexical_ok: bool, graph_ok: bool) -> FallbackMode:
    """Map surviving leg sets to a named degradation mode (monotonic).

    Degradation is monotonic: full → lexical+graph → dense-only → no-RAG. A run
    that degrades is *named*, never silently pooled with full-RAG.
    """
    if dense_ok and lexical_ok and graph_ok:
        return FallbackMode.FULL
    if lexical_ok and graph_ok:
        return FallbackMode.LEXICAL_GRAPH_ONLY
    if dense_ok:
        return FallbackMode.DENSE_LOCAL_EXACT
    return FallbackMode.NO_RAG


# ── RetrievalAttempt (recorded before any LLM call) ─────────────


@dataclass
class RetrievalAttempt:
    """The full, auditable record of one retrieval pass — persisted before any LLM call."""

    query: str
    query_plan: QueryPlan
    filters: dict[str, Any]
    candidates: list[Candidate]
    ranks: dict[str, dict[str, int | None]]
    raw_scores: dict[str, dict[str, float | None]]
    graph_paths: dict[str, list[str]]
    selected_evidence: list[Candidate]
    token_count: int
    latency_ms: float
    cache_status: str
    fallback_mode: str
    dedup_path: str = ""  # "embedding" | "none" — which redundancy-collapse leg ran
    #: Named causes for legs that failed, exceeded the declared retrieval budget, or could not
    #: be typed ({"dense"|"lexical"|"embedding"|"expansion": reason}, plus
    #: :data:`SOURCE_TYPE_RESOLVER_ERROR_KEY` when the source-type resolver raised). Empty when
    #: every attempted leg returned; a degraded pass is never silent.
    leg_errors: dict[str, str] = field(default_factory=dict)
    # k4 no-silent-empties: candidates excluded from the top-K because their source_type was
    # empty after both the store metadata and the resolver were consulted, while a typed
    # candidate existed. Each entry is {"id", "reason"} — the exclusion is recorded, never
    # silent (hard rule 4). Empty when nothing was excluded (all-typed or all-untyped pool).
    untyped_excluded: list[dict[str, Any]] = field(default_factory=list)
    # u2 source-type prefilter: candidates dropped BEFORE fusion because their source_type
    # was outside the resolved layer route's type set, when a route shaped the pass. Each
    # entry is {"id", "source_type", "reason"} — the narrowing is recorded, never silent.
    # Empty when no prefilter ran (an unrouted pass is the identity).
    source_type_excluded: list[dict[str, Any]] = field(default_factory=list)
    weights_version: str = WEIGHTS_VERSION
    timestamp: str = ""

    def leg_overlap(self) -> dict[str, Any]:
        """The per-attempt join answer: id-level fusion vs cross-leg content overlap.

        Computed over ``self.candidates`` — the fused/deduped/collapsed set the census
        counts leg attribution from, so the content join is on the same list the
        ``fused`` count measures. Returns:

          - ``dense_only`` / ``lexical_only`` / ``fused`` — the id-level leg
            attribution (``fused`` = one candidate surfaced by BOTH legs under the
            same id, i.e. the RRF actually arbitrated).
          - ``content_pairs`` — the number of ``(dense_candidate, lexical_candidate)``
            pairs whose ``join_content_hash`` matches: same stored text under any ids.
            This is the cross-leg content join the fusion-quality census answers.
          - ``distinct_content_hashes`` — how many distinct shared texts those pairs
            represent (``content_pairs`` over-counts when one side is duplicated).
          - ``dense_with_content_hash`` / ``lexical_with_content_hash`` — how many
            candidates per leg carry a *persisted* artifact ``content_hash`` (the
            hash-gap hypothesis split; a zero lexical count = the gap is real).
          - ``sample_pairs`` — up to 3 example ``(dense_id, lexical_id)`` pairs
            sharing a text hash, for auditability.
        """
        dense = [c for c in self.candidates if c.dense_rank is not None]
        lexical = [c for c in self.candidates if c.lexical_rank is not None]
        dense_only = len([c for c in dense if c.lexical_rank is None])
        lexical_only = len([c for c in lexical if c.dense_rank is None])
        fused = len([c for c in self.candidates if c.legs == "both"])

        dense_by_hash: dict[str, list[Candidate]] = {}
        for c in dense:
            if c.join_content_hash:
                dense_by_hash.setdefault(c.join_content_hash, []).append(c)
        pairs: list[tuple[str, str]] = []
        paired_hashes: set[str] = set()
        for lc in lexical:
            for dc in dense_by_hash.get(lc.join_content_hash, []):
                if dc.id == lc.id:
                    continue  # same-id both-leg candidate — the id fusion already counted it
                pairs.append((dc.id, lc.id))
                paired_hashes.add(lc.join_content_hash)
        sample_pairs = pairs[:3]
        return {
            "dense_only": dense_only,
            "lexical_only": lexical_only,
            "fused": fused,
            "content_pairs": len(pairs),
            "distinct_content_hashes": len(paired_hashes),
            "dense_with_content_hash": len([c for c in dense if c.content_hash]),
            "lexical_with_content_hash": len([c for c in lexical if c.content_hash]),
            "sample_pairs": sample_pairs,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "filters": self.filters,
            "ranks": self.ranks,
            "raw_scores": self.raw_scores,
            "graph_paths": self.graph_paths,
            "candidate_legs": {
                c.id: {
                    "legs": c.legs,
                    "content_hash": c.content_hash,
                    "join_content_hash": c.join_content_hash,
                }
                for c in self.candidates
            },
            "leg_overlap": self.leg_overlap(),
            "selected_evidence": [
                {
                    "id": c.id,
                    "citation": c.citation(),
                    "authority": c.authority.name,
                    "score": c.fused_score,
                    "token_count": c.token_count,
                    "conflict": c.conflict,
                    "graph_path": c.graph_path,
                    **({"source_type": c.source_type} if c.source_type else {}),
                    **(
                        {"pattern_payload": c.pattern_payload}
                        if c.pattern_payload is not None
                        else {}
                    ),
                }
                for c in self.selected_evidence
            ],
            "token_count": self.token_count,
            "latency_ms": self.latency_ms,
            "cache_status": self.cache_status,
            "dedup_path": self.dedup_path,
            "leg_errors": self.leg_errors,
            "fallback_mode": self.fallback_mode,
            "untyped_excluded": self.untyped_excluded,
            "source_type_excluded": self.source_type_excluded,
            "weights_version": self.weights_version,
            "timestamp": self.timestamp,
        }


# ── Evidence cards (DeepSeek's unit — derived offline) ──────────


@dataclass
class EvidenceCard:
    """A derived one-line finding, precomputed offline — never synthesized at query time.

    The measured vector is (correctness, cost, flail); the three ledger signals
    (``confidence`` [H], ``test_executed_success`` [M], ``perturbation_strength`` [M])
    are ``None`` when unmeasured, so a card can distinguish "measured" from "absent"
    without ever fabricating a number.
    """

    run_id: str
    model: str
    operator: str
    perturbation_class: str
    strategy: str
    correctness: float
    cost: float
    flail: float
    confidence: float | None = None  # [H] execution-confidence; None = unmeasured
    test_executed_success: bool | None = None  # [M] independent suite; False = unverified
    perturbation_strength: float | None = None  # [M] strength axis (0.0 = baseline)
    text: str = ""  # the rendered one-line finding
    source_type: str = ""
    pattern_payload: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {
            "run_id": self.run_id,
            "model": self.model,
            "operator": self.operator,
            "perturbation_class": self.perturbation_class,
            "strategy": self.strategy,
            "correctness": self.correctness,
            "cost": self.cost,
            "flail": self.flail,
            "confidence": self.confidence,
            "test_executed_success": self.test_executed_success,
            "perturbation_strength": self.perturbation_strength,
            "text": self.text,
        }
        if self.source_type:
            data["source_type"] = self.source_type
        if self.pattern_payload is not None:
            data["pattern_payload"] = self.pattern_payload
        return data


def _finite_float(value: Any) -> float | None:
    """Coerce ``value`` to a finite float, or ``None`` when missing/NaN/infinite.

    A ``_results_summary.json`` run dict marks an unmeasured dimension with ``None``
    or ``NaN`` (see ``analyze_worktrees.py``); neither may leak into a card as a
    fabricated number. Mirrors ``signal_store._as_float`` so the card layer and the
    routing signal store agree on what "measured" means.
    """
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):  # NaN and +/-inf are "unmeasured", never a number
        return None
    return f


def _derive_flail(run: dict[str, Any]) -> float:
    """Return the run's flail signal.

    Prefer an explicit ``flail`` column; when absent (the current ``load_results``
    vector has none), fall back to the basin escape rate — the per-run
    search-dynamics signal the lab books already treat as flail. NaN-safe: an
    unmeasured value falls through to ``0.0`` rather than rendering ``"flail nan"``.
    """
    flail = _finite_float(run.get("flail"))
    if flail is not None:
        return flail
    return _finite_float(run.get("escape")) or 0.0


def build_evidence_cards(runs: list[dict[str, Any]]) -> list[EvidenceCard]:
    """Derive one-line finding cards offline from ``load_results`` run dicts.

    One card per completed run, keyed off the measured vector (model, operator,
    strategy, correctness, cost, flail). Rows are skipped when ``narration_failure``
    is truthy or ``correctness`` is unmeasured (``None``/NaN) or negative — a flailed
    or unmeasured run must not become a trusted finding. The card text is a pure
    function of the vector, never an LLM.

    Input shape note (field-name confirmation): the run dicts are the
    ``_results_summary.json`` entries returned by :func:`signal_store.load_results`,
    *not* the Neo4j ``load_runs`` node properties. The two disagree on one name that
    matters here — ``cost`` in the summary vs the ``cost_usd`` property ``load_runs``
    copies it to (it likewise renames ``tokens``→``tokens_total``). This function
    reads the summary names, so it must be fed ``load_results()`` output, and it
    reuses that alias layer rather than hitting Neo4j.

    New ledger signals are consumed only when present (absent/NaN → ``None``, never a
    fabricated number):
      - ``confidence`` [H] — always shown, rendered ``"confidence —"`` when unmeasured.
      - ``perturbation_strength`` [M] — the numeric strength axis (0.0 = baseline);
        omitted from the card when unmeasured.
      - ``test_executed_success`` [M] (bool|None) — independent-suite pass/fail. A run
        with ``False`` is flagged ``UNVERIFIED`` in the text so a failed suite can
        never read as a verified finding (and the card's field lets a consumer
        down-weight or filter it).
    """
    cards: list[EvidenceCard] = []
    for run in runs:
        if run.get("narration_failure"):
            continue
        correctness = _finite_float(run.get("correctness"))
        if correctness is None or correctness < 0:
            continue
        model = run.get("model", "unknown")
        operator = run.get("operator", "unknown")
        pclass = run.get("perturbation_class", "")
        strategy = run.get("strategy", "?")
        cost = _finite_float(run.get("cost")) or 0.0
        flail = _derive_flail(run)
        run_id = str(run.get("worktree_name") or run.get("run_id") or "")
        source_type = str(run.get("source_type", "") or "").lower()
        pattern_payload = (
            _pattern_payload(run.get("pattern_payload"), str(run.get("text", "")))
            if source_type == "pattern"
            else None
        )

        # Ledger signals — measured-or-None, so an absent value never renders as 0.00.
        confidence = _finite_float(run.get("confidence"))
        perturbation_strength = _finite_float(run.get("perturbation_strength"))
        test_executed_success = run.get("test_executed_success")
        if not isinstance(test_executed_success, bool):
            test_executed_success = None  # a non-bool value is unmeasured, not a verdict

        operator_label = operator + (f" (class {pclass})" if pclass else "")
        text = (
            f"{model} under {operator_label} -> correctness {correctness:.2f}, "
            f"cost ${cost:.4f}, flail {flail:.2f}"
        )
        # confidence [H] is always present in the card so an absent signal can't be
        # mistaken for a low one — it renders an explicit em-dash placeholder instead.
        text += f", confidence {confidence:.2f}" if confidence is not None else ", confidence —"
        # perturbation_strength [M] only when measured.
        if perturbation_strength is not None:
            text += f", perturb_strength {perturbation_strength:.2f}"
        # test_executed_success [M] gates the verification claim: a failed suite must
        # be flagged so an unverified finding can never look verified.
        if test_executed_success is True:
            text += ", tests pass"
        elif test_executed_success is False:
            text += ", tests FAIL (unverified)"

        cards.append(
            EvidenceCard(
                run_id=run_id,
                model=model,
                operator=operator,
                perturbation_class=pclass,
                strategy=strategy,
                correctness=correctness,
                cost=cost,
                flail=flail,
                confidence=confidence,
                test_executed_success=test_executed_success,
                perturbation_strength=perturbation_strength,
                text=text,
                source_type=source_type,
                pattern_payload=pattern_payload,
            )
        )
    return cards


# ── Orchestration ───────────────────────────────────────────────


def _coerce_retrieved_authority(value: Any) -> Authority:
    """Parse retrieved metadata, falling back to least authority on malformed values.

    This is deliberately more forgiving than ``knowledge._coerce_authority``, which is used
    when parsing durable records and must reject unknown authorities. Retrieved candidate
    metadata can be sparse or corrupt; it must never gain authority from that ambiguity.
    """
    if isinstance(value, Authority):
        return value
    if isinstance(value, str):
        try:
            return Authority[value.upper()]
        except KeyError:
            return Authority.ADVISORY
    if isinstance(value, int):
        try:
            return Authority(value)
        except ValueError:
            return Authority.ADVISORY
    return Authority.ADVISORY


def _canonical_id(properties: dict[str, Any], fallback: str) -> str:
    """Resolve the canonical cross-store id from a node's properties."""
    for key in ("knowledge_id", "doc_id", "step_id", "entity_id"):
        if properties.get(key):
            return str(properties[key])
    return fallback


def _pattern_payload(value: Any, text: str) -> dict[str, Any] | None:
    """Decode the projection's structured payload from index metadata or its body.

    Chroma metadata is intentionally scalar-only in many deployments, so the producer may store
    the payload as JSON text. Neo4j projections already carry the canonical body. Invalid or
    incomplete payloads are not pattern candidates: retrieval must never manufacture a typed
    pattern surface from arbitrary narrative text.
    """
    if isinstance(value, dict):
        data = value
    elif all(
        hasattr(value, field)
        for field in (
            "claim",
            "population",
            "conditions",
            "support",
            "uncertainty",
            "validity_window",
            "source_experiment",
        )
    ):
        data = {
            "claim": value.claim,
            "population": value.population,
            "conditions": list(value.conditions),
            "support": value.support,
            "uncertainty": value.uncertainty,
            "validity_window": value.validity_window,
            "source_experiment": value.source_experiment,
        }
    elif isinstance(value, str) and value:
        try:
            data = json.loads(value)
        except json.JSONDecodeError:
            return None
    else:
        try:
            data = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            return None
    if not isinstance(data, dict):
        return None
    required = {
        "claim",
        "population",
        "conditions",
        "support",
        "uncertainty",
        "validity_window",
        "source_experiment",
    }
    return data if required.issubset(data) else None


def _source_type(metadata: dict[str, Any], text: str = "") -> str:
    """Resolve a lower-case source type, recognizing only an explicit pattern payload fallback.

    A9-R2b — the projected ``source_type`` field is storage METADATA and its JSON type is
    validated by :func:`_resolve_source_type` before this coercion. Here only a genuine string
    is normalized (trimmed + lower-cased; empty/whitespace counts as absent), so a malformed
    non-string can never be ``str()``-FABRICATED into a type string. An absent key and an
    explicit ``None`` are both absence, and the explicit ``pattern_payload`` fallback still
    applies to them.
    """
    raw = metadata.get("source_type")
    source_type = raw.strip().lower() if isinstance(raw, str) else ""
    if not source_type and metadata.get("pattern_payload") is not None:
        source_type = "pattern"
    return source_type


def _candidate_allowed(
    source_type: str,
    *,
    pattern_projection: bool,
    authority: Authority | None = None,
    evidence_class: str = "",
) -> bool:
    """Apply the two-channel and C5 gates before a hit can become a candidate."""
    if source_type == "fact":
        return False
    if source_type != "pattern":
        return True
    return (
        pattern_projection
        and authority is Authority.DERIVED
        and (not evidence_class or evidence_class == "[C]")
    )


def _resolve_source_type(
    metadata: dict[str, Any],
    text: str,
    cid: str,
    *,
    resolver: Callable[[str], str | None] | None = None,
    leg_errors: dict[str, str] | None = None,
) -> str:
    """Resolve a candidate's ``source_type``, consulting an authoritative resolver when the
    store metadata is silent.

    ``_source_type`` returns ``""`` whenever the store metadata carries no ``source_type``
    (an older projection, e.g. the pre-canonical-state Chroma population). k4's
    no-silent-empties rule types those candidates from an authoritative side channel when
    one is available (``resolver(cid)``), so a store-metadata gap never fabricates an
    untyped record that could outrank a typed one. The resolver is deterministic and
    best-effort: a missing/raising resolver leaves the type empty, and the selection gate
    then excludes the candidate with a recorded reason when a typed candidate exists.

    F3 (u3) — failure is not absence: when a resolver RAISES, the failure is recorded under
    :data:`SOURCE_TYPE_RESOLVER_ERROR_KEY` in ``leg_errors`` (the caller's attempt ledger),
    while the candidate still stays untyped and the pass still returns. A resolver that
    authoritatively returns ``None``/empty records NOTHING: that is a clean absence. The two
    cases are therefore distinguishable in the attempt record instead of both collapsing to
    an empty string (the pre-repair silent-empty). ``leg_errors`` is optional: a direct
    caller that passes none simply does not collect the diagnostic.

    A9-R2b — the projected field's JSON TYPE is validated first. An ABSENT key, an explicit
    ``None`` and a string keep today's behaviour (a nonempty string type is used; an absent
    value falls through to the authoritative resolver / ``pattern_payload`` fallback). A
    PRESENT non-string (dict, nonempty OR empty list, bool, number) is MALFORMED: it records
    :data:`SOURCE_TYPE_METADATA_ERROR_KEY` and returns an untyped candidate WITHOUT consulting
    the resolver — a malformed projection must not be laundered as authoritative absence, and
    :func:`_source_type` must never ``str()``-fabricate a type from it.

    The diagnostic names the candidate the resolver failed on, so an auditor can attribute
    the failure without re-running retrieval. An authoritative empty (``None``, ``""`` or
    whitespace) is a clean absence and records NOTHING — only a raise sets the key.
    """
    raw = metadata.get("source_type")
    if raw is not None and not isinstance(raw, str):
        # A9-R2b: present-but-non-string projected metadata is MALFORMED storage, not a type.
        # Record the named diagnostic (first cause kept, like the resolver failure below) and
        # leave the candidate untyped. Return BEFORE the resolver, so the malformed field is
        # never treated as an absent one the authoritative side channel may fill in.
        if leg_errors is not None:
            leg_errors.setdefault(
                SOURCE_TYPE_METADATA_ERROR_KEY,
                f"projected source_type metadata is not a string for candidate {cid!r}: "
                f"got {type(raw).__name__} {raw!r}; candidate left untyped",
            )
        return ""
    source_type = _source_type(metadata, text)
    if source_type or resolver is None:
        return source_type
    try:
        resolved = resolver(cid)
    except Exception as exc:  # noqa: BLE001 — a resolver failure must never fail retrieval
        if leg_errors is not None:
            # ``setdefault``: the first failure is kept so a swarm of per-candidate raises
            # cannot overwrite the cause with identical noise; a deterministic resolver
            # raises the same way for every cid it touches. The failing candidate is named
            # so the recorded cause is attributable, never an anonymous "something failed".
            leg_errors.setdefault(
                SOURCE_TYPE_RESOLVER_ERROR_KEY,
                f"source_type resolver raised {type(exc).__name__} for candidate {cid!r}: {exc}",
            )
        return source_type
    resolved = (resolved or "").strip().lower()
    return resolved if resolved else source_type


def _launch_leg(name: str, fn: Callable[[], Any]) -> tuple[dict[str, Any] | None, str]:
    """Start one retrieval leg on a daemon worker; return ``(handle, refusal)``.

    Parallelism is preserved (both legs launch before either is awaited). The per-dependency
    bounded semaphore means a stalled backend cannot accumulate unbounded abandoned work
    within ITS dependency, and cannot consume the capacity another dependency's healthy
    fallback needs. A daemon worker can never block process shutdown.
    """
    slots = _LEG_SLOTS.get(name)
    if slots is None:
        return None, f"{name} leg not started: no capacity pool is declared for it"
    if not slots.acquire(blocking=False):
        return None, (
            f"{name} leg not started: all {RETRIEVAL_LEG_CAPACITY[name]} {name} legs are "
            "in flight (a stalled backend is holding this dependency's capacity)"
        )
    handle: dict[str, Any] = {
        "name": name,
        "done": threading.Event(),
        "value": None,
        "error": None,
    }

    def _worker() -> None:
        try:
            handle["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 — delivered to the caller below
            handle["error"] = exc
        finally:
            handle["done"].set()
            slots.release()

    try:
        threading.Thread(target=_worker, name=f"retrieval-{name}", daemon=True).start()
    except BaseException:
        slots.release()
        raise
    return handle, ""


def _await_leg(handle: dict[str, Any], deadline: float) -> tuple[bool, str]:
    """Await one leg against the absolute ``deadline``; return ``(ok, error)``.

    A leg that ALREADY returned is collected regardless of the clock — a stalled sibling
    must never discard a ready result. Only a still-running leg can be failed by the budget;
    its worker keeps running until its own transport bound ends it (daemon, so it is never a
    shutdown blocker).
    """
    remaining = deadline - time.monotonic()
    completed = bool(handle["done"].is_set())
    if not completed and remaining > 0:
        completed = bool(handle["done"].wait(remaining))
    if completed:
        if handle["error"] is not None:
            # Prefix the stable token for a typed embedder failure, so the dense leg (which
            # embeds its query) and the embedding collapse leg both name the SAME distinct
            # state instead of a collapsed class-name traceback.
            return False, _named_leg_error(handle["error"])
        return True, ""
    return False, (
        f"{handle['name']} leg did not return within the remaining {max(remaining, 0.0):.2f}s "
        "of the retrieval budget"
    )


def retrieve(
    raw_work_item: str,
    *,
    dense_store: Any = None,
    graph_client: Any = None,
    phase_objective: str = "",
    commit_sha: str = "",
    repository_id: str = "",
    acl_scope: str = "",
    source_types: Any = (),
    shared_repository_ids: Any = (),
    executor_context_tokens: int = 200_000,
    remaining_input_tokens: int = 200_000,
    rag_token_limit: int = DEFAULT_RAG_TOKEN_LIMIT,
    top_k: int = DEFAULT_TOP_K,
    seed_count: int = DEFAULT_SEED_COUNT,
    now: datetime | None = None,
    pattern_projection: bool = False,
    source_type_resolver: Callable[[str], str | None] | None = None,
    deadline_s: float | None = None,
) -> RetrievalAttempt:
    """Run the deterministic retrieval pipeline and record the attempt.

    Both legs run in parallel (a small thread pool); a leg failure marks that leg
    down rather than failing the pass, and the surviving set selects the named
    fallback mode. Survivors are fused, content-hash deduped, then cosine-collapsed
    (``collapse_redundant``, embeddings optional), graph-expanded, token-budgeted,
    and selected. The ``RetrievalAttempt`` is returned *before* any LLM call so the
    trace survives construction/execution failures.

    ``deadline_s`` bounds the whole pass (default ``FINOPS_RETRIEVAL_BUDGET_S``, 20s):
    leg waits use the remaining budget, the pool is dismissed without joining, and a leg
    that fails or exceeds the budget is NAMED in ``leg_errors`` — a degraded pass is
    never silently pooled with a clean one. A completed leg returning ``[]`` is different:
    it is a successful empty result, so it does not receive a fabricated error. Callers
    must use ``leg_errors`` and ``fallback_mode`` to distinguish unavailable retrieval from
    an empty successful leg; an empty candidate list alone is not a success signal.

    Scope filtering is a hard pre-fusion boundary. Candidates carrying a different,
    non-empty ``repository_id`` are removed before fusion and therefore cannot become
    evidence or graph-expansion seeds. An empty candidate scope remains the documented
    unknown/legacy case handled by :func:`scope_excluded`. ``shared_repository_ids`` is the
    EXPLICIT shared-scope union arm (u2/F2): a candidate in the requested scope OR any
    declared shared scope stays eligible, while a foreign private scope is still excluded.
    The same union shapes the dense leg's where-expression, so the store-side and local
    boundaries agree. The explicit shared scopes ALSO authorize their own ACL namespace
    (R3): the dense ACL clause and :func:`acl_excluded` accept the requested ACL ∪ the shared
    scopes, so a shared record carrying its own ACL is not hidden by an equality to the
    private cell ACL. A foreign private ACL is still excluded and the shared ids never widen
    to a wildcard.

    ``source_types`` is the resolved layer route's phase-shaping prefilter (u2/F2): when
    non-empty, only candidates whose ``source_type`` is in that set enter fusion; an empty
    value is the identity (the pre-existing path). Every dropped candidate is recorded on
    ``source_type_excluded`` with a reason — a routed pass that narrows material is never
    silent (measured-or-absent).

    ``source_type_resolver`` is the k4 no-silent-empties side channel: a deterministic
    ``candidate_id -> source_type`` lookup (never an LLM) consulted when a store's
    metadata carries no ``source_type`` (an older projection), so such a candidate is
    typed from the authoritative durable layer instead of entering selection untyped.
    A candidate that remains untyped after resolution is excluded from the top-K with a
    recorded reason whenever a typed candidate exists (see ``UNTYPED_EXCLUDED_REASON``).
    A resolver that RAISES is itself a named cause, not a silent empty (F3/u3): the first
    failure is recorded in ``leg_errors`` under :data:`SOURCE_TYPE_RESOLVER_ERROR_KEY`
    while the pass still returns, so an auditor can distinguish a resolver failure from an
    authoritative ``None``/empty return (which records nothing).
    """
    t0 = time.monotonic()
    budget_s = (
        float(deadline_s)
        if deadline_s is not None
        else float(os.environ.get(RETRIEVAL_BUDGET_ENV, DEFAULT_RETRIEVAL_BUDGET_S))
    )
    leg_errors: dict[str, str] = {}
    normalized_source_types = _normalize_source_types(source_types)
    shared_scope_ids = _normalize_shared_repository_ids(shared_repository_ids)
    plan = build_query_plan(
        raw_work_item,
        phase_objective=phase_objective,
        pattern_projection=pattern_projection,
        source_types=normalized_source_types,
    )
    filters: dict[str, Any] = {
        "repository_id": repository_id,
        "commit_sha": commit_sha,
        "acl_scope": acl_scope,
        "source_types": list(normalized_source_types),
        "shared_repository_ids": list(shared_scope_ids),
    }
    requested_acl = str(filters.get("acl_scope", ""))

    dense_hits: list[dict[str, Any]] = []
    lexical_hits: list[dict[str, Any]] = []
    # A10-R2: the dense leg's per-call truncation stats. Populated only when a dense search
    # actually returned, so an absent/down dense leg records NO incomplete diagnostic (its
    # failure is already named under ``"dense"``).
    dense_stats: dict[str, Any] = {}
    dense_ok = dense_store is not None
    lexical_ok = graph_client is not None
    graph_ok = graph_client is not None

    def _dense_leg():
        """Run the dense store, preserving its incomplete-search signal.

        Prefer the store's per-call ``search_with_stats`` (A10-R2) — its stats describe THIS
        call, not whatever the last call left on shared mutable state. A store without the
        method (or a legacy double) falls back to ``search()``; we then read its shared
        ``last_search_stats`` / ``last_search_incomplete`` so the pre-refactor production
        shape is still named rather than re-lost. Returns ``(hits, stats)`` either way.
        """
        search_with_stats = getattr(dense_store, "search_with_stats", None)
        if callable(search_with_stats):
            hits, stats = search_with_stats(
                plan.dense_query, top_k=top_k, where=_dense_filter(filters)
            )
            return list(hits or []), dict(stats or {})
        hits = dense_store.search(plan.dense_query, top_k=top_k, where=_dense_filter(filters))
        # Legacy shape: the store carries the signal on itself. ``last_search_incomplete`` is
        # the pre-refactor attribute; ``last_search_stats`` is the richer dict.
        stats: dict[str, Any] = {}
        shared_stats = getattr(dense_store, "last_search_stats", None)
        if isinstance(shared_stats, dict):
            stats = dict(shared_stats)
        legacy_incomplete = getattr(dense_store, "last_search_incomplete", None)
        if isinstance(legacy_incomplete, bool) and "incomplete" not in stats:
            stats["incomplete"] = legacy_incomplete
        return list(hits or []), stats

    def _lexical_leg():
        # The lexical leg queries the *knowledge* full-text index (Knowledge.text),
        # not the Step index: KB records (findings/code/policy) are what we retrieve,
        # never the reasoning Step nodes. It applies the same hard commit pre-filter
        # as the dense leg: nodes with a non-matching, non-null commit_sha are
        # dropped in the store.
        return graph_client.search_knowledge_fulltext(
            plan.lexical_query, limit=top_k, commit=commit_sha
        )

    # Bounded legs (delivery-simplification Units 4-5; review fixes P1/P2): both legs launch
    # on daemon workers under a process-wide in-flight cap, each is awaited against the
    # declared budget, and a leg that fails or exceeds it is NAMED in ``leg_errors`` — a
    # degraded pass is never silently pooled with a clean one. No executor is used: there is
    # nothing whose shutdown could wait for a stuck worker.
    handles: dict[str, dict[str, Any]] = {}
    if dense_ok:
        handle, refusal = _launch_leg("dense", _dense_leg)
        if handle is None:
            leg_errors["dense"] = refusal
            dense_ok = False
        else:
            handles["dense"] = handle
    if lexical_ok:
        handle, refusal = _launch_leg("lexical", _lexical_leg)
        if handle is None:
            leg_errors["lexical"] = refusal
            lexical_ok = False
        else:
            handles["lexical"] = handle
    for name, handle in handles.items():
        ok, error = _await_leg(handle, t0 + budget_s)
        if not ok:
            leg_errors[name] = error
            if name == "dense":
                dense_ok = False
            else:
                lexical_ok = False
        elif name == "dense":
            value = handle["value"]
            # The per-call contract returns ``(hits, stats)``; a legacy list return is kept
            # intact for any store (or double) that predates ``search_with_stats``.
            if isinstance(value, tuple) and len(value) == 2:
                dense_hits, dense_stats = value[0] or [], dict(value[1] or {})
            else:
                dense_hits = value or []
        else:
            lexical_hits = handle["value"] or []

    # A10-R2: the dense store's KNOWN incomplete-search signal becomes a NAMED diagnostic.
    # A bounded expansion that reached the cap before exhausting the scoped corpus may still
    # hold scoped candidates deeper in the ranking, so the pass must not be read as a clean
    # empty. The diagnostic's reason names the scanned count against the corpus bound, so an
    # auditor sees how much of the scoped corpus went unexamined.
    if dense_stats.get("incomplete"):
        scanned = dense_stats.get("scanned")
        corpus = dense_stats.get("corpus")
        leg_errors[DENSE_SEARCH_INCOMPLETE_KEY] = (
            "dense search clipped by bounded expansion before exhausting the scoped corpus "
            f"(scanned={scanned}, corpus={corpus}); scoped candidates may remain unexamined"
        )

    candidates: list[Candidate] = []
    ranks: dict[str, dict[str, int | None]] = {}
    raw_scores: dict[str, dict[str, float | None]] = {}
    graph_paths: dict[str, list[str]] = {}

    # Dense leg → candidates keyed by canonical id (already canonical from Chroma).
    dense_rank = 0
    for hit in dense_hits:
        cid = hit.get("id", "")
        meta = hit.get("metadata") or {}
        text = hit.get("document", "")
        source_type = _resolve_source_type(
            meta, text, cid, resolver=source_type_resolver, leg_errors=leg_errors
        )
        authority = _coerce_retrieved_authority(meta.get("authority"))
        if not _candidate_allowed(
            source_type,
            pattern_projection=plan.pattern_projection,
            authority=authority,
            evidence_class=str(meta.get("evidence_class", "") or ""),
        ):
            continue
        payload = (
            _pattern_payload(meta.get("pattern_payload"), text)
            if source_type == "pattern"
            else None
        )
        if source_type == "pattern" and payload is None:
            continue
        cand = Candidate(
            id=cid,
            text=text,
            content_hash=meta.get("content_hash", ""),
            join_content_hash=compute_content_hash(text),
            authority=authority,
            locator=meta.get("logical_locator", cid),
            commit_sha=meta.get("commit_sha", commit_sha),
            repository_id=meta.get("repository_id", ""),
            observed_at=meta.get("observed_at"),
            dense_rank=dense_rank,
            dense_score=hit.get("distance"),
            token_count=_estimate_tokens(text),
            source_type=source_type,
            pattern_payload=payload,
            evidence_class=str(meta.get("evidence_class", "") or ""),
        )
        candidates.append(cand)
        ranks.setdefault(cid, {})["dense"] = dense_rank
        raw_scores.setdefault(cid, {})["dense"] = hit.get("distance")
        dense_rank += 1

    # Lexical leg → candidates keyed by canonical id (resolved from node properties).
    lexical_rank = 0
    for hit in lexical_hits:
        props = hit.get("properties") or {}
        # A foreign-ACL record never surfaces via the direct lexical leg; a candidate in an
        # authorized shared ACL (the explicit shared repository scope) does — that is the
        # F2/R3 shared-history serving path.
        if acl_excluded(
            str(props.get("acl_scope", "") or ""),
            requested_acl,
            shared_acl_scopes=shared_scope_ids,
        ):
            continue
        cid = _canonical_id(props, hit.get("id", ""))
        text = props.get("text", "")
        source_type = _resolve_source_type(
            props, text, cid, resolver=source_type_resolver, leg_errors=leg_errors
        )
        authority = _coerce_retrieved_authority(props.get("authority"))
        if not _candidate_allowed(
            source_type,
            pattern_projection=plan.pattern_projection,
            authority=authority,
            evidence_class=str(props.get("evidence_class", "") or ""),
        ):
            continue
        payload = (
            _pattern_payload(props.get("pattern_payload"), text)
            if source_type == "pattern"
            else None
        )
        if source_type == "pattern" and payload is None:
            continue
        existing = next((c for c in candidates if c.id == cid), None)
        if existing is not None:
            existing.lexical_rank = lexical_rank
            existing.lexical_score = hit.get("score")
            if source_type == "pattern":
                existing.source_type = source_type
                existing.pattern_payload = payload
            elif not existing.source_type and source_type:
                # Cross-leg typing (k4): the SAME record surfaced by the dense leg with
                # silent metadata and by the typed lexical leg must carry the typed
                # source_type — an empty one can never outrank a typed record it ties.
                existing.source_type = source_type
                if not existing.evidence_class:
                    existing.evidence_class = str(props.get("evidence_class", "") or "")
            ranks.setdefault(cid, {})["lexical"] = lexical_rank
            raw_scores.setdefault(cid, {})["lexical"] = hit.get("score")
            lexical_rank += 1
            continue
        candidates.append(
            Candidate(
                id=cid,
                text=text,
                content_hash=props.get("content_hash", ""),
                join_content_hash=compute_content_hash(text),
                authority=authority,
                locator=props.get("logical_locator", props.get("doc_id", cid)),
                commit_sha=props.get("commit_sha", commit_sha),
                repository_id=props.get("repository_id", ""),
                observed_at=props.get("observed_at"),
                lexical_rank=lexical_rank,
                lexical_score=hit.get("score"),
                token_count=_estimate_tokens(text),
                source_type=source_type,
                pattern_payload=payload,
                evidence_class=str(props.get("evidence_class", "") or ""),
            )
        )
        ranks.setdefault(cid, {})["lexical"] = lexical_rank
        raw_scores.setdefault(cid, {})["lexical"] = hit.get("score")
        lexical_rank += 1

    # Scope isolation (HARD pre-filter): the cell's repository_id must never leak another
    # cell's knowledge, even when the two scopes hold near-identical text. Applied before
    # fusion so an excluded candidate can never become a graph-expansion seed. The explicit
    # shared-scope union (u2/F2) is the second arm: a candidate in a declared shared scope
    # stays eligible, while a foreign private scope is still dropped.
    requested_scope = str(filters.get("repository_id", ""))
    if requested_scope or shared_scope_ids:
        candidates = [
            c
            for c in candidates
            if not scope_excluded(
                c.repository_id, requested_scope, shared_repository_ids=shared_scope_ids
            )
        ]

    # Source-type prefilter (u2/F2): only the resolved layer route's positive material enters
    # fusion. An empty type set is the identity — an unrouted pass is byte-identical to the
    # pre-existing path. A non-empty set drops every candidate outside it and RECORDS the
    # drop, so a routed pass that narrows material is never silent. Applied AFTER both legs
    # so a cross-leg-typed candidate is filtered on its resolved type, and BEFORE fusion so
    # no dropped candidate can become a graph-expansion seed.
    source_type_excluded: list[dict[str, Any]] = []
    if normalized_source_types:
        allowed_types = set(normalized_source_types)
        kept: list[Candidate] = []
        for c in candidates:
            if (c.source_type or "").strip().lower() in allowed_types:
                kept.append(c)
            else:
                source_type_excluded.append(
                    {
                        "id": c.id,
                        "source_type": c.source_type or "untyped",
                        "reason": SOURCE_TYPE_EXCLUDED_REASON,
                    }
                )
        candidates = kept

    # Fuse, content-hash dedupe, then cosine-redundancy collapse (conflicts survive).
    # The k3 source-type ordering signal is conditioned on the deterministic query shape:
    # a phase-objective/findings-shaped query promotes distilled content above bare code,
    # a code-shaped query keeps code first, and anything else (or an absent objective)
    # applies the identity prior — the pre-existing fusion behaviour.
    query_shape = classify_query_shape(plan, phase_objective=phase_objective)
    fused = fuse_candidates(
        candidates,
        exact_terms=plan.exact_terms,
        current_commit=commit_sha,
        now=now,
        query_shape=query_shape,
    )
    fused = deduplicate(fused)

    # Redundancy collapse: cosine > threshold dedupe over the surviving candidates.
    # Embeddings are optional (local Ollama) — when unavailable the similarities dict
    # is empty and collapse_redundant is a no-op; the path is recorded on the attempt.
    embedder: Any = None
    try:
        from agentic_dynamics.knowledge.embeddings import EmbeddingClient

        embedder = EmbeddingClient()
    except Exception as exc:  # optional dep missing → collapse degrades to a no-op
        embedder = None
        leg_errors["embedding"] = f"embedder unavailable: {_named_leg_error(exc)}"

    similarities, dedup_path, embed_error = _pairwise_similarities(
        fused, embedder, timeout_s=max(0.0, budget_s - (time.monotonic() - t0))
    )
    if embed_error:
        leg_errors["embedding"] = embed_error
    fused = collapse_redundant(fused, similarities)

    # Then expand the strongest seeds through the graph (decayed boost). Expansion runs as
    # ONE MORE bounded leg (review finding P1/P2): the client's own ``timeout_ms`` can check
    # traversal progress but cannot interrupt a blocked database request, so the pass must
    # never await it synchronously. It launches on the same daemon/semaphore machinery, is
    # awaited against the same budget, and a timeout KEEPS the unexpanded fusion with a
    # named cause; it is skipped outright (recorded) when too little budget remains.
    remaining_s = budget_s - (time.monotonic() - t0)
    expanded_nodes: list[dict[str, Any]] | None = None
    if graph_client is not None and fused and remaining_s > EXPANSION_MIN_BUDGET_S:
        seeds = [c.id for c in fused[:seed_count]]
        # Seed canonical id → real fused score, for scoring expanded hops below.
        seed_scores = {c.id: c.fused_score for c in fused[:seed_count]}

        def _expand_leg():
            return graph_client.expand_candidates(
                seeds,
                max_depth=2,
                max_neighbors=8,
                max_nodes=40,
                timeout_ms=max(1, int(max(0.0, budget_s - (time.monotonic() - t0)) * 1000)),
                repository_id=repository_id,
                acl_scope=acl_scope,
            )

        handle, refusal = _launch_leg("expansion", _expand_leg)
        if handle is None:
            leg_errors["expansion"] = refusal
        else:
            expand_ok, expand_error = _await_leg(handle, t0 + budget_s)
            if expand_ok:
                expanded_nodes = handle["value"] or []
            else:
                leg_errors["expansion"] = f"expansion incomplete: {expand_error}"
    elif graph_client is not None and fused:
        # The graph client is healthy (its search leg ran); only the neighborhood extension
        # was cut by the budget — recorded, never silent (review finding P1/P6).
        leg_errors["expansion"] = (
            f"expansion skipped: retrieval budget {budget_s:g}s exhausted ({remaining_s:.2f}s left)"
        )

    if expanded_nodes is not None:
        try:
            fused_ids = {c.id for c in fused}
            for node in expanded_nodes:
                props = node.get("properties") or {}
                # Prefer the canonical id the graph leg already resolved; fall back to
                # deriving it from properties (elementId last) for resilience.
                cid = node.get("canonical_id") or _canonical_id(props, node.get("id", ""))
                if cid in fused_ids:
                    continue  # already a direct seed candidate — never re-added
                source_type = _resolve_source_type(
                    props,
                    props.get("text", ""),
                    cid,
                    resolver=source_type_resolver,
                    leg_errors=leg_errors,
                )
                authority = _coerce_retrieved_authority(props.get("authority"))
                # Review-4 A2: an EXPANDED neighbor must pass the same freshness/commit
                # gate as a direct candidate. Without this, a stale SOURCE neighbor could
                # be appended after fusion and selected, bypassing the SOURCE commit gate.
                if (
                    freshness_multiplier(
                        authority=authority,
                        commit_sha=str(props.get("commit_sha", "") or ""),
                        observed_at=props.get("observed_at"),
                        current_commit=commit_sha,
                        now=now,
                    )
                    is None
                ):
                    continue
                if not _candidate_allowed(
                    source_type,
                    pattern_projection=plan.pattern_projection,
                    authority=authority,
                    evidence_class=str(props.get("evidence_class", "") or ""),
                ):
                    continue
                payload = (
                    _pattern_payload(props.get("pattern_payload"), props.get("text", ""))
                    if source_type == "pattern"
                    else None
                )
                if source_type == "pattern" and payload is None:
                    continue
                # An expanded neighbor is part of the same pass, so it obeys the same
                # route prefilter (u2/F2): a source type outside the resolved layer set
                # never surfaces through expansion, or the prefilter would be bypassable.
                if not _source_type_allowed(source_type, normalized_source_types):
                    source_type_excluded.append(
                        {
                            "id": cid,
                            "source_type": source_type or "untyped",
                            "reason": SOURCE_TYPE_EXCLUDED_REASON,
                        }
                    )
                    continue
                if scope_excluded(
                    props.get("repository_id", ""),
                    requested_scope,
                    shared_repository_ids=shared_scope_ids,
                ):
                    continue  # a foreign private neighbor never surfaces via expansion
                # A foreign-ACL neighbor never surfaces via expansion; a neighbor whose ACL is
                # an authorized shared scope does (the F2/R3 shared-history serving path).
                if acl_excluded(
                    str(props.get("acl_scope", "") or ""),
                    requested_acl,
                    shared_acl_scopes=shared_scope_ids,
                ):
                    continue
                origin = node.get("origin_seed") or ""
                seed_score = seed_scores.get(origin)
                if seed_score is None or seed_score <= 0:
                    # Origin seed unresolvable/zero-scored → skip cleanly, never a
                    # zero-score hit.
                    continue
                depth = int(node.get("depth", 0))
                rel_type = str(node.get("rel_type") or "")
                weight = RELATIONSHIP_WEIGHTS.get(rel_type, 0.0)
                # Real seed score × relationship weight × decay — the boost, not a peer.
                boost = graph_boost(seed_score, depth, rel_type)
                fused.append(
                    Candidate(
                        id=cid,
                        text=props.get("text", ""),
                        content_hash=props.get("content_hash", ""),
                        join_content_hash=compute_content_hash(props.get("text", "")),
                        authority=authority,
                        locator=props.get("logical_locator", cid),
                        commit_sha=props.get("commit_sha", commit_sha),
                        repository_id=props.get("repository_id", ""),
                        observed_at=props.get("observed_at"),
                        graph_depth=depth,
                        graph_path=list(node.get("path", [])),
                        relationship_weight=weight,
                        token_count=_estimate_tokens(props.get("text", "")),
                        fused_score=boost,
                        source_type=source_type,
                        pattern_payload=payload,
                        evidence_class=str(props.get("evidence_class", "") or ""),
                    )
                )
        except Exception as exc:
            graph_ok = False
            leg_errors["expansion"] = f"expansion failed: {type(exc).__name__}: {exc}"

    # Record any graph traversal paths on the expanded candidates.
    graph_paths = {c.id: c.graph_path for c in fused if c.graph_path}

    budget = compute_token_budget(
        executor_context_tokens=executor_context_tokens,
        remaining_input_tokens=remaining_input_tokens,
        rag_token_limit=rag_token_limit,
    )

    # k4 no-silent-empties gate (hard rule 4): an untyped candidate (empty source_type after
    # the store metadata AND the resolver were both consulted) never participates in selection
    # ahead of a typed one. When the fused pool holds at least one typed candidate, the
    # untyped survivors are excluded from the top-K and the exclusion is RECORDED with a
    # reason — never silent. A pool that is entirely untyped (a legacy-only store) keeps its
    # candidates selectable: there is no typed record for an untyped one to displace, and an
    # empty answer would be worse than the legacy one (back-compat with the fusion fixtures).
    typed_pool = [c for c in fused if (c.source_type or "").strip()]
    untyped_excluded: list[dict[str, Any]] = []
    if typed_pool and len(typed_pool) < len(fused):
        selection_pool = typed_pool
        untyped_excluded = [
            {"id": c.id, "reason": UNTYPED_EXCLUDED_REASON}
            for c in fused
            if not (c.source_type or "").strip()
        ]
    else:
        selection_pool = fused

    selected = select_evidence(selection_pool, token_budget=budget, max_chunks_per_source=2)

    fallback = resolve_fallback_mode(dense_ok=dense_ok, lexical_ok=lexical_ok, graph_ok=graph_ok)

    attempt = RetrievalAttempt(
        query=raw_work_item,
        query_plan=plan,
        filters=filters,
        candidates=fused,
        ranks=ranks,
        raw_scores=raw_scores,
        graph_paths=graph_paths,
        selected_evidence=selected,
        token_count=sum(c.token_count for c in selected),
        latency_ms=round((time.monotonic() - t0) * 1000.0, 2),
        cache_status="unknown",
        dedup_path=dedup_path,
        leg_errors=leg_errors,
        fallback_mode=fallback.value,
        untyped_excluded=untyped_excluded,
        source_type_excluded=source_type_excluded,
        timestamp=datetime.now(timezone.utc).isoformat(),
    )
    return attempt


def _dense_filter(filters: dict[str, Any]) -> dict[str, Any]:
    """Build the Chroma ``where`` metadata filter from hard scope filters.

    Chroma requires a ``where`` dict to carry exactly one top-level key, so multiple
    conditions are combined under ``$and`` (a bare multi-key dict is rejected by
    ``validate_where``). The commit scope is a HARD pre-filter for **source code**
    only: a stored chunk is eligible when its ``commit_sha`` is empty
    (unknown/current), equals the worktree's commit, OR its ``authority`` is one of
    the commit-exempt knowledge authorities (:data:`COMMIT_EXEMPT_AUTHORITY_NAMES` —
    ``MEASURED``/``DERIVED``/``ADVISORY``). The gate keeps another branch's ``SOURCE``
    code out; it must not hide revision-independent knowledge. Equality clauses (one
    per authority) are deliberate — the authority values are the exact strings
    persisted by ``scripts/kb_worker.py`` (``record.authority.name``), and Chroma's
    ``$or`` matches them directly.

    The repository clause is the requested scope UNION the explicit shared scope ids
    (u2/F2): a single scope stays the historical equality, while a requested-plus-shared
    pass becomes a ``$or`` over both ids — a declared shared repository stays retrievable
    from the dense leg. A foreign private scope is not in the union and is thereby excluded.

    The ACL clause (u2/F2, R3) is the requested ACL UNION the authorized shared ACL scopes —
    the SAME explicit shared ids, because the cell convention sets ``repository_id ==
    acl_scope`` and an explicitly shared repository authorizes its own ACL namespace. A
    single ACL stays the historical equality; a requested-plus-shared pass becomes a ``$or``
    over both, so a shared decision carrying its OWN ACL is no longer hidden by an equality
    to the private cell ACL. Without a requested ACL the clause is omitted entirely, so an
    ACL-free pass is byte-identical to the pre-existing filter.
    """
    conditions: list[dict[str, Any]] = []
    repository_scope = _repository_scope_union(
        filters.get("repository_id"), filters.get("shared_repository_ids")
    )
    if len(repository_scope) == 1:
        conditions.append({"repository_id": repository_scope[0]})
    elif len(repository_scope) > 1:
        conditions.append({"$or": [{"repository_id": scope} for scope in repository_scope]})
    requested_acl = str(filters.get("acl_scope") or "").strip()
    if requested_acl:
        acl_scopes = _acl_scope_union(requested_acl, filters.get("shared_repository_ids"))
        if len(acl_scopes) == 1:
            conditions.append({"acl_scope": acl_scopes[0]})
        else:
            conditions.append({"$or": [{"acl_scope": scope} for scope in acl_scopes]})
    commit = filters.get("commit_sha")
    if commit:
        conditions.append(
            {
                "$or": [
                    {"commit_sha": ""},
                    {"commit_sha": commit},
                    *[{"authority": name} for name in COMMIT_EXEMPT_AUTHORITY_NAMES],
                ]
            }
        )
    if not conditions:
        return {}
    if len(conditions) == 1:
        return conditions[0]
    return {"$and": conditions}


def render_evidence_packet(selected: list[Candidate]) -> str:
    """Render the selected evidence as a delimited, untrusted evidence packet."""
    if not selected:
        return ""
    lines = []
    for c in selected:
        surface = f" | surface={c.source_type}" if c.source_type else ""
        pattern = (
            f" | pattern={json.dumps(c.pattern_payload, sort_keys=True)}"
            if c.pattern_payload is not None
            else ""
        )
        lines.append(
            f"{c.citation()} | authority={c.authority.name} | score={c.fused_score:.4f}"
            f"{surface}{pattern}\n{c.text}"
        )
    return "\n\n".join(lines)
