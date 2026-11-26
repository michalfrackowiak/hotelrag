"""Unit and endpoint tests for the filter/tenant-aware analytics cache.

Every test replaces the process-wide cache instance in an autouse fixture, so
no entry or counter leaks between cases. Database reads are redirected to the
shared golden fixtures by ``tests/conftest.py``; no network, PostgreSQL, Ollama
or custom pytest marker is involved.
"""

import asyncio
import json
from datetime import datetime, timezone

import pandas as pd
import pytest
from fastapi import HTTPException

import analytics
import cache
import schemas
from config import settings

_KEYWORDS = {
    "api_version": settings.api_prefix,
    "dataset_version": settings.dataset_version,
}


@pytest.fixture(autouse=True)
def isolated_cache():
    """Give each test a fresh process-wide cache, before and after the case."""
    cache.configure()
    yield
    cache.configure()


def _key(filters=None, scope=None) -> str:
    return cache.build_key(filters, scope=scope, **_KEYWORDS)[0]


def _count_reads(monkeypatch: pytest.MonkeyPatch) -> list:
    """Wrap the repository read used by analytics and record each call."""
    calls: list = []
    original = analytics.repository.fetch_filtered_bookings

    def counted(filters=None, columns=None):
        calls.append(filters)
        return original(filters, columns)

    monkeypatch.setattr(analytics.repository, "fetch_filtered_bookings", counted)
    return calls


def _all_filters() -> schemas.AnalyticsFilters:
    return schemas.AnalyticsFilters(
        hotel="City Hotel",
        country="PT",
        market_segment="Direct",
        arrival_date_year=2015,
        is_canceled=0,
        month_from=3,
        month_to=8,
        arrival_date_from="2015-03-01",
        arrival_date_to="2015-08-31",
        dataset_version="v1",
    )


def test_keys_include_every_filter_field_and_are_canonical() -> None:
    base = _all_filters()
    base_key = cache.build_key(base, scope="alice", **_KEYWORDS)[0]
    assert base_key == cache.build_key(base.model_dump(), scope="alice", **_KEYWORDS)[0]
    assert cache.build_key(None, **_KEYWORDS)[0] == cache.build_key({}, **_KEYWORDS)[0]
    assert cache.build_key(schemas.AnalyticsFilters(), **_KEYWORDS)[0] == _key()

    # Every field contributes to the key, including equality/range/date fields
    # and the dataset-version filter.
    changes = {
        "hotel": "Resort Hotel",
        "country": "ES",
        "market_segment": "Corporate",
        "arrival_date_year": 2016,
        "is_canceled": 1,
        "month_from": 4,
        "month_to": 9,
        "arrival_date_from": "2015-04-01",
        "arrival_date_to": "2015-09-30",
        "dataset_version": "v2",
    }
    for field, replacement in changes.items():
        values = base.model_dump()
        values[field] = replacement
        changed = schemas.AnalyticsFilters(**values)
        assert cache.build_key(changed, scope="alice", **_KEYWORDS)[0] != base_key, field


def test_keys_include_api_version_dataset_version_and_owner_scope() -> None:
    filters = schemas.AnalyticsFilters(hotel="City Hotel")
    baseline = cache.build_key(filters, scope="alice", **_KEYWORDS)[0]

    assert cache.build_key(filters, scope="bob", **_KEYWORDS)[0] != baseline
    assert cache.build_key(filters, scope=None, **_KEYWORDS)[0] != baseline
    assert cache.build_key(filters, scope="  ", **_KEYWORDS)[1] == "anonymous"
    assert cache.build_key(filters, scope="alice", api_version="/api/v2",
                           dataset_version="dev")[0] != baseline
    assert cache.build_key(filters, scope="alice", api_version="/api/v1",
                           dataset_version="v9")[0] != baseline

    key, scope = cache.build_key(filters, scope="  alice  ", **_KEYWORDS)
    assert scope == "alice"
    assert key.startswith("analytics:")
    assert "alice" not in key and "City Hotel" not in key


