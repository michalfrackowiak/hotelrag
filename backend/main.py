import logging
import math
import re
from collections.abc import Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

import abuse
import authorization
import cache
import identity
import observability
import route_guards
from chat_sources import router as chat_sources_router
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Request,
)
from fastapi import (
    HTTPException as FastAPIHTTPException,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from identity import IdentityContext, current_identity
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import comparisons
import repository
from analytics import router as analytics_router
from config import settings
from data_gen import engine, start_notification_listener, stop_notification_listener
from data_gen import router as data_gen_router
from export import router as export_router
from feedback import router as feedback_router
from filters import apply_filters
from health import router as health_router
from imports import router as imports_router
from rag import reset_state
from rag import router as rag_router
from schemas import ComparisonRequest, ComparisonResponse, ErrorResponse
from sessions import router as sessions_router
from views import router as views_router

# Correlation id for the request being handled. An empty value means we are
# outside a request (startup, shutdown, or the background listener).
request_id_var: ContextVar[str] = ContextVar("request_id", default="")

# Verified subject for the active request (None in provisional/auth-off mode).
# abuse.key helpers prefer it over the spoofable X-User-ID header so rotating
# the header cannot reset a rate-limit or token-quota budget.
verified_subject_var: ContextVar[str | None] = ContextVar("verified_subject", default=None)

# Per-request cache of verified token results. The pre-guard limiter and the
# endpoint's identity dependency both need the same verification; without a
# cache the verifier would run twice per request.
_verified_identity_cache: ContextVar[dict[str, IdentityContext | BaseException] | None] = (
    ContextVar("verified_identity_cache", default=None)
)

# Audit events read the same contextvar through a provider, so abuse.py does not
# need to import main (and feature modules can import abuse.py directly).
abuse.set_request_id_provider(lambda: request_id_var.get())


class RequestIdFilter(logging.Filter):
    """Attach the active request id (or '-') to every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Preserve an id supplied explicitly (e.g. via `extra` from a handler
        # that runs after the middleware context was reset).
        if not hasattr(record, "request_id"):
            record.request_id = request_id_var.get() or "-"
        return True


_LOG_FORMAT = "%(asctime)s %(levelname)s [request_id=%(request_id)s] %(name)s: %(message)s"

# Configure logging once and attach the filter to existing handlers as well, so
# the id is present even when an ASGI server configured logging before this module.
logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format=_LOG_FORMAT,
)
for _handler in logging.getLogger().handlers:
    if not any(isinstance(_filter, RequestIdFilter) for _filter in _handler.filters):
        _handler.addFilter(RequestIdFilter())
    if _handler.formatter is None or "request_id" not in getattr(_handler.formatter, "_fmt", ""):
        _handler.setFormatter(logging.Formatter(_LOG_FORMAT))

logger = logging.getLogger(__name__)

# Structured JSON logs replace the plain-text formatter on the existing
# handlers. The request-id filter above still runs first, so every line carries
# the id even when the formatter is rendered outside a request context.
if settings.observability_log_json:
    observability.attach_json_formatter()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize services on startup and release them on shutdown."""
    startup_id = uuid4().hex
    try:
        logger.info("Starting initialization sequence [correlation_id=%s]...", startup_id)
        # 1. Initialize RAG components when enabled. Failures still abort
        #    startup in this mode, so RAG can never look ready when it is broken.
        if settings.rag_enabled:
            from rag import ensure_index_ready

            ensure_index_ready()

            # The listener exists only to rebuild RAG insights, so it is not
            # started in analytics-only mode.
            start_notification_listener()
        else:
            logger.info(
                "RAG disabled (RAG_ENABLED=false); skipping insight "
                "initialization and the notification listener "
                "[correlation_id=%s]",
                startup_id,
            )

        logger.info(
            "✅ Backend services initialized successfully [correlation_id=%s]",
            startup_id,
        )
    except Exception as e:
        logger.error("🚨 Startup failed [correlation_id=%s]: %s", startup_id, str(e))
        raise RuntimeError(f"Startup failed: {str(e)}") from e

    yield

    # Shutdown in dependency order: stop notifications, release pooled database
    # connections, then drop in-process RAG state. Each cleanup is attempted
    # even if an earlier one fails so shutdown does not leak resources.
    shutdown_id = uuid4().hex
    logger.info("Shutting down backend services [correlation_id=%s]...", shutdown_id)
    try:
        stop_notification_listener()
    except Exception as e:
        logger.error(
            "Failed to stop notification listener [correlation_id=%s]: %s",
            shutdown_id,
            e,
        )
    try:
        engine.dispose()
        logger.info("Database engine disposed [correlation_id=%s].", shutdown_id)
    except Exception as e:
        logger.error(
            "Failed to dispose database engine [correlation_id=%s]: %s",
            shutdown_id,
            e,
        )
    try:
        reset_state()
        logger.info("RAG state cleared [correlation_id=%s].", shutdown_id)
    except Exception as e:
        logger.error(
            "Failed to clear RAG state [correlation_id=%s]: %s",
            shutdown_id,
            e,
        )
    logger.info(
        "✅ Backend services shut down successfully [correlation_id=%s]",
        shutdown_id,
    )


app = FastAPI(lifespan=lifespan)

# Provisional abuse state (see docs/ABUSE_CONTROLS.md). A zero per-minute limit
# disables middleware enforcement entirely without removing the router stack.
rate_limiter = abuse.RateLimiter(
    requests_per_minute=settings.rate_limit_requests_per_minute,
    burst=settings.rate_limit_burst,
)

# Coarse per-IP budget used ONLY in verified-auth mode. It runs before identity
# resolution/guards so forged or unverified requests still consume a budget,
# and is deliberately 4x the per-subject budget to avoid false positives when
# several verified subjects share one NAT address. When rate limiting is
# disabled both limiters are inert; auth-off behaviour is unchanged.
COARSE_LIMIT_MULTIPLIER = 4
ip_rate_limiter = abuse.RateLimiter(
    requests_per_minute=settings.rate_limit_requests_per_minute * COARSE_LIMIT_MULTIPLIER,
    burst=settings.rate_limit_burst * COARSE_LIMIT_MULTIPLIER,
)

comparison_router = APIRouter()


@comparison_router.post(
    "/compare",
    response_model=ComparisonResponse,
    responses={404: {"model": ErrorResponse}, 500: {"model": ErrorResponse}},
)
async def generate_comparison(request: ComparisonRequest) -> dict:
    """Return one filtered comparison using the shared metric definitions.

    Data is read through the same projected, filtered repository path as the
    analytics endpoint; the pure comparison layer then computes the values and
    changes. Empty datasets produce the same safe 404 as ``/analytics``.
    """
    df = repository.fetch_filtered_bookings(request.filters)
    # Re-apply the pure filter contract in memory so the numbers stay identical
    # even if a storage layer returns rows the SQL predicates would exclude.
    df = apply_filters(df, request.filters)
    if df.empty:
        raise FastAPIHTTPException(status_code=404, detail="No data found")

    if request.kind in {"hotel", "country", "segment"}:
        result = comparisons.compare_dimension(df, request.metric, request.kind, request.filters)
    elif request.kind == "year_over_year":
        # ComparisonRequest's model validator guarantees both year fields for
        # this kind, so a direct call cannot reach the helper with None here.
        assert request.year is not None
        assert request.baseline_year is not None
        result = comparisons.year_over_year(
            df,
            request.metric,
            request.year,
            request.baseline_year,
            request.filters,
        )
    else:
        # Same validator guarantee for all four period fields (the only other
        # remaining kind at this point is period_over_period).
        assert request.year is not None
        assert request.month is not None
        assert request.baseline_year is not None
        assert request.baseline_month is not None
        result = comparisons.period_over_period(
            df,
            request.metric,
            request.year,
            request.month,
            request.baseline_year,
            request.baseline_month,
            request.filters,
        )
    return {"result": result}


# This is registered FIRST, making it the innermost user middleware: request-id
# and CORS wrap it, and the body-size check below runs before rate limiting, so
# an oversized request still receives the established unified 413 response.
# Identity is provisional until verified identity (D1); the ADR-0002 matrix is
# approved but enforcement is opt-in/off. See docs/ABUSE_CONTROLS.md.
@app.middleware("http")
async def enforce_rate_limit(request: Request, call_next):
    """Return a unified 429 when the caller exceeds the sliding-window limits.

    The fine-grained limiter is keyed on the verified subject when one exists.
    In AUTH_ENABLED=false mode the provisional header/host key is unchanged.
    """
    if settings.rate_limit_requests_per_minute <= 0 or abuse.is_rate_limit_exempt(request.url.path):
        return await call_next(request)
    client_host = request.client.host if request.client else None
    if settings.auth_enabled:
        # Never let a client-controlled header choose (or reset) the budget
        # while verified identity is enabled. An unverified request falls back
        # to the peer host, which the coarse limiter also tracks.
        key = abuse.budget_key(
            None,
            client_host,
            verified_subject=getattr(request.state, "verified_subject", None),
        )
    else:
        key = abuse.budget_key(request.headers.get("X-User-ID"), client_host)
    decision = rate_limiter.check(key)
    if not decision.allowed:
        retry_after = max(1, math.ceil(decision.retry_after))
        return error_response(
            detail=abuse.RATE_LIMIT_DETAIL,
            code="rate_limited",
            status_code=429,
            request_id=new_request_id(),
            headers={"Retry-After": str(retry_after)},
        )
    return await call_next(request)


# Reject oversized request bodies with the unified error schema. This middleware
# is registered before CORS so CORS wraps it and error responses still carry the
# configured CORS headers for allowed origins.
@app.middleware("http")
async def limit_request_body_size(request: Request, call_next):
    """Return 413 when a declared body length exceeds the configured limit."""
    content_type = request.headers.get("content-type", "").lower()
    is_multipart = content_type.startswith("multipart/form-data")
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not is_multipart:
        # Multipart uploads are bounded by MAX_UPLOAD_BYTES in imports.py, not by
        # the generic JSON body cap.
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                declared_size = int(content_length)
            except (TypeError, ValueError):
                # A missing or malformed header must not crash the request;
                # downstream validation/ASGI server can handle it.
                declared_size = None
            if declared_size is not None and declared_size > settings.max_request_body_bytes:
                return error_response(
                    detail="Request payload too large",
                    code="payload_too_large",
                    status_code=413,
                    request_id=new_request_id(),
                )
    return await call_next(request)


_STREAMED_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _is_json_body_scope(scope: Scope) -> bool:
    """True only for JSON-consuming methods where the 1 MiB cap applies."""
    if str(scope.get("method", "")).upper() not in _STREAMED_BODY_METHODS:
        return False
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-type":
            media_type = value.decode("latin-1").split(";", 1)[0].strip().lower()
            return media_type == "application/json" or media_type.endswith("+json")
    return False


def _declared_body_length(scope: Scope) -> int | None:
    """Read an advisory Content-Length; never trust it as the only check."""
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-length":
            try:
                return int(value.decode("latin-1").strip())
            except (TypeError, ValueError):
                return None
    return None


class StreamedBodyLimitMiddleware:
    """Count streamed JSON bytes so length-less/chunked bodies cannot bypass 413.

    `Content-Length` is only advisory: a client may omit it and stream more
    bytes than declared. This ASGI middleware buffers at most the configured
    limit, replays the original message sequence to the application, and emits
    the established unified 413 response as soon as the budget is exceeded.
    Multipart uploads are excluded by design: ``imports.py`` owns their 5 MiB
    ceiling (``MAX_UPLOAD_BYTES``), which is independent of the JSON request cap.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_json_body_scope(scope):
            await self.app(scope, receive, send)
            return

        limit = settings.max_request_body_bytes
        declared = _declared_body_length(scope)
        if declared is not None and declared > limit:
            await self._too_large(scope, receive, send)
            return

        buffered: list[Message] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body", b"")
                total += len(chunk) if isinstance(chunk, (bytes, bytearray)) else 0
                if total > limit:
                    await self._too_large(scope, receive, send)
                    return
                buffered.append(
                    {
                        "type": "http.request",
                        "body": bytes(chunk) if isinstance(chunk, (bytes, bytearray)) else b"",
                        "more_body": bool(message.get("more_body", False)),
                    }
                )
                if not message.get("more_body", False):
                    break
            else:
                buffered.append(message)
                if message["type"] == "http.disconnect":
                    break

        # Every consumer must eventually see a terminal http.request message.
        if (
            not buffered
            or buffered[-1].get("type") != "http.request"
            or buffered[-1].get("more_body")
        ):
            buffered.append({"type": "http.request", "body": b"", "more_body": False})

        index = 0

        async def replay() -> Message:
            nonlocal index
            if index < len(buffered):
                message = buffered[index]
                index += 1
                return message
            return {"type": "http.request", "body": b"", "more_body": False}

        await self.app(scope, replay, send)

    async def _too_large(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Use the same ErrorResponse body as the declared-length check."""
        response = error_response(
            detail="Request payload too large",
            code="payload_too_large",
            status_code=413,
            request_id=new_request_id(),
        )
        await response(scope, receive, send)


# Inner than CORS/request-id, outer than the Content-Length check and router.
app.add_middleware(StreamedBodyLimitMiddleware)


# Opt-in route guards. Both are registered HERE (inside request-id and CORS,
# outside body-size/rate-limit) so every denial carries the active request id,
# the unified ErrorResponse shape and the configured CORS headers.
#
# AUTHORIZATION_ENFORCED: one middleware consults route_guards' (method, path)
# -> permission map instead of per-router include_router(dependencies=[...]).
# Routers mix permissions per endpoint and only main.py may be edited; a single
# router-level dependency cannot express that matrix. current_principal() is
# the single source of role/caller: it ignores X-User-Role whenever enforcement
# is active (with auth_enabled=True roles come only from verified claims; with
# auth_enabled=False the unverified caller is pinned to viewer). Startup also
# refuses AUTHORIZATION_ENFORCED=true without AUTH_ENABLED=true.
def _is_configured_optional_path(request: Request) -> bool:
    """True when AUTH_OPTIONAL_PATHS explicitly marks this path as public.

    The setting is validated in config.py; both opt-in guards consult it here
    in addition to their built-in probe set, so operators can add public paths
    without editing route_guards.py. A path is only public when it matches
    after prefix stripping and trailing-slash normalization.
    """
    normalized = route_guards.relative_path(request.url.path).rstrip("/") or "/"
    for configured in settings.auth_optional_paths or []:
        candidate = route_guards.relative_path(str(configured)).rstrip("/") or "/"
        if candidate == normalized:
            return True
    return False


@app.middleware("http")
async def enforce_authorization_opt_in(request: Request, call_next):
    """Gate protected endpoints when AUTHORIZATION_ENFORCED=true; fail closed."""
    if not settings.authorization_enforced or _is_configured_optional_path(request):
        return await call_next(request)
    permission = route_guards.permission_for(request.method, request.url.path)
    if permission is None:
        return await call_next(request)
    principal_dep = authorization.current_principal()
    try:
        principal = await principal_dep(
            x_user_role=request.headers.get("X-User-Role"),
            x_user_id=request.headers.get("X-User-ID"),
            authorization=request.headers.get("Authorization"),
        )
        # Reuse the authorization layer's own dependency so decisions stay in
        # one place (including the deny-by-default unknown-permission rule).
        await authorization.require_permission(permission)(principal)
    except StarletteHTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "Authorization failed"
        return error_response(
            detail=detail,
            code=error_code_for_status(exc.status_code),
            status_code=exc.status_code,
            request_id=new_request_id(),
            headers=exc.headers,
        )
    except Exception:
        # Never echo an exception string; a broken dependency denies.
        return error_response(
            detail=authorization.FORBIDDEN_DETAIL,
            code="forbidden",
            status_code=403,
            request_id=new_request_id(),
        )
    return await call_next(request)


# TENANT_ISOLATION_ENFORCED: a request-level guard that resolves the tenant
# ONLY from verified claims. No header may select or elevate a scope. Missing
# verification is a 503, and an explicit cross-tenant header is a 403 via
# tenancy.assert_same_tenant(require_verified=True). The data layers remain
# unscoped (ADR-0003), so this closes the explicit-selection seam, not a full
# multi-tenant isolation claim.
@app.middleware("http")
async def enforce_tenant_isolation_opt_in(request: Request, call_next):
    """Fail closed when a verified tenant scope is required but unavailable."""
    if not settings.tenant_isolation_enforced:
        return await call_next(request)
    if _is_configured_optional_path(request) or route_guards.is_public_path(request.url.path):
        return await call_next(request)
    caller = await route_guards.verified_tenant(request)
    if caller is None:
        return error_response(
            detail=route_guards.TENANT_UNAVAILABLE_DETAIL,
            code="service_unavailable",
            status_code=503,
            request_id=new_request_id(),
        )
    if not route_guards.request_tenant(request, caller):
        return error_response(
            detail=route_guards.CROSS_TENANT_DETAIL,
            code="forbidden",
            status_code=403,
            request_id=new_request_id(),
        )
    return await call_next(request)


_original_get_verifier = identity.get_verifier


class _RequestCachedVerifier:
    """Run the configured verifier at most once per token per request."""

    def __init__(self, delegate: identity.TokenVerifier) -> None:
        self._delegate = delegate

    def verify(self, token: str) -> IdentityContext:
        cache = _verified_identity_cache.get()
        if cache is not None and token in cache:
            cached = cache[token]
            if isinstance(cached, BaseException):
                raise cached
            return cached
        try:
            context = self._delegate.verify(token)
        except BaseException as exc:
            if cache is not None:
                cache[token] = exc
            raise
        if cache is not None:
            cache[token] = context
        return context


def _get_verifier_with_request_cache() -> identity.TokenVerifier:
    """Wrap the verifier only inside a request that resolves a subject."""
    delegate = _original_get_verifier()
    if _verified_identity_cache.get() is None:
        return delegate
    return _RequestCachedVerifier(delegate)


identity.get_verifier = _get_verifier_with_request_cache


async def _verified_subject(request: Request) -> str | None:
    """Resolve the abuse/audit subject from verified claims only.

    No request header is consulted here: with AUTH_ENABLED=true an invalid or
    missing token simply yields no verified subject, and budgets fall back to
    the peer host instead of a spoofable ``X-User-ID``.
    """
    if not settings.auth_enabled:
        return None
    try:
        # Resolve through the module so tests can patch identity.current_identity.
        context = await identity.current_identity(request.headers.get("authorization"))
    except Exception:
        return None
    if not getattr(context, "authenticated", False):
        return None
    subject = (getattr(context, "subject", "") or "").strip()
    return subject[: abuse.MAX_IDENTITY_LENGTH] or None


# Registered after the opt-in guards, so it runs BEFORE identity resolution and
# guard denials: forged auth attempts still consume one coarse per-IP budget.
# CORS wraps it, so a coarse 429 keeps the configured cross-origin headers.
@app.middleware("http")
async def enforce_coarse_ip_rate_limit(request: Request, call_next):
    """Resolve the verified subject once and apply the pre-guard per-IP budget."""
    if abuse.is_rate_limit_exempt(request.url.path):
        return await call_next(request)
    cache_token = _verified_identity_cache.set({})
    try:
        # Only verified-auth mode needs the extra IP budget: with auth off the
        # original provisional limiter is the only enforcement (no behaviour
        # change for local development or the existing test suite). This check
        # deliberately precedes verification so forged auth attempts cannot
        # avoid consuming a budget.
        if settings.auth_enabled and settings.rate_limit_requests_per_minute > 0:
            decision = ip_rate_limiter.check(
                abuse.client_host_key(request.client.host if request.client else None)
            )
            if not decision.allowed:
                retry_after = max(1, math.ceil(decision.retry_after))
                return error_response(
                    detail=abuse.RATE_LIMIT_DETAIL,
                    code="rate_limited",
                    status_code=429,
                    request_id=new_request_id(),
                    headers={"Retry-After": str(retry_after)},
                )
        subject = await _verified_subject(request)
        request.state.verified_subject = subject
        token = verified_subject_var.set(subject)
        try:
            return await call_next(request)
        finally:
            verified_subject_var.reset(token)
    finally:
        _verified_identity_cache.reset(cache_token)


# Enable CORS for configured frontend origins only; no wildcards and no credentials.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    # Authorization is allowed so a browser can send the Bearer token used by
    # the new read-only /auth/me endpoint. This does not gate any other route.
    allow_headers=[
        "Content-Type",
        "Authorization",
        "X-User-ID",
        # Needed only for the provisional (AUTH_ENABLED=false) role header;
        # it is ignored completely once verified identity is enabled.
        "X-User-Role",
        observability.TRACE_HEADER,
    ],
    allow_credentials=False,
)


