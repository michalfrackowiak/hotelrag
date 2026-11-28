import logging
import random
import select
import threading
import time
from typing import Annotated, cast
from uuid import uuid4

import abuse
import pandas as pd
import psycopg2
from fastapi import APIRouter, Header, HTTPException
from sqlalchemy import create_engine

from config import settings
from schemas import ErrorResponse, GenerateDataResponse

router = APIRouter()
logger = logging.getLogger(__name__)


def _invalidate_analytics_cache() -> None:
    """Drop cached analytics after a data mutation (best effort)."""
    try:
        import cache

        cache.invalidate_on_data_change()
    except Exception:  # pragma: no cover - cache is optional at this boundary
        logger.debug("Analytics cache invalidation unavailable", exc_info=True)


# Stable, client-safe details for the development-only generator. They never
# include configured role names, secrets, or internal exception text.
_SYNTHETIC_DISABLED_DETAIL = "Synthetic data generation is disabled"
_MUTATION_DENIED_DETAIL = "Synthetic data generation requires an authorized role"

# Lifecycle state for the notification listener. The listener owns its own
# psycopg2 connection and is stopped explicitly during application shutdown.
_notification_stop_event = threading.Event()
_listener_thread = None
_LISTENER_POLL_TIMEOUT_SECONDS = 1
_LISTENER_JOIN_TIMEOUT_SECONDS = 5
# A transient poll/connection error must not kill the thread permanently: retry
# with exponentially growing, bounded delays until the stop event is set (F10).
_LISTENER_BACKOFF_BASE_SECONDS = 0.5
_LISTENER_BACKOFF_MAX_SECONDS = 30.0
# Indirection points let tests inject failures without touching the network.
_listener_select = select.select