def test_endpoint_hit_skips_repository_read_and_refreshes_provenance(
    patch_read_sql, golden_df: pd.DataFrame, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_read_sql(golden_df)
    calls = _count_reads(monkeypatch)

    first = asyncio.run(analytics.generate_analytics())
    assert len(calls) == 1

    stamp = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(analytics, "_utcnow", lambda: stamp)
    second = asyncio.run(analytics.generate_analytics())

    assert len(calls) == 1  # no second repository read on a hit
    assert set(second) == set(first)
    assert second["kpi_summary"] == first["kpi_summary"]
    assert json.loads(second["revenue_trend"])["data"] == json.loads(
        first["revenue_trend"]
    )["data"]
    assert json.loads(second["revenue_trend"])["layout"]["meta"][
        "generated_at"
    ] == stamp.isoformat()
    assert cache.stats()["hits"] == 1
    assert cache.stats()["misses"] == 1
    assert cache.stats()["sets"] == 1


def test_tenant_scopes_do_not_share_cached_results(
    patch_read_sql, golden_df: pd.DataFrame, empty_df: pd.DataFrame,
    monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _count_reads(monkeypatch)
    patch_read_sql(golden_df)
    alice = asyncio.run(analytics.generate_analytics(user_id="alice"))
    assert alice["kpi_summary"]["bookings"] > 0

    # Bob sees a different data slice and must trigger his own read, not
    # receive Alice's charts from the shared anonymous entry.
    patch_read_sql(empty_df)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(analytics.generate_analytics(user_id="bob"))
    assert exc_info.value.status_code == 404
    assert len(calls) == 2

    # Bob's empty read only evicts Bob's key; Alice's entry is still valid.
    alice_again = asyncio.run(analytics.generate_analytics(user_id="alice"))
    assert alice_again["kpi_summary"] == alice["kpi_summary"]
    assert len(calls) == 2


def test_ttl_expires_with_monkeypatched_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(cache, "_now", lambda: now[0])
    cache.configure(ttl_seconds=5)

    key, scope = cache.build_key(schemas.AnalyticsFilters(hotel="City Hotel"))
    cache.set(key, {"payload": "one"}, scope)
    assert cache.get(key) == {"payload": "one"}

    now[0] = 4.999
    assert cache.get(key) == {"payload": "one"}
    now[0] = 5.0
    assert cache.get(key) is cache.MISS
    assert cache.stats()["expirations"] == 1
    assert cache.stats()["misses"] == 1


def test_lru_evicts_least_recently_used_entry() -> None:
    bounded = cache.AnalyticsCache(ttl_seconds=60, max_entries=2)
    keys = [cache.build_key({"hotel": name})[0] for name in ("a", "b", "c")]

    bounded.set(keys[0], "a", "alice")
    bounded.set(keys[1], "b", "alice")
    assert bounded.get(keys[0]) == "a"  # key[1] is now the LRU entry
    bounded.set(keys[2], "c", "alice")

    assert bounded.get(keys[1]) is cache.MISS
    assert bounded.get(keys[0]) == "a"
    assert bounded.get(keys[2]) == "c"
    assert bounded.stats()["evictions"] == 1


def test_invalidation_is_scope_aware_and_data_change_clears_all() -> None:
    keys = {}
    for scope in ("alice", "bob"):
        key, normalized = cache.build_key({"hotel": "City Hotel"}, scope=scope)
        cache.set(key, scope, normalized)
        keys[scope] = key

    assert cache.invalidate("alice") == 1
    assert cache.get(keys["alice"]) is cache.MISS
    assert cache.get(keys["bob"]) == "bob"
    assert cache.invalidate_on_data_change() == 1
    assert cache.get(keys["bob"]) is cache.MISS
    assert cache.stats()["invalidations"] == 2


def test_counters_track_hits_misses_sets_and_can_reset() -> None:
    key, scope = cache.build_key()
    assert cache.get(key) is cache.MISS
    cache.set(key, {"ok": True}, scope)
    assert cache.get(key) == {"ok": True}

    stats = cache.stats()
    assert stats["misses"] >= 1
    assert stats["hits"] == 1
    assert stats["sets"] == 1
    assert stats["entries"] == 1

    cache.reset_stats()
    assert cache.stats()["hits"] == 0
    assert cache.stats()["entries"] == 1  # resetting counters keeps entries


def test_empty_and_error_paths_are_never_cached_and_evict_stale_entries(
    patch_read_sql, golden_df: pd.DataFrame, empty_df: pd.DataFrame,
    monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    patch_read_sql(golden_df)
    asyncio.run(analytics.generate_analytics())
    assert cache.get(key) is not cache.MISS

    # Simulate a data change: the mutation path invalidates cached analytics.
    cache.invalidate()
    patch_read_sql(empty_df)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(analytics.generate_analytics())
    assert exc_info.value.status_code == 404
    assert cache.get(key) is cache.MISS  # stale entry removed on empty read
    assert cache.stats()["sets"] == 1

    def explode(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(analytics.repository, "fetch_filtered_bookings", explode)
    with pytest.raises(RuntimeError):
        asyncio.run(analytics.generate_analytics())
    assert cache.get(key) is cache.MISS
    assert cache.stats()["sets"] == 1  # no error response was stored


def test_cache_disabled_path_reads_every_time(
    patch_read_sql, golden_df: pd.DataFrame, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_read_sql(golden_df)
    calls = _count_reads(monkeypatch)
    monkeypatch.setattr(analytics.settings, "analytics_cache_enabled", False)

    first = asyncio.run(analytics.generate_analytics())
    second = asyncio.run(analytics.generate_analytics())

    assert len(calls) == 2
    assert first["kpi_summary"] == second["kpi_summary"]
    assert cache.stats()["sets"] == 0
    assert cache.stats()["hits"] == 0
