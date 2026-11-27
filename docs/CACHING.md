# Analytics result caching

Phase 4 P1 adds a small, in-process cache for **final analytical responses**.
It is implemented in `backend/cache.py` (standard library only) and wired into
`POST /api/v1/analytics` in `backend/analytics.py`. The cache holds the seven
Plotly chart JSON strings plus `kpi_summary` — the same object the route returns
— and never holds raw booking rows.

## Key composition

`cache.build_key()` hashes canonical JSON containing:

| Component | Source |
|---|---|
| API version prefix | `settings.api_prefix` (default `/api/v1`) |
| Dataset version | `settings.dataset_version` (default `dev`) |
| Canonical filters | **every** `AnalyticsFilters` field, including unset (`null`) fields, sorted by name; values are normalized by the Pydantic model before the key is built |
| Owner / tenant scope | `X-User-ID` header, trimmed, defaulting to `anonymous`; capped at 128 characters, matching the header limit |

The digest is opaque, so filter values and user ids never appear in logs.
Consequences:

- Two different filter sets (including a `dataset_version` filter) never share
  an entry. Adding a filter field requires updating `_FILTER_FIELDS` in
  `backend/cache.py`.
- Two different `X-User-ID` values never share an entry. A body-less request
  and a request with `{"filters": {}}` canonicalize to the same filter set and
  intentionally share an entry for the same caller.
- Changing `API_PREFIX` or `DATASET_VERSION` requires a restart; the old keys
  remain unreachable and expire naturally.

## TTL and bounds

- `ANALYTICS_CACHE_ENABLED=true` by default. When false, every request reads the
  repository and the cache is untouched.
- `ANALYTICS_CACHE_TTL_SECONDS=300` (range 1–86400). Expiry uses a monotonic
  clock, so wall-clock changes cannot extend an entry's life; expired entries
  are removed lazily on access.
- `ANALYTICS_CACHE_MAX_ENTRIES=128` (range 1–100000). The cache is an LRU: a hit
  refreshes recency, and the least-recently-used entry is evicted on overflow.
- All operations are guarded by a re-entrant lock. The cache is per process and
  is cleared on restart; multiple workers each keep their own copy.

`cache.stats()` exposes `hits`, `misses`, `expirations`, `evictions`, `sets`,
`invalidations` and the current `entries` count for observability. These
counters are process-local and can be reset with `reset_stats()`.

## Provenance

Charts carry a `generated_at` timestamp in `layout.meta`. On a cache hit the
response is copied and that timestamp is re-stamped with the current UTC time;
data traces, filters, metric names and dimensions are unchanged. Each response
therefore reports when *it* was served, while the numbers still come from the
cached snapshot.

404s and exceptions are never cached. When a fresh read returns no rows or
raises, the entry for that exact key is evicted first, so a later successful
read repopulates it instead of leaving a stale snapshot behind.

## Invalidation

- `cache.invalidate(scope=None)` clears every entry, or only entries belonging
  to one normalized owner/tenant scope when a scope is supplied.
- `cache.invalidate_on_data_change()` clears **all** scopes. Data changes cannot
  be attributed to one caller, so a global clear is the safe default.
- Call it after any write that changes analytical results: CSV import commit,
  import rollback, generated-data inserts, row deletes, and migrations that
  change booking rows. Rollbacks must invalidate too, because they restore an
  earlier dataset.

### Hooks the parent must wire

The following files are owned by other workers, so this task deliberately does
not edit them. Import `cache` (from the backend path) and call
`cache.invalidate_on_data_change()` after the write commits, or after the
rollback completes:

- `backend/main.py` — after successful `POST /generate-data` and after the
  import endpoints (including rollback paths).
- `backend/imports.py` / `backend/seed.py` — after a committed import or a
  rollback, for both CLI and HTTP imports.
- The notification/listener path that rebuilds insights after booking writes —
  once per flushed batch, not per notification.

Until these hooks are wired, cached analytics can be up to
`ANALYTICS_CACHE_TTL_SECONDS` stale after a mutation. Explicit tenant-scoped
invalidation (`cache.invalidate(user_id)`) is available for administrative
actions that only affect one caller's visible slice.

Tests that replace the data source (for example by monkeypatching
`analytics.pd.read_sql` with different frames) must clear the process-wide
cache between cases; otherwise a later case can observe an earlier case's
snapshot. The exact hook for `tests/conftest.py` (owned by the parent) is:

```python
import cache  # backend/ is on sys.path


@pytest.fixture(autouse=True)
def clear_analytics_cache():
    cache.configure()  # fresh bounded instance with clean counters
    yield
    cache.configure()
```

`tests/test_analytics_cache.py` already applies this pattern locally so it is
hermetic on its own.

## Tenant isolation caveat

The scope is derived from the **provisional, client-supplied `X-User-ID`
header**, exactly as saved views do, and defaults to `anonymous`. This is *not
authentication* and *not* verified tenancy: it only prevents accidental
cross-scope reuse. ADR-0002's role matrix is approved but enforcement is opt-in
and off by default until verified identity (D1); ADR-0003 decided single-tenant
v1. When verified identity lands, replace the header with validated claims and
keep the scoped-key and deny-by-default invalidation behavior.
No authorization decision, role check, feedback record, chat session or `/ask`
answer is ever stored in this cache.

## Disabling or operating the cache

Set `ANALYTICS_CACHE_ENABLED=false` in `.env` and restart the backend. This is
the immediate mitigation for suspected stale data or an isolation incident;
combined with `cache.invalidate_on_data_change()`, it also supports a clean
rollback. See `.env.example` for all three settings and
`tests/test_analytics_cache.py` for the isolation, expiry, eviction and
observability checks.
