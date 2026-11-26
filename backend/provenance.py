"""Build reproducibility metadata for analytical artifacts.

This module is pure: it reads configuration and the local ``pyproject.toml``
only, and never touches the database, the network or process state. Charts
attach the result to ``layout.meta`` and RAG documents attach the same values
to their LangChain metadata.
"""

import tomllib
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from config import settings
from schemas import Provenance

_FALLBACK_APP_VERSION = "0.1.0"
_PYPROJECT_PATH = Path(__file__).resolve().parent.parent / "pyproject.toml"
_app_version: str | None = None


def app_version() -> str:
    """Return the project version from ``pyproject.toml`` (fallback ``0.1.0``).

    ``tomllib`` is part of the Python 3.11 standard library, so no third-party
    parser is needed. If the file is missing or malformed, the documented
    constant is used instead so artifact generation never fails on metadata.
    """
    global _app_version
    if _app_version is None:
        version = _FALLBACK_APP_VERSION
        try:
            with _PYPROJECT_PATH.open("rb") as handle:
                version = str(tomllib.load(handle)["project"]["version"]) or version
        except (OSError, KeyError, TypeError, ValueError):
            version = _FALLBACK_APP_VERSION
        _app_version = version
    return _app_version


def normalize_filters(filters: BaseModel | dict | None = None) -> dict[str, Any]:
    """Return filters as a plain dict without explicitly unset values."""
    if isinstance(filters, BaseModel):
        return filters.model_dump(exclude_none=True)
    if isinstance(filters, dict):
        return {key: value for key, value in filters.items() if value is not None}
    return {}


def period_label(filters: BaseModel | dict | None = None) -> str | None:
    """Describe the active arrival period, or return None when unbounded."""
    values = normalize_filters(filters)
    year = values.get("arrival_date_year")
    month_from = values.get("month_from")
    month_to = values.get("month_to")
    parts: list[str] = []
    if year is not None:
        parts.append(str(year))
    if month_from is not None or month_to is not None:
        parts.append(f"months {month_from or 1}-{month_to or 12}")
    return " ".join(parts) or None


def build_provenance(
    filters: BaseModel | dict | None = None,
    metric_names: Iterable[str] = (),
    dimensions: Iterable[str] = (),
    period: str | None = None,
) -> Provenance:
    """Build provenance for one chart or one family of RAG insights.

    Dataset version and source come from settings; timestamps are aware UTC.
    """
    return Provenance(
        dataset_version=settings.dataset_version,
        source=settings.dataset_source,
        filters=normalize_filters(filters),
        metric_names=list(metric_names),
        dimensions=list(dimensions),
        period=period,
        generated_at=datetime.now(timezone.utc),
        app_version=app_version(),
    )
