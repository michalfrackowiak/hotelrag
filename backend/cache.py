"""Bounded, thread-safe TTL cache for final analytical responses.

This module is deliberately stdlib-only: it holds no database, framework,
Pandas or network dependency and can be unit tested in isolation. It stores
**only** the finished ``/analytics`` payload (seven Plotly chart JSON strings
plus ``kpi_summary``), never raw repository rows.

Safety rules:
- A cache key includes the API version prefix, dataset version, a canonical
  representation of *every* ``AnalyticsFilters`` field and an owner/tenant
  scope derived from ``X-User-ID`` (``anonymous`` when absent). Different
  filters, tenants or API versions can never share an entry.
- Authorization decisions, feedback, chat sessions, chat histories and
  ``/ask`` answers are **never** cached here. A cached chart is data, not a
  permission; no authorization result is stored or reused.
- Identity is PROVISIONAL until verified identity exists (D1). ADR-0002's matrix
  is approved but enforcement is opt-in/off, and ADR-0003 decided single-tenant
  v1. See docs/CACHING.md for the tenant caveat; invalidation hooks are wired.
"""

import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_TTL_SECONDS = 300
DEFAULT_MAX_ENTRIES = 128
DEFAULT_SCOPE = "anonymous"
MAX_SCOPE_LENGTH = 128

# Every AnalyticsFilters field, listed explicitly so an omitted field and an
# explicit ``None`` canonicalize identically and a newly added field cannot
# silently disappear from the key without updating this tuple.
_FILTER_FIELDS: tuple[str, ...] = (
    "hotel",
    "country",
    "market_segment",
    "arrival_date_year",
    "is_canceled",
    "month_from",
    "month_to",
    "arrival_date_from",
    "arrival_date_to",
    "dataset_version",
)


class _Miss:
    """Sentinel distinguishing a miss from a legitimately cached ``None``."""

    def __repr__(self) -> str:
        return "MISS"


MISS = _Miss()


def _now() -> float:
    """Monotonic clock: wall-clock adjustments cannot extend a TTL."""
    return time.monotonic()


def normalize_scope(scope: str | None) -> str:
    """Normalize the provisional owner/tenant scope to a bounded string.

    Mirrors ``views.owner_from_header``: blank and missing headers become
    ``"anonymous"``. The 128-character cap matches FastAPI's header limit.
    """
    # Direct endpoint-function calls (unit tests) bypass FastAPI DI, so the
    # header can be a fastapi.params.Header object rather than a plain string.
    text = (scope if isinstance(scope, str) else "").strip()
    return text[:MAX_SCOPE_LENGTH] or DEFAULT_SCOPE


def canonical_filters(filters: Any = None) -> dict[str, Any]:
    """Return a JSON-ready dict containing every known filter field.

    Pydantic models are duck-typed through ``model_dump`` so this module stays
    stdlib-only. Unknown keys are preserved for forward compatibility; missing
    fields are filled with ``None`` so a model and an equivalent partial dict
    produce the same key.
    """
    if filters is None:
        values: dict[str, Any] = {}
    elif hasattr(filters, "model_dump"):
        dumped = filters.model_dump()
        if not isinstance(dumped, dict):
            raise TypeError("filters.model_dump() must return a mapping")
        values = dict(dumped)
    elif isinstance(filters, Mapping):
        values = dict(filters)
    else:
        raise TypeError("filters must be a model, a mapping, or None")
    canonical: dict[str, Any] = {name: values.get(name) for name in _FILTER_FIELDS}
    for name, value in values.items():
        if name not in canonical:
            canonical[name] = value
    return canonical


