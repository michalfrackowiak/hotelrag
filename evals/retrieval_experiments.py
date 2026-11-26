"""Offline comparison of retrieval strategies on a deterministic proxy corpus.

Standard library only: no LLM, network, database, pandas or FAISS calls. The
"vector" strategy is a deterministic token-overlap PROXY for embedding search,
not real vector retrieval. The corpus is rebuilt from the hand-checked metric
rows in ``tests/fixtures/golden_expected.json`` using the document shape of
``backend.rag.InsightText`` (without importing pandas or the backend).

Measurements use the eval set's ``supported`` cases. Relevance for Recall@k is
a document whose ``metadata.metric`` matches one of ``expected_metrics``;
``expected_filters`` and ``expected_period`` additionally drive the metadata
filter, the hybrid boost and the rerank stage. Oracle metadata matching is used
here to measure the upper bound of filtering: a production query would need a
separate parser to obtain the same metadata.
"""

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_GOLDEN_PATH = _REPO_ROOT / "tests" / "fixtures" / "golden_expected.json"
_DEFAULT_SET = Path("evals/v1/eval_set.jsonl")
_DEFAULT_OUT = Path("evals/results/retrieval_comparison.json")

STRATEGIES = ("vector", "metadata_filtered", "hybrid", "hybrid_reranked")
K_VALUES = (1, 3, 5, 10)
# The roadmap quality gate requires at least 100 reviewed evaluation questions
# (total), not 100 supported ones. Guard on the total and report supported count.
MIN_TOTAL_CASES = 100

# Fixed ranking constants. They are deliberately simple and documented so the
# run can be reproduced exactly; they are not tuned against a real index.
TOKEN_BOOST = 0.25
METADATA_BOOST = 0.5
RERANK_BOOST = 0.4
RERANK_CANDIDATES = max(K_VALUES)
FIXED_GENERATED_AT = "2026-01-01T00:00:00+00:00"

METRIC_LABELS = {
    "total_revenue": "total revenue",
    "cancellation_rate": "cancellation rate",
    "avg_lead_time": "average lead time",
    "adr": "ADR average daily rate",
    "total_stay": "total stay nights",
    "bookings": "bookings",
}
METRIC_ALIASES = {
    "revenue": "total_revenue",
    "cancellation": "cancellation_rate",
    "lead_time": "avg_lead_time",
    "stay": "total_stay",
    "stay_length": "total_stay",
}
# Distinctive words used by the lexical proxy to bridge user paraphrases
# ("sales", "income", "daily rate", ...) to an insight's metric name.
METRIC_SYNONYMS = {
    "total_revenue": frozenset({"revenue", "revenues", "sales", "income", "total"}),
    "cancellation_rate": frozenset({"cancellation", "cancellations", "canceled", "cancelled"}),
    "adr": frozenset({"adr", "daily"}),
    "avg_lead_time": frozenset({"lead", "leads"}),
    "total_stay": frozenset({"stay", "stays", "nights", "night"}),
    "bookings": frozenset({"booking", "bookings", "reservation", "reservations"}),
}
_TOKEN_RE = re.compile(r"[a-z]+|\d+")
_YEAR_MONTH_RE = re.compile(r"(\d{4})-(\d{2})")
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")

_PROXY_NOTE = (
    "OFFLINE PROXY MEASUREMENT, NOT A REAL-EMBEDDING RESULT. The 'vector' "
    "strategy is a deterministic token-overlap stand-in for embedding search; "
    "the corpus is built from golden-fixture aggregates, not from a populated "
    "FAISS index, and metadata filtering uses eval-set ground truth as an "
    "oracle. Final configuration must be confirmed with real Ollama embeddings "
    "on the approved eval set before changing production retrieval."
)

STRATEGY_DESCRIPTIONS = {
    "vector": "Token overlap between the question and insight text (PROXY for embeddings).",
    "metadata_filtered": "Oracle metadata match (metric/filters/period) restricts candidates first.",
    "hybrid": "Token overlap plus a boost for documents matching expected metadata.",
    "hybrid_reranked": "Hybrid, then a second-stage boost for exact metric and period matches.",
}