# Registered before the observability middleware so the request id exists for
# its logs and metrics. It still wraps CORS, the payload-limit middleware, the
# rate-limit middleware, and the exception handlers, so every response
# (including error responses) carries the request's id. The id is also stored on
# request.state, which survives contextvar reset and is shared with the Request
# passed to ServerErrorMiddleware's catch-all 500 handler.
@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """Assign a request id for the request and echo it in the response header."""
    request_id = uuid4().hex
    request.state.request_id = request_id
    token = request_id_var.set(request_id)
    try:
        response = await call_next(request)
    finally:
        request_id_var.reset(token)
    response.headers["X-Request-ID"] = request_id
    return response


# HTTP-layer audit events (F18). Only these (method, path) pairs are logged, and
# only as allowlisted action names: no body, query string, header value, token
# or free-text identifier ever reaches the audit logger. Feature modules keep
# their own calls for the endpoints they own.
_AUDIT_ROUTE_PATTERNS: tuple[tuple[str, re.Pattern[str], str, bool], ...] = (
    ("POST", re.compile(r"/export"), "export", False),
    ("POST", re.compile(r"/ask"), "ask", False),
    ("POST", re.compile(r"/conversations"), "conversation_create", False),
    ("PATCH", re.compile(r"/conversations/[^/]+"), "conversation_update", True),
    ("DELETE", re.compile(r"/conversations"), "conversation_delete", False),
    ("DELETE", re.compile(r"/conversations/[^/]+"), "conversation_delete", True),
    ("DELETE", re.compile(r"/sessions/[^/]+"), "session_delete", True),
    ("POST", re.compile(r"/sessions/cleanup"), "session_cleanup", False),
)