class NotificationListenerState:
    """Thread-safe, observable lifecycle counters for the NOTIFY listener."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.status = "stopped"
        self.connected = False
        self.consecutive_failures = 0
        self.total_failures = 0
        self.reconnects = 0
        self.notifications = 0
        self.last_error: str | None = None
        self.started_at: float | None = None
        self.last_connected_at: float | None = None

    def started(self, now: float | None = None) -> None:
        with self._lock:
            self.status = "running"
            self.started_at = time.monotonic() if now is None else now
            self.last_error = None

    def connected_ok(self, now: float | None = None) -> None:
        with self._lock:
            first_connection = self.last_connected_at is None
            self.connected = True
            self.last_connected_at = time.monotonic() if now is None else now
            if not first_connection:
                self.reconnects += 1
        # The failure streak resets only after a poll succeeds, so repeated
        # failures across reconnects still grow the backoff.

    def failed(self, error: BaseException) -> None:
        with self._lock:
            self.connected = False
            self.consecutive_failures += 1
            self.total_failures += 1
            # Identifier/text only: never log secrets or raw credentials.
            self.last_error = f"{type(error).__name__}: {error}"

    def record_success(self, count: int = 0) -> None:
        """Record one successful poll and any payloads it flushed."""
        with self._lock:
            self.consecutive_failures = 0
            self.notifications += count

    def stopped(self) -> None:
        with self._lock:
            self.status = "stopped"
            self.connected = False

    def snapshot(self) -> dict[str, object]:
        """Return a stable copy suitable for health checks or metrics."""
        with self._lock:
            return {
                "status": self.status,
                "connected": self.connected,
                "consecutive_failures": self.consecutive_failures,
                "total_failures": self.total_failures,
                "reconnects": self.reconnects,
                "notifications": self.notifications,
                "last_error": self.last_error,
                "started_at": self.started_at,
                "last_connected_at": self.last_connected_at,
            }


notification_listener_state = NotificationListenerState()


def get_notification_listener_state() -> dict[str, object]:
    """Expose listener health/reconnect counters without importing ``main``."""
    return notification_listener_state.snapshot()


def _listener_backoff_seconds(consecutive_failures: int) -> float:
    """Exponential backoff with a hard ceiling; first failure waits one base."""
    exponent = min(max(consecutive_failures - 1, 0), 10)
    return min(_LISTENER_BACKOFF_BASE_SECONDS * (2**exponent), _LISTENER_BACKOFF_MAX_SECONDS)


def _listener_sleep(seconds: float) -> bool:
    """Wait through a backoff; return False when shutdown was requested."""
    return not _notification_stop_event.wait(seconds)


def _connect_notification_listener(listener_id: str):
    """Open an AUTOCOMMIT connection and register ``LISTEN new_data``."""
    conn = psycopg2.connect(
        dbname=settings.database_name,
        user=settings.database_user,
        password=settings.database_password,
        host=settings.database_host,
        port=settings.database_port,
    )
    conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
    cur = conn.cursor()
    cur.execute("LISTEN new_data;")
    logger.info(
        "Listening for new data notifications on channel 'new_data' [correlation_id=%s]",
        listener_id,
    )
    return conn, cur


def _close_listener_connection(conn, cur, listener_id: str) -> None:
    """Best-effort release of a listener cursor and connection."""
    if cur is not None:
        try:
            cur.close()
        except Exception as exc:
            logger.error(
                "Failed to close notification listener cursor [correlation_id=%s]: %s",
                listener_id,
                exc,
            )
    if conn is not None:
        try:
            conn.close()
        except Exception as exc:
            logger.error(
                "Failed to close notification listener connection [correlation_id=%s]: %s",
                listener_id,
                exc,
            )


class NotificationDebouncer:
    """Thread-safe collector that flushes payloads once after a quiet period.

    The listener adds payloads as they arrive and polls ``flush_due`` on each
    pass. Timestamps use ``time.monotonic`` so clock adjustments cannot change
    the window; an explicit ``now`` keeps the behavior testable.
    """

    def __init__(self, debounce_seconds: float | None = None) -> None:
        self._debounce_seconds = (
            settings.rag_rebuild_debounce_seconds if debounce_seconds is None else debounce_seconds
        )
        self._condition = threading.Condition()
        self._payloads: list[str] = []
        self._last_arrival: float | None = None

    def add(self, payload: str, now: float | None = None) -> None:
        """Record one notification and restart the quiet-period timer."""
        with self._condition:
            self._payloads.append(payload)
            self._last_arrival = time.monotonic() if now is None else now
            self._condition.notify_all()

    def seconds_until_flush(self, now: float | None = None) -> float | None:
        """Seconds left in the quiet period, or None when nothing is pending."""
        now = time.monotonic() if now is None else now
        with self._condition:
            if not self._payloads or self._last_arrival is None:
                return None
            return max(0.0, self._last_arrival + self._debounce_seconds - now)

    def flush_due(self, now: float | None = None) -> list[str] | None:
        """Return all collected payloads once the quiet period has elapsed."""
        now = time.monotonic() if now is None else now
        with self._condition:
            if not self._payloads or self._last_arrival is None:
                return None
            if now - self._last_arrival < self._debounce_seconds:
                return None
            payloads = self._payloads
            self._payloads = []
            self._last_arrival = None
            return payloads

    def flush_pending(self) -> list[str] | None:
        """Drain pending payloads on shutdown, regardless of the quiet period."""
        with self._condition:
            if not self._payloads:
                return None
            payloads = self._payloads
            self._payloads = []
            self._last_arrival = None
            return payloads


def _poll_notifications_once(conn, debouncer: NotificationDebouncer) -> list[str] | None:
    """Poll once, coalesce payloads and flush a due batch."""
    # Poll briefly so shutdown does not wait for a notification. Once a batch
    # is pending, wake in time to flush at the quiet-period end.
    due_in = debouncer.seconds_until_flush()
    timeout: float = _LISTENER_POLL_TIMEOUT_SECONDS
    if due_in is not None:
        timeout = min(timeout, due_in)
    if _listener_select([conn], [], [], timeout) != ([], [], []):
        conn.poll()
        while conn.notifies:
            notify = conn.notifies.pop(0)
            notification_id = uuid4().hex
            logger.info(
                "Received notification [correlation_id=%s]: %s",
                notification_id,
                notify.payload,
            )
            debouncer.add(notify.payload)
    return debouncer.flush_due()


def apply_notification_batch(payloads: list[str]) -> None:
    """Trigger exactly one insight update for a coalesced NOTIFY batch."""
    from rag import update_insights  # lazy import keeps the startup order intact

    batch_id = uuid4().hex
    _invalidate_analytics_cache()
    try:
        if settings.rag_incremental_updates:
            update_insights(changed_payloads=payloads)
        else:
            update_insights()  # a single full rebuild
    except Exception:
        # A failed background rebuild must not kill the listener, but it must
        # be logged rather than silently ignored.
        logger.exception(
            "Background insight rebuild failed for %d notification(s) [correlation_id=%s]",
            len(payloads),
            batch_id,
        )


# Shared engine built from environment-based settings
DATABASE_URL = settings.database_url
engine = create_engine(
    DATABASE_URL,
    # libpq requires an integer number of seconds in the conninfo string.
    connect_args={"connect_timeout": int(settings.database_connect_timeout_seconds)},
)


@router.post(
    "/generate-data",
    response_model=GenerateDataResponse,
    responses={403: {"model": ErrorResponse}, 500: {"model": ErrorResponse}},
)
async def generate_synthetic_record(
    x_user_role: Annotated[str | None, Header()] = None,
) -> dict:
    """Insert one random booking row for LOCAL DEVELOPMENT ONLY.

    This is a demo-data convenience, not an ingestion path. It is disabled by
    default (``SYNTHETIC_DATA_ENABLED``) and, when enabled, denies any caller
    without the provisional ``X-User-Role`` gate. Production booking ingestion
    must use the Alembic migrations for schema and the seeded CSV / import path
    (``backend/seed.py``) for validated rows. The path stays ``/generate-data``
    for backwards compatibility.
    """
    if not settings.synthetic_data_enabled:
        raise HTTPException(status_code=403, detail=_SYNTHETIC_DISABLED_DETAIL)

    # Deny by default: no header, an empty header, or any non-matching role is
    # rejected. casefold() gives a case-insensitive *exact* match without
    # echoing the configured value (which could be sensitive).
    provided_role = (x_user_role or "").casefold()
    required_role = settings.mutation_required_role.casefold()
    if not provided_role or provided_role != required_role:
        raise HTTPException(status_code=403, detail=_MUTATION_DENIED_DETAIL)

    hotels = ["Resort Hotel", "City Hotel"]
    new_record = {
        "hotel": random.choice(hotels),
        "is_canceled": random.choice([0, 1]),
        "lead_time": random.randint(1, 200),
        "arrival_date_year": random.choice([2015, 2016, 2017]),
        "arrival_date_month": random.choice(
            [
                "January",
                "February",
                "March",
                "April",
                "May",
                "June",
                "July",
                "August",
                "September",
                "October",
                "November",
                "December",
            ]
        ),
        "adr": round(random.uniform(50, 300), 2),
        "stays_in_week_nights": random.randint(0, 10),
        "stays_in_weekend_nights": random.randint(0, 5),
        "country": random.choice(["PRT", "GBR", "USA", "FRA", "ESP"]),
    }
    # Cast the known numeric cells rather than precomputing them: the dict
    # literal's evaluation order determines the generated row's random values.
    adr = cast(float, new_record["adr"])
    week_nights = cast(int, new_record["stays_in_week_nights"])
    weekend_nights = cast(int, new_record["stays_in_weekend_nights"])
    new_record["revenue"] = adr * (week_nights + weekend_nights)
    pd.DataFrame([new_record]).to_sql("hotel_bookings", con=engine, if_exists="append", index=False)
    logger.info(f"Inserted new record: {new_record}")
    _invalidate_analytics_cache()
    # Only the allowlisted action and a caller hash are audited; the generated
    # row (and the header-based role gate) never enter an audit line.
    abuse.audit_action("synthetic_generate", caller=None)
    return {"message": "New data record generated successfully."}


def listen_to_notifications() -> None:
    """Keep polling NOTIFY, reconnecting with bounded backoff after errors.

    Each connection/poll/flush attempt has its own error boundary: a transient
    failure closes the connection, waits (interruptibly) and starts a new
    iteration instead of terminating the listener thread (F10). Lifecycle
    counters are visible through :func:`get_notification_listener_state`.
    """
    conn = None
    cur = None
    # Listener work runs outside a request, so its logs carry their own ids.
    listener_id = uuid4().hex
    state = notification_listener_state
    debouncer = NotificationDebouncer()
    state.started()
    try:
        while not _notification_stop_event.is_set():
            if conn is None:
                try:
                    conn, cur = _connect_notification_listener(listener_id)
                    state.connected_ok()
                except Exception as exc:
                    state.failed(exc)
                    logger.error(
                        "Notification listener connect error [correlation_id=%s]: %s",
                        listener_id,
                        exc,
                    )
                    if not _listener_sleep(_listener_backoff_seconds(state.consecutive_failures)):
                        break
                    continue

            try:
                payloads = _poll_notifications_once(conn, debouncer)
                state.record_success(len(payloads) if payloads else 0)
                if payloads is not None:
                    apply_notification_batch(payloads)
            except Exception as exc:
                state.failed(exc)
                logger.error(
                    "Notification listener poll error [correlation_id=%s]: %s",
                    listener_id,
                    exc,
                )
                _close_listener_connection(conn, cur, listener_id)
                conn, cur = None, None
                if not _listener_sleep(_listener_backoff_seconds(state.consecutive_failures)):
                    break
    finally:
        # Best-effort flush of a final partial batch on clean shutdown.
        try:
            pending = debouncer.flush_pending()
            if pending is not None:
                apply_notification_batch(pending)
        except Exception as exc:
            logger.error(
                "Notification listener shutdown flush failed [correlation_id=%s]: %s",
                listener_id,
                exc,
            )
        _close_listener_connection(conn, cur, listener_id)
        state.stopped()
        logger.info("Notification listener stopped [correlation_id=%s].", listener_id)


def start_notification_listener():
    global _listener_thread
    start_id = uuid4().hex
    if _listener_thread is not None and _listener_thread.is_alive():
        logger.info(
            "Notification listener thread already running [correlation_id=%s].",
            start_id,
        )
        return
    _notification_stop_event.clear()
    _listener_thread = threading.Thread(target=listen_to_notifications, daemon=True)
    _listener_thread.start()
    logger.info("Notification listener thread started [correlation_id=%s].", start_id)


def stop_notification_listener():
    """Signal the listener to stop and wait briefly for its thread to exit."""
    global _listener_thread
    stop_id = uuid4().hex
    _notification_stop_event.set()
    thread = _listener_thread
    if thread is None:
        logger.info("Notification listener was not started [correlation_id=%s].", stop_id)
        return
    thread.join(timeout=_LISTENER_JOIN_TIMEOUT_SECONDS)
    if thread.is_alive():
        logger.warning(
            "Notification listener thread did not stop before the join timeout "
            "[correlation_id=%s].",
            stop_id,
        )
    else:
        _listener_thread = None
        logger.info("Notification listener thread stopped [correlation_id=%s].", stop_id)