def _display_path(path: Path) -> str:
    """Render a path relative to the repository root with stable separators."""
    try:
        return path.resolve().relative_to(_REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def load_cases(path: Path) -> list[dict[str, Any]]:
    """Read one JSON object per non-blank line of a JSONL evaluation set."""
    cases: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                case = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
            if not isinstance(case, dict):
                raise ValueError(f"{path}:{line_number}: expected a JSON object")
            cases.append(case)
    return cases


def load_golden(path: Path | None = None) -> dict[str, Any]:
    """Load the hand-checked golden aggregates used to build the corpus."""
    target = path or _GOLDEN_PATH
    payload = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{target}: expected a JSON object")
    return payload


def build_corpus(golden: dict[str, Any]) -> list[dict[str, Any]]:
    """Build one deterministic insight document per golden metric row.

    Each document mirrors ``InsightText`` metadata: ``type``, ``metric``,
    ``source``, ``dataset_version``, ``filters``, ``period``, ``generated_at``,
    ``dimensions`` and ``supporting_values``. ``generated_at`` is fixed so two
    runs rank identically. Document ids are stable and order the tie-breaks.
    """
    documents: list[dict[str, Any]] = []
    months = list(golden.get("monthly_trends", {}).get("months", []))
    source = "hotel_bookings"
    dataset_version = "golden-fixture"

    def add(
        doc_id: str,
        text: str,
        metric: str,
        dimensions: list[str],
        filters: dict[str, Any],
        period: str | None,
        supporting_values: list[dict[str, Any]],
    ) -> None:
        documents.append(
            {
                "doc_id": doc_id,
                "text": text,
                "metadata": {
                    "type": "insight",
                    "metric": metric,
                    "source": source,
                    "dataset_version": dataset_version,
                    "filters": filters,
                    "period": period,
                    "generated_at": FIXED_GENERATED_AT,
                    "dimensions": dimensions,
                    "supporting_values": supporting_values,
                },
            }
        )

    def month_name(month_number: int) -> str:
        if 1 <= month_number <= len(months):
            return str(months[month_number - 1])
        return "Unknown"

    for row in golden.get("revenue_by_period", []):
        date = str(row["date"])
        year, month_number = int(date[:4]), int(date[5:7])
        period = date[:7]
        value = float(row["total_revenue"])
        name = month_name(month_number)
        add(
            f"revenue-period-{date}",
            f"total_revenue total revenue for {name} {year} ({period}, month {month_number}): "
            f"{value:.2f} EUR.",
            "total_revenue",
            ["date"],
            {},
            period,
            [{"year": year, "month": name, "total_revenue": value}],
        )

    for row in golden.get("cancellation_by_period", []):
        date = str(row["date"])
        year, month_number = int(date[:4]), int(date[5:7])
        period = date[:7]
        rate = float(row["cancellation_rate"])
        name = month_name(month_number)
        add(
            f"cancellation-period-{date}",
            f"cancellation_rate cancellation rate for {name} {year} ({period}, month "
            f"{month_number}): {rate:.2f} percent, {int(row['cancellations'])} cancellations "
            f"of {int(row['total_bookings'])} bookings.",
            "cancellation_rate",
            ["date"],
            {},
            period,
            [
                {
                    "year": year,
                    "month": name,
                    "cancellation_rate": rate,
                    "cancellations": int(row["cancellations"]),
                    "total_bookings": int(row["total_bookings"]),
                }
            ],
        )

    for row in golden.get("lead_time_by_period", []):
        date = str(row["date"])
        year, month_number = int(date[:4]), int(date[5:7])
        period = date[:7]
        value = float(row["avg_lead_time"])
        name = month_name(month_number)
        add(
            f"lead-time-period-{date}",
            f"avg_lead_time average lead time for {name} {year} ({period}, month "
            f"{month_number}): {value:.2f} days.",
            "avg_lead_time",
            ["date"],
            {},
            period,
            [{"year": year, "month": name, "avg_lead_time": value}],
        )

    for country, count in golden.get("geographical_dist", {}).items():
        add(
            f"country-{country}",
            f"bookings bookings for country {country}: {int(count)} bookings.",
            "bookings",
            ["country"],
            {"country": str(country)},
            None,
            [{"country": str(country), "bookings": int(count)}],
        )

    for hotel, values in golden.get("adr_by_hotel", {}).items():
        points = [float(value) for value in values]
        mean = sum(points) / len(points) if points else 0.0
        add(
            f"adr-hotel-{hotel}",
            f"adr ADR average daily rate for hotel {hotel}: mean {mean:.2f} EUR from "
            f"{len(points)} values ({', '.join(f'{value:.2f}' for value in points)}).",
            "adr",
            ["hotel"],
            {"hotel": str(hotel)},
            None,
            [{"hotel": str(hotel), "adr_mean": mean, "adr_values": points}],
        )

    for hotel, values in golden.get("stay_by_hotel", {}).items():
        week = float(values["stays_in_week_nights"])
        weekend = float(values["stays_in_weekend_nights"])
        total = week + weekend
        add(
            f"stay-hotel-{hotel}",
            f"total_stay total stay nights for hotel {hotel}: week {week:.2f}, weekend "
            f"{weekend:.2f}, total {total:.2f} nights.",
            "total_stay",
            ["hotel"],
            {"hotel": str(hotel)},
            None,
            [
                {
                    "hotel": str(hotel),
                    "stays_in_week_nights": week,
                    "stays_in_weekend_nights": weekend,
                    "total_stay": total,
                }
            ],
        )

    monthly = golden.get("monthly_trends", {})
    for month, count in zip(monthly.get("months", []), monthly.get("bookings", []), strict=False):
        add(
            f"monthly-{month}",
            f"bookings monthly bookings in {month}: {int(count)} bookings.",
            "bookings",
            ["month"],
            {},
            None,
            [{"month": str(month), "bookings": int(count)}],
        )

    dataset = golden.get("dataset", {})
    if dataset:
        hotels = ", ".join(str(hotel) for hotel in dataset.get("hotels", []))
        add(
            "dataset-bookings",
            f"bookings bookings in dataset: {int(dataset.get('row_count', 0))} bookings, "
            f"{int(dataset.get('cancelled_row_count', 0))} cancelled bookings; hotels {hotels}.",
            "bookings",
            ["dataset"],
            {},
            None,
            [dict(dataset)],
        )

    return documents


def _tokens(text: object) -> set[str]:
    """Lowercase word/number tokens; underscores are handled as separators."""
    return set(_TOKEN_RE.findall(str(text).lower().replace("_", " ")))


def metric_matches(document_metric: object, expected_metrics: list[str]) -> bool:
    """Return whether a document metric names one of the expected metrics."""
    name = str(document_metric or "").lower()
    for metric in expected_metrics:
        canonical = METRIC_ALIASES.get(metric.lower(), metric.lower())
        if name == canonical or name == metric.lower():
            return True
    return False


def filters_compatible(document_filters: object, expected_filters: dict[str, Any]) -> bool:
    """Keep a document unless it contradicts an expected filter value.

    An unfiltered aggregate (empty ``filters``) is compatible with every query:
    it is a superset of the requested slice. This rule keeps metadata filtering
    from removing the only relevant document for a case.
    """
    if not isinstance(document_filters, dict) or not expected_filters:
        return True
    return all(
        key not in expected_filters or expected_filters[key] == value
        for key, value in document_filters.items()
    )


def period_compatible(document_period: object, expected_period: str | None) -> bool:
    """Keep a document unless its period clearly contradicts the expected one.

    Unperiodized aggregates (``None``) are always compatible. Year, month and
    ``YYYY-MM..YYYY-MM`` / ``YYYY..YYYY`` ranges are supported.
    """
    if not expected_period or not document_period:
        return True
    text = str(document_period)
    match = _YEAR_MONTH_RE.search(text)
    if match:
        doc_year, doc_month = int(match.group(1)), int(match.group(2))
    else:
        year_match = _YEAR_RE.search(text)
        if not year_match:
            return True
        doc_year, doc_month = int(year_match.group(0)), None

    parts = [part.strip() for part in str(expected_period).split("..")]
    bounds: list[tuple[int, int | None]] = []
    for part in parts:
        match = _YEAR_MONTH_RE.fullmatch(part)
        if match:
            bounds.append((int(match.group(1)), int(match.group(2))))
        elif len(part) == 4 and part.isdigit():
            bounds.append((int(part), None))
        else:
            return True
    if len(bounds) == 2:
        # A range covers every period between its endpoints. Some months have
        # no aggregate row, but an existing row inside the range still fits.
        lower = (bounds[0][0], bounds[0][1] or 1)
        upper = (bounds[1][0], bounds[1][1] or 12)
        return lower <= (doc_year, doc_month or 1) <= upper
    if len(bounds) == 1:
        year, month = bounds[0]
        return doc_year == year and (month is None or doc_month is None or doc_month == month)
    return False


def lexical_score(question: str, document: dict[str, Any]) -> float:
    """Deterministic token-overlap PROXY for an embedding similarity score."""
    query_tokens = _tokens(question)
    document_tokens = _tokens(document["text"])
    union = query_tokens | document_tokens
    score = len(query_tokens & document_tokens) / len(union) if union else 0.0
    metric = str(document["metadata"].get("metric") or "")
    for name, words in METRIC_SYNONYMS.items():
        if metric == name and query_tokens & words:
            score += TOKEN_BOOST
            break
    return score


def metadata_match(case: dict[str, Any], document: dict[str, Any]) -> bool:
    """Oracle check of metric/filter/period metadata against a case."""
    metadata = document["metadata"]
    expected_metrics = case.get("expected_metrics") or []
    expected_filters = case.get("expected_filters") or {}
    return (
        metric_matches(metadata.get("metric"), expected_metrics)
        and filters_compatible(metadata.get("filters"), expected_filters)
        and period_compatible(metadata.get("period"), case.get("expected_period"))
    )


def rank_documents(
    case: dict[str, Any], documents: list[dict[str, Any]], strategy: str
) -> list[dict[str, Any]]:
    """Rank all documents for one case under one strategy (stable tie-breaks)."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy: {strategy}")

    order = {document["doc_id"]: index for index, document in enumerate(documents)}
    candidates = (
        [document for document in documents if metadata_match(case, document)]
        if strategy == "metadata_filtered"
        else list(documents)
    )
    scored = [
        (
            lexical_score(str(case.get("question") or ""), document),
            order[document["doc_id"]],
            document,
        )
        for document in candidates
    ]

    if strategy in {"vector", "metadata_filtered"}:
        ranked = sorted(scored, key=lambda item: (-item[0], item[1]))
    elif strategy == "hybrid":
        for index, item in enumerate(scored):
            if metadata_match(case, item[2]):
                scored[index] = (item[0] + METADATA_BOOST, item[1], item[2])
        ranked = sorted(scored, key=lambda item: (-item[0], item[1]))
    else:  # hybrid_reranked: reorder only the first-stage top candidates
        for index, item in enumerate(scored):
            if metadata_match(case, item[2]):
                scored[index] = (item[0] + METADATA_BOOST, item[1], item[2])
        first_stage = sorted(scored, key=lambda item: (-item[0], item[1]))[:RERANK_CANDIDATES]
        expected_metrics = set(case.get("expected_metrics") or [])
        expected_period = case.get("expected_period")
        reranked = []
        for item in first_stage:
            metadata = item[2]["metadata"]
            exact_metric = str(metadata.get("metric")) in expected_metrics
            exact_period = (
                bool(expected_period)
                and bool(metadata.get("period"))
                and period_compatible(metadata.get("period"), expected_period)
            )
            boost = RERANK_BOOST if exact_metric and exact_period else 0.0
            reranked.append((item[0] + boost, item[1], item[2]))
        ranked = sorted(reranked, key=lambda item: (-item[0], item[1]))

    return [item[2] for item in ranked]


def recall_hit(case: dict[str, Any], ranked: list[dict[str, Any]], k: int) -> int:
    """Return 1 when at least one expected metric appears in the top k."""
    expected_metrics = case.get("expected_metrics") or []
    return int(
        any(
            metric_matches(document["metadata"].get("metric"), expected_metrics)
            for document in ranked[:k]
        )
    )


def build_report(
    cases: list[dict[str, Any]], set_path: Path, golden_path: Path | None = None
) -> dict[str, Any]:
    """Measure Recall@k for every strategy/k on all supported cases."""
    corpus = build_corpus(load_golden(golden_path))
    supported = [
        case
        for case in cases
        if case.get("expected_classification") == "supported" and case.get("expected_metrics")
    ]
    categories = sorted({str(case.get("category")) for case in supported})

    results: dict[str, dict[str, Any]] = {}
    for strategy in STRATEGIES:
        by_k: dict[str, Any] = {}
        ranked_by_case = [rank_documents(case, corpus, strategy) for case in supported]
        for k in K_VALUES:
            per_category: dict[str, Any] = {}
            for category in categories:
                hits = sum(
                    recall_hit(case, ranked, k)
                    for case, ranked in zip(supported, ranked_by_case, strict=False)
                    if case.get("category") == category
                )
                total = sum(1 for case in supported if case.get("category") == category)
                per_category[category] = {
                    "hits": hits,
                    "cases": total,
                    "recall": round(hits / total, 4) if total else None,
                }
            hits = sum(
                recall_hit(case, ranked, k)
                for case, ranked in zip(supported, ranked_by_case, strict=False)
            )
            total = len(supported)
            by_k[str(k)] = {
                "hits": hits,
                "cases": total,
                "recall": round(hits / total, 4) if total else None,
                "per_category": per_category,
            }
        results[strategy] = by_k

    best = max(
        (
            (results[strategy]["5"]["recall"] or 0.0, -STRATEGIES.index(strategy), strategy)
            for strategy in STRATEGIES
        ),
        key=lambda item: item[0],
    )

    return {
        "eval_set": _display_path(set_path),
        "generated_at": datetime.now(UTC).isoformat(),
        "note": _PROXY_NOTE,
        "is_real_embedding_measurement": False,
        "corpus": {
            "source": _display_path(golden_path or _GOLDEN_PATH),
            "documents": len(corpus),
            "shape": "InsightText-style metadata (metric, dimensions, filters, period, values)",
            "generated_at": FIXED_GENERATED_AT,
        },
        "strategies": list(STRATEGIES),
        "strategy_descriptions": STRATEGY_DESCRIPTIONS,
        "k_values": list(K_VALUES),
        "supported_cases": len(supported),
        "results": results,
        "best_proxy_recall_at_5": {"strategy": best[2], "recall": best[0]},
        "data_quality": {
            "total_cases": len(cases),
            "supported_cases": len(supported),
            "minimum_total_required": MIN_TOTAL_CASES,
            "guard_passes": len(cases) >= MIN_TOTAL_CASES,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", type=Path, default=_DEFAULT_SET)
    parser.add_argument("--out", type=Path, default=_DEFAULT_OUT)
    parser.add_argument(
        "--min-total-cases",
        type=int,
        default=MIN_TOTAL_CASES,
        help="Data-quality guard: exit nonzero below this many total evaluation cases.",
    )
    args = parser.parse_args()

    cases = load_cases(args.set)
    report = build_report(cases, args.set)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    supported = report["supported_cases"]
    best = report["best_proxy_recall_at_5"]
    print(f"supported_cases={supported} corpus_documents={report['corpus']['documents']}")
    for strategy in STRATEGIES:
        values = " ".join(f"@{k}={report['results'][strategy][str(k)]['recall']}" for k in K_VALUES)
        print(f"{strategy}: {values}")
    print(f"best proxy Recall@5: {best['strategy']} ({best['recall']})")
    print(f"report: {args.out}")
    print(_PROXY_NOTE)

    total = len(cases)
    if total < args.min_total_cases:
        print(f"data quality guard FAILED: {total} total cases < {args.min_total_cases} required")
        return 1
    if supported < MIN_TOTAL_CASES:
        print(
            f"note: {supported} supported cases; model-quality gates still need "
            "human-reviewed sign-off"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