def _emit_route_audit(request: Request, status: str) -> None:
    """Emit one identifier-only audit line for egress/chat/denials."""
    if not settings.audit_log_enabled:
        return
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        status_code = 500
    relative = route_guards.relative_path(request.url.path)
    method = request.method.upper()
    target: str | None = None
    action: str
    if status_code in {401, 403}:
        action = "access_denied"
    else:
        matched: str | None = None
        for rule_method, pattern, candidate, has_target in _AUDIT_ROUTE_PATTERNS:
            if rule_method == method and pattern.fullmatch(relative):
                matched = candidate
                if has_target:
                    parts = [part for part in relative.split("/") if part]
                    target = parts[1] if len(parts) >= 2 else None
                break
        if matched is None:
            return
        action = matched
    outcome = (
        "denied" if status_code in {401, 403} else ("success" if status_code < 400 else "failure")
    )
    # A verified subject replaces the header in verified-auth mode; with auth
    # off the provisional header is hashed like every other audit caller.
    subject = getattr(request.state, "verified_subject", None) if settings.auth_enabled else None
    caller = (
        subject
        if subject is not None
        else (None if settings.auth_enabled else request.headers.get("X-User-ID"))
    )
    request_id = getattr(request.state, "request_id", None)
    try:
        abuse.audit_action(
            action, target_id=target, outcome=outcome, caller=caller, request_id=request_id
        )
    except Exception:
        # A malformed path segment must never fail a request because of audit.
        # Emit the same event without a target instead of logging raw text.
        if target is not None:
            try:
                abuse.audit_action(action, outcome=outcome, caller=caller, request_id=request_id)
            except Exception:
                pass