def build_key(
    filters: Any = None,
    *,
    api_version: str = "",
    dataset_version: str = "",
    scope: str | None = None,
) -> tuple[str, str]:
    """Return ``(opaque_key, normalized_scope)`` for one analytical request.

    The pre-image is canonical JSON (sorted keys, compact separators), so field
    order and model-vs-dict representation cannot change the digest. The hash
    keeps potentially sensitive filter values and user ids out of log lines
    while the returned scope is used only for targeted invalidation.
    """
    owner = normalize_scope(scope)
    preimage = json.dumps(
        {
            "api_version": api_version,
            "dataset_version": dataset_version,
            "scope": owner,
            "filters": canonical_filters(filters),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.sha256(preimage.encode("utf-8")).hexdigest()
    return f"analytics:{digest}", owner


@dataclass
class _Entry:
    """One cached value, its expiry instant and its owner scope."""

    value: Any
    expires_at: float
    scope: str


class AnalyticsCache:
    """LRU-bounded TTL cache guarded by a re-entrant lock.

    ``clock`` is injectable for deterministic TTL tests; by default the
    module-level :func:`_now` is resolved at construction time so monkeypatching
    it before ``configure()`` works as expected.
    """

    def __init__(
        self,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be greater than 0")
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._ttl = float(ttl_seconds)
        self._max_entries = int(max_entries)
        self._clock = clock if clock is not None else _now
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0
        self._expirations = 0
        self._evictions = 0
        self._sets = 0
        self._invalidations = 0

    def get(self, key: str) -> Any:
        """Return the value for ``key`` or :data:`MISS`, counting the outcome."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return MISS
            if entry.expires_at <= self._clock():
                del self._entries[key]
                self._expirations += 1
                self._misses += 1
                return MISS
            self._entries.move_to_end(key)  # LRU: a hit is recent use
            self._hits += 1
            return entry.value

    def set(self, key: str, value: Any, scope: str | None = None) -> None:
        """Store ``value`` under ``key``; evict the LRU entry when over budget."""
        with self._lock:
            self._entries[key] = _Entry(
                value=value,
                expires_at=self._clock() + self._ttl,
                scope=normalize_scope(scope),
            )
            self._entries.move_to_end(key)
            self._sets += 1
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
                self._evictions += 1

    def delete(self, key: str) -> bool:
        """Drop one entry; used when a fresh read yields no data or fails."""
        with self._lock:
            if key not in self._entries:
                return False
            del self._entries[key]
            return True

    def invalidate(self, scope: str | None = None) -> int:
        """Drop every entry (``scope=None``) or only one owner's entries.

        Returns the number of removed entries so callers can log or observe
        invalidation without exposing the entries themselves.
        """
        with self._lock:
            if scope is None:
                removed = len(self._entries)
                self._entries.clear()
            else:
                owner = normalize_scope(scope)
                keys = [key for key, entry in self._entries.items() if entry.scope == owner]
                for key in keys:
                    del self._entries[key]
                removed = len(keys)
            self._invalidations += removed
            return removed

    def invalidate_on_data_change(self) -> int:
        """Clear the whole cache after a dataset import, rollback or delete.

        Data changes are not attributable to one user's scope, so every scope
        is dropped. Intended to be called after the underlying write commits
        (or after a rollback that restores earlier data).
        """
        return self.invalidate()

    def stats(self) -> dict[str, int]:
        """Return hit/miss/eviction counters for observability."""
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "expirations": self._expirations,
                "evictions": self._evictions,
                "sets": self._sets,
                "invalidations": self._invalidations,
                "entries": len(self._entries),
            }

    def reset_stats(self) -> None:
        """Zero the counters without touching cached entries."""
        with self._lock:
            self._hits = 0
            self._misses = 0
            self._expirations = 0
            self._evictions = 0
            self._sets = 0
            self._invalidations = 0


# --- Process-wide cache used by the analytics route -------------------------
# analytics.py calls configure() once at import with validated settings. Keeping
# the route on these module-level functions means tests can replace the instance
# (and therefore its counters) without rebinding anything in analytics.py.

_instance: AnalyticsCache | None = None
_instance_lock = threading.Lock()


def configure(
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    max_entries: int = DEFAULT_MAX_ENTRIES,
) -> AnalyticsCache:
    """Replace the process-wide instance; returns it for direct unit tests."""
    global _instance
    with _instance_lock:
        _instance = AnalyticsCache(ttl_seconds=ttl_seconds, max_entries=max_entries)
    return _instance


def default_cache() -> AnalyticsCache:
    """Return the process-wide instance, creating it with defaults on first use."""
    if _instance is None:
        return configure()
    return _instance


def get(key: str) -> Any:
    return default_cache().get(key)


def set(key: str, value: Any, scope: str | None = None) -> None:
    default_cache().set(key, value, scope)


def delete(key: str) -> bool:
    return default_cache().delete(key)


def invalidate(scope: str | None = None) -> int:
    """Clear all entries, or only entries belonging to one owner/tenant."""
    return default_cache().invalidate(scope)


def invalidate_on_data_change() -> int:
    """Hook for imports, rollbacks and data mutations: clear every scope."""
    return default_cache().invalidate_on_data_change()


def stats() -> dict[str, int]:
    return default_cache().stats()


def reset_stats() -> None:
    default_cache().reset_stats()
