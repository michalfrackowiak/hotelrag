"""Deterministic safety gate for the chat endpoint.

This module is deliberately pure: no network, database, model call, or settings
import. Every string it returns is a fixed constant, so refusals and
clarifications can never invent figures or leak internal details.

The keyword vocabulary comes from ``metric_definitions.METRIC_DEFINITIONS`` (the
same dictionary used by analytics and documentation) plus a short list of
documented synonyms that users actually type, such as "bookings", "stay", and
"country". Classification is keyword based on purpose: it must be repeatable
and must never depend on a generative model.

Rules, in order:

1. A metric phrase/word (revenue, cancellation, adr, lead time, stay, bookings,
   ...) makes the question ``supported``; the retrieval step still has to find
   evidence before an answer is generated.
2. A period signal without a metric (a month, year, trend, "last year", ...)
   is ``ambiguous``: the user must name the metric.
3. A vague comparison/superlative ("best", "compare", "which", "highest", ...)
   without a metric or period is ``ambiguous``.
4. A dimension-only question ("hotels", "countries", ...) is ``ambiguous``
   because it still lacks a metric.
5. Anything else has no analytics signal and is ``unsupported``.
"""

import math
import re
from collections.abc import Iterable
from typing import Literal

from metric_definitions import METRIC_DEFINITIONS

QuestionKind = Literal["supported", "ambiguous", "unsupported"]

# Fixed, non-sensitive user-facing messages. They contain no numbers and no
# information about the data, the model, or the index.
_REFUSAL_TEXT = (
    "Sorry, Context is insufficient. Please try asking a different analytics "
    "question. I'm here to help."
)
_CLARIFICATION_TEXT = (
    "Could you clarify the question? Please name the metric and/or the period "
    "you are interested in (for example, revenue or cancellation rate for a "
    "given month), and I will answer from the available analytics."
)

# Convention entries in the metric dictionary are data conventions, not
# answerable analytics metrics on their own; they are period signals instead.
_CONVENTION_TOKENS = frozenset({"date", "currency", "timezone", "time", "length", "rate"})

# Tokens taken directly from documented metric names (after splitting on "_"),
# e.g. revenue, cancellation, canceled, booking, adr, stay.
_DOCUMENTED_METRIC_TOKENS = frozenset(
    token
    for name in METRIC_DEFINITIONS
    for token in name.split("_")
    if token not in _CONVENTION_TOKENS
)

# Synonyms for the same metrics/dimensions, including the dimension names used
# by the generated insight documents in rag.py (country, hotel, bookings).
_METRIC_SYNONYMS = frozenset(
    {
        "revenue",
        "revenues",
        "cancellation",
        "cancellations",
        "canceled",
        "cancelled",
        "adr",
        "booking",
        "bookings",
        "stay",
        "stays",
        "nights",
        "night",
        "lead",
        "sales",
        "income",
        "reservation",
        "reservations",
        "rate",
    }
)
_METRIC_WORDS = _DOCUMENTED_METRIC_TOKENS | _METRIC_SYNONYMS

# Dimensions alone do not name a metric; they trigger a clarification.
_DIMENSION_WORDS = frozenset(
    {"hotel", "hotels", "country", "countries", "geographical", "geography"}
)

_METRIC_PHRASES = (
    "total revenue",
    "revenue trend",
    "cancellation rate",
    "average daily rate",
    "daily rate",
    "lead time",
    "lead-time",
    "length of stay",
    "average stay",
    "monthly bookings",
    "bookings by country",
    "country distribution",
    "geographical distribution",
)

_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
    "jan",
    "feb",
    "mar",
    "apr",
    "jun",
    "jul",
    "aug",
    "sep",
    "sept",
    "oct",
    "nov",
    "dec",
)
_PERIOD_WORDS = frozenset(
    {
        "date",
        "dates",
        "month",
        "months",
        "year",
        "years",
        "period",
        "periods",
        "daily",
        "weekly",
        "monthly",
        "yearly",
        "annual",
        "trend",
        "trends",
        "seasonality",
        *_MONTHS,
    }
)
_PERIOD_PHRASES = (
    "last month",
    "this month",
    "last year",
    "this year",
    "over time",
    "month over month",
    "year over year",
    "year-on-year",
    "period over period",
    "per month",
    "per year",
)

_VAGUE_WORDS = frozenset(
    {
        "best",
        "worst",
        "highest",
        "lowest",
        "top",
        "bottom",
        "most",
        "least",
        "better",
        "worse",
        "compare",
        "comparison",
        "compared",
        "versus",
        "vs",
        "difference",
        "differences",
        "which",
        "explain",
        "overview",
    }
)

_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_WORD_RE = re.compile(r"[a-z]+")


def _normalize(question: str) -> str:
    """Lowercase and collapse whitespace so phrase matching is stable."""
    return " ".join((question or "").lower().split())


def _has_word(text: str, words: frozenset[str]) -> bool:
    """Match whole words, not substrings (so "most" does not match "almost")."""
    return any(token in words for token in _WORD_RE.findall(text))


def _has_phrase(text: str, phrases: Iterable[str]) -> bool:
    return any(phrase in text for phrase in phrases)


def classify_question(question: str) -> QuestionKind:
    """Classify a question into supported, ambiguous, or unsupported.

    The rules are intentionally deterministic and documented in the module
    docstring. This function never calls a model and never reads data.
    """
    text = _normalize(question)
    if not text:
        return "unsupported"

    if _has_word(text, _METRIC_WORDS) or _has_phrase(text, _METRIC_PHRASES):
        return "supported"

    if (
        _has_word(text, _PERIOD_WORDS)
        or _has_phrase(text, _PERIOD_PHRASES)
        or _YEAR_RE.search(text)
    ):
        return "ambiguous"

    if _has_word(text, _VAGUE_WORDS):
        return "ambiguous"

    if _has_word(text, _DIMENSION_WORDS):
        return "ambiguous"

    return "unsupported"


def _score_of(document: object) -> float | None:
    """Read an optional retrieval score from a (document, score) pair or object."""
    if isinstance(document, tuple) and len(document) == 2:
        candidate = document[1]
    else:
        candidate = getattr(document, "score", None)
    if candidate is None:
        return None
    try:
        score = float(candidate)
    except (TypeError, ValueError):
        return None
    return score if math.isfinite(score) else None


def has_sufficient_evidence(
    docs: Iterable[object] | None,
    threshold: float,
    score_is_distance: bool = True,
) -> bool:
    """Return whether retrieved documents can ground an answer.

    No documents means insufficient evidence. ``threshold <= 0`` disables score
    filtering entirely, leaving only the no-documents gate. Otherwise the
    threshold is a MAXIMUM distance when ``score_is_distance`` is True (the
    default, matching FAISS ``IndexFlatL2`` where lower is better) or a MINIMUM
    similarity when it is False (higher is better). A document without a score
    is always accepted: a store that supplies no scores cannot be judged.
    """
    documents = list(docs) if docs is not None else []
    if not documents:
        return False
    if threshold <= 0:
        return True

    scores = [score for document in documents if (score := _score_of(document)) is not None]
    if not scores:
        return True
    if score_is_distance:
        return any(score <= threshold for score in scores)
    return any(score >= threshold for score in scores)


def refusal_message() -> str:
    """Return the fixed, safe refusal text (no numbers, no internal details)."""
    return _REFUSAL_TEXT


def clarification_message() -> str:
    """Return the fixed clarification text asking for a metric and/or period."""
    return _CLARIFICATION_TEXT