# Registered after the request-id middleware, so this is the outermost user
# middleware. The request id is already on request.state when the outcome is
# recorded, and the trace-id contextvar stays active for the whole chain.
# Relative CORS / 413 / rate-limit / router ordering is unchanged.
@app.middleware("http")
async def observe_request(request: Request, call_next):
    """Propagate X-Trace-ID and record one HTTP counter/histogram per request."""
    trace_id = observability.trace_id_from_headers(request.headers)
    # request.state survives the contextvar reset performed on the way out, so
    # the outer 500 handler can still correlate with this trace.
    request.state.trace_id = trace_id
    token = observability.trace_id_var.set(trace_id)
    started = observability.steady_clock()
    try:
        status = "500"
        try:
            response = await call_next(request)
            status = str(response.status_code)
        finally:
            if settings.observability_metrics_enabled:
                method = request.method
                path = observability.path_template(request.scope)
                duration_ms = (observability.steady_clock() - started) * 1000.0
                observability.inc("http_requests_total", method=method, path=path, status=status)
                observability.observe(
                    "http_request_duration_ms",
                    duration_ms,
                    method=method,
                    path=path,
                    status=status,
                )
                observability.slow_request(
                    duration_ms,
                    method=method,
                    path=path,
                    status=status,
                    request_id=getattr(request.state, "request_id", None),
                )
            _emit_route_audit(request, status)
        response.headers[observability.TRACE_HEADER] = trace_id
        return response
    finally:
        observability.trace_id_var.reset(token)


def _metrics_snapshot() -> dict[str, Any]:
    """Snapshot HTTP series plus read-only counters already owned by cache.py.

    The cache counters are merged from ``cache.stats()`` instead of being
    incremented here, so this endpoint never changes application state and no
    other backend module needs editing.
    """
    snapshot: dict[str, Any] = observability.snapshot()
    if settings.observability_metrics_enabled:
        stats = cache.stats()
        snapshot["cache_hits_total"] = [{"labels": {}, "value": stats["hits"]}]
        snapshot["cache_misses_total"] = [{"labels": {}, "value": stats["misses"]}]
        snapshot["cache_entries"] = [{"labels": {}, "value": stats["entries"]}]
    return snapshot


@app.get("/metrics", include_in_schema=False)
@app.get(f"{settings.api_prefix}/metrics", include_in_schema=False)
async def metrics_endpoint() -> PlainTextResponse:
    """Expose in-process counters/histograms as Prometheus-style plain text."""
    return PlainTextResponse(
        observability.render_prometheus(_metrics_snapshot()),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.get("/observability/status", include_in_schema=False)
@app.get(f"{settings.api_prefix}/observability/status", include_in_schema=False)
async def observability_status(request: Request) -> dict[str, object]:
    """Report enabled signals and the ids needed to correlate one request."""
    snapshot = _metrics_snapshot()
    return {
        "status": "ok",
        "metrics_enabled": settings.observability_metrics_enabled,
        "log_json": settings.observability_log_json,
        "slow_request_ms": settings.observability_slow_request_ms,
        "request_id": getattr(request.state, "request_id", "") or request_id_var.get(),
        "trace_id": observability.trace_id_var.get(),
        "metric_names": sorted(set(snapshot) | set(observability.METRIC_TYPES)),
        "series_count": sum(len(entries) for entries in snapshot.values()),
    }


@app.get(
    f"{settings.api_prefix}/auth/me",
    responses={401: {"model": ErrorResponse}},
)
async def auth_me(
    identity: IdentityContext = Depends(current_identity),
) -> dict[str, object]:
    """Return only non-sensitive identity fields for the current caller.

    Read-only and additive: no existing endpoint's authorization changes here.
    With the default AUTH_ENABLED=false this returns an anonymous context; when
    enabled it requires a verified Bearer token. See docs/AUTHENTICATION.md.
    """
    return identity.to_dict()


# Include all routers
app.include_router(analytics_router, prefix=settings.api_prefix)
app.include_router(comparison_router, prefix=settings.api_prefix)
app.include_router(rag_router, prefix=settings.api_prefix)
app.include_router(data_gen_router, prefix=settings.api_prefix)
app.include_router(health_router, prefix=settings.api_prefix)
app.include_router(views_router, prefix=settings.api_prefix)
app.include_router(imports_router, prefix=settings.api_prefix)
app.include_router(export_router, prefix=settings.api_prefix)
app.include_router(feedback_router, prefix=settings.api_prefix)
app.include_router(chat_sources_router, prefix=settings.api_prefix)
app.include_router(sessions_router, prefix=settings.api_prefix)


_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    422: "validation_error",
    503: "service_unavailable",
}


def new_request_id() -> str:
    """Return the active request id, or create one when outside a request."""
    return request_id_var.get() or uuid4().hex


def error_code_for_status(status_code: int) -> str:
    """Map an HTTP status to a stable, client-facing error code."""
    if status_code in _ERROR_CODES:
        return _ERROR_CODES[status_code]
    if status_code >= 500:
        return "internal_error"
    return "error"


def error_response(
    detail: str,
    code: str,
    status_code: int,
    request_id: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Build a response that always follows the ErrorResponse schema."""
    response_headers = dict(headers or {})
    # Exception handlers run inside observe_request, so the trace id is set
    # even when the request fails before a normal response can be returned.
    trace_id = observability.trace_id_var.get()
    if trace_id:
        response_headers[observability.TRACE_HEADER] = trace_id
    return JSONResponse(
        status_code=status_code,
        content=ErrorResponse(detail=detail, code=code, request_id=request_id).model_dump(),
        headers=response_headers,
    )


def rate_limited_response(request_id: str | None = None) -> JSONResponse:
    """Build the unified 429 used by the rate-limit middleware."""
    return error_response(
        detail=abuse.RATE_LIMIT_DETAIL,
        code="rate_limited",
        status_code=429,
        request_id=request_id or new_request_id(),
    )


def audit_action(*args, **kwargs) -> None:
    """Thin import path for feature modules that need structured audit events.

    Routers may ``from main import audit_action`` or use ``abuse.audit_action``
    directly; this wrapper only forwards to the canonical helper. Disabling
    ``AUDIT_LOG_ENABLED`` is handled by the helper, so this becomes a no-op too.
    """
    return abuse.audit_action(*args, **kwargs)


def token_quota_decision(
    prompt: str,
    answer: str = "",
    *,
    caller: str | None = None,
    client_host: str | None = None,
) -> abuse.QuotaDecision:
    """Check the estimated daily quota for the active caller.

    With verified auth the subject resolved before the guards is used, so
    rotating ``X-User-ID`` cannot reset the daily budget. Auth-off behaviour
    (the provisional header/host key) is unchanged.
    """
    subject = verified_subject_var.get() if settings.auth_enabled else None
    if settings.auth_enabled and subject is None:
        caller = None  # an unverified request is keyed on the peer host only
    key = abuse.budget_key(caller, client_host, verified_subject=subject)
    return abuse.check_model_quota(key, prompt, answer)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Return deliberate HTTP failures using the unified error schema."""
    request_id = new_request_id()
    detail = exc.detail if isinstance(exc.detail, str) else "HTTP error"
    return error_response(
        detail=detail,
        code=error_code_for_status(exc.status_code),
        status_code=exc.status_code,
        request_id=request_id,
        headers=exc.headers,
    )


# FastAPIHTTPException is a subclass of StarletteHTTPException; register both so
# route-raised errors are not captured by FastAPI's more specific built-in handler.
app.add_exception_handler(
    FastAPIHTTPException,
    # The handler is registered for this exact HTTPException subclass; the
    # Starlette protocol signature is contravariant in the exception type.
    http_exception_handler,  # type: ignore[arg-type] # registered for this subclass
)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Flatten Pydantic validation errors into one readable string."""
    request_id = new_request_id()
    details = []
    for error in exc.errors():
        location = [str(part) for part in error.get("loc", ())]
        if location and location[0] in {"body", "query", "path", "header", "cookie"}:
            location = location[1:]
        field = ".".join(location) or "request"
        details.append(f"{field}: {error.get('msg', 'Invalid value')}")
    return error_response(
        detail="; ".join(details),
        code="validation_error",
        status_code=422,
        request_id=request_id,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Log full failure details server-side, return a safe generic error to clients."""
    # This handler runs in ServerErrorMiddleware, outside the request-id
    # middleware, so the contextvar has already been reset by then. Reuse the id
    # saved on the shared request state instead of minting a different one.
    request_id = getattr(request.state, "request_id", None) or new_request_id()
    logger.error(
        "Unhandled exception [request_id=%s] %s %s",
        request_id,
        request.method,
        request.url.path,
        extra={"request_id": request_id},
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    headers = {"X-Request-ID": request_id}
    trace_id = getattr(request.state, "trace_id", None)
    if trace_id:
        headers[observability.TRACE_HEADER] = trace_id
    return error_response(
        detail="Internal server error",
        code="internal_error",
        status_code=500,
        request_id=request_id,
        headers=headers,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host=settings.api_host, port=settings.api_port, reload=True)
