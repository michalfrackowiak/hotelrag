import math
from urllib.parse import quote, urlparse

from data_protection import secret_policy
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-based application settings."""

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Database
    database_host: str = "localhost"
    database_port: int = 5432
    database_name: str = "hotel_db"
    database_user: str = "postgres"
    database_password: str = "changeme"
    database_connect_timeout_seconds: float = 10.0

    # API
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    api_prefix: str = "/api/v1"
    max_request_body_bytes: int = 1048576  # 1 MiB

    # Abuse controls (Phase 4 P1). Caller identity is PROVISIONAL until verified
    # identity exists (D1); see docs/ABUSE_CONTROLS.md. Defaults are deliberately
    # generous so existing local development and tests keep working.
    rate_limit_requests_per_minute: int = 600  # 0 disables rate limiting
    rate_limit_burst: int = 200  # max requests in any rolling 1-second window
    max_upload_bytes: int = 5 * 1024 * 1024  # 5 MiB, matching imports.MAX_UPLOAD_BYTES
    model_daily_token_quota: int = 0  # estimated tokens/caller/UTC day; 0 disables
    audit_log_enabled: bool = True

    # Authentication (Phase 4 P0, ADR-0001). OFF by default so local development
    # and existing tests need no identity provider. Enabling it requires real
    # OIDC settings; the current code is only a verification scaffold, so read
    # docs/AUTHENTICATION.md before setting AUTH_ENABLED=true anywhere real.
    auth_enabled: bool = False
    # Opt-in enforcement flags for the Phase 4 wiring. Both default to False so
    # local development and the existing test suite keep the exact same route
    # behavior. AUTHORIZATION_ENFORCED gates per-endpoint permissions from the
    # role matrix in docs/AUTHORIZATION.md; TENANT_ISOLATION_ENFORCED requires a
    # verified identity claim and rejects cross-tenant selection. Neither flag
    # claim D2/D3 enforcement; they are safe, reversible opt-in switches.
    authorization_enforced: bool = False
    tenant_isolation_enforced: bool = False
    oidc_issuer_url: str | None = None
    oidc_audience: str | None = None
    oidc_client_id: str | None = None
    oidc_jwks_url: str | None = None
    oidc_allowed_algorithms: list[str] = ["RS256"]
    oidc_claim_subject: str = "sub"
    oidc_claim_roles: str = "roles"
    oidc_clock_skew_seconds: int = 60
    # Paths reachable without a verified identity once auth is enabled. Health,
    # docs and metrics are included by default; the configured API prefix is
    # added to the built-in suffixes during validation.
    auth_optional_paths: list[str] = [
        "/docs",
        "/redoc",
        "/openapi.json",
        "/docs/oauth2-redirect",
        "/metrics",
        "/observability/status",
        "/api/v1/health",
        "/api/v1/health/live",
        "/api/v1/health/ready",
        "/api/v1/metrics",
        "/api/v1/observability/status",
    ]

    # Analytics result cache (in-process, bounded, filter/tenant aware). See
    # docs/CACHING.md; this cache only ever holds final /analytics responses.
    analytics_cache_enabled: bool = True
    analytics_cache_ttl_seconds: int = 300
    analytics_cache_max_entries: int = 128

    # Chat sessions (in-memory, bounded, per session)
    session_max_messages: int = 40
    session_ttl_minutes: int = 60

    # Data management: the random booking generator is a development convenience
    # and is OFF by default. Production booking ingestion uses Alembic migrations
    # plus the seeded CSV / import path, never the HTTP generator.
    synthetic_data_enabled: bool = False
    # Provisional role gate for mutation endpoints. ADR-0002's matrix is approved
    # but enforcement is opt-in/off until verified identity (D1), so this is a
    # header-based placeholder, not real authentication; requests are denied
    # unless the role matches exactly
    # (case-insensitively).
    mutation_required_role: str = "administrator"

    # RAG/Ollama are optional and OFF by default; analytics-only deployments are
    # the documented baseline. Compose and tests set this explicitly as needed.
    rag_enabled: bool = False
    # Evidence gate: threshold <= 0 disables score filtering entirely (only the
    # no-documents gate applies). When enabled it is a MAXIMUM distance in
    # distance mode, or a MINIMUM similarity in similarity mode.
    rag_relevance_threshold: float = 0.0
    # FAISS IndexFlatL2 returns L2 distance (lower is better), which is the default.
    rag_score_is_distance: bool = True

    # Model provider (ADR-0006). Ollama is the only implemented provider; other
    # values are rejected with a clear error rather than silently substituted.
    llm_provider: str = "ollama"

    # Ollama
    ollama_base_url: str = "http://localhost:11434"
    ollama_embedding_model: str = "nomic-embed-text:latest"
    ollama_llm_model: str = "phi4:latest"
    # Runtime parameters (see docs/PROVIDERS.md). None means "provider default".
    # Embedding dimensions are traceability metadata: the pinned Ollama embed
    # API derives them from the model and has no constructor field for them.
    ollama_embedding_dimensions: int | None = None
    ollama_temperature: float = 0.0
    # Both runtime limits are now enforced by rag.py: the timeout is forwarded
    # as ``client_kwargs["timeout"]`` to the pinned langchain_ollama 1.2.0
    # clients, and retries bound the chain-invocation attempts on transient
    # network errors. Embedding dimensions stay metadata only (SDK derives them).
    ollama_request_timeout_seconds: float = 120.0
    ollama_max_retries: int = 2
    ollama_max_tokens: int | None = None
    ollama_keep_alive: str | None = None

    # Retrieval depth for answer context and citations (not the QA chain's own
    # retriever, which keeps its LangChain default).
    rag_retrieval_k: int = 4

    # Vector store
    faiss_index_dir: str = "faiss_index"
    # Maximum seconds to wait for the index rebuild lock (must be > 0).
    rag_index_lock_timeout_seconds: float = 30.0
    # What to do with a missing/corrupt/stale on-disk index: rebuild it from
    # source (default) or fail loudly instead of running in an unhealthy state.
    rag_index_recovery_mode: str = "rebuild"
    # NOTIFY bursts are coalesced for this quiet period (seconds, >= 0) before
    # one insight update is triggered. Zero updates immediately.
    rag_rebuild_debounce_seconds: float = 2.0
    # Recompute only insight documents affected by a notification's keys. When
    # false, every notification batch performs a full rebuild instead.
    rag_incremental_updates: bool = True

    # CORS
    cors_origins: list[str] = ["http://localhost:8501"]

    # Dataset provenance (optional; defaults keep existing environments working)
    dataset_version: str = "dev"
    dataset_source: str = "hotel_bookings"

    # Logging
    log_level: str = "INFO"

    # Observability (Phase 4 P1). In-process, stdlib-only signals: bounded
    # counters/histograms, structured JSON logs and request/trace correlation.
    # No external collector or tracing backend is implied; see
    # docs/OBSERVABILITY.md for the signal inventory and the infra decisions
    # that remain open. A zero slow-request threshold disables that warning.
    observability_metrics_enabled: bool = True
    observability_log_json: bool = True
    observability_slow_request_ms: int = 1000

    # Frontend
    frontend_api_endpoint: str = "http://localhost:8000/api/v1"
    frontend_connect_timeout_seconds: float = 5.0
    frontend_read_timeout_seconds: float = 30.0

    @property
    def database_url(self) -> str:
        # Percent-encode userinfo so reserved characters (@ / : # ? and spaces)
        # in credentials cannot change the URL's structure for SQLAlchemy or
        # Alembic. ``quote`` (safe="") encodes a space as %20 rather than "+",
        # which userinfo parsers do not decode as a space. The property stays a
        # str: migrations/env.py, data_gen.py and other callers expect a string.
        user = quote(self.database_user, safe="")
        password = quote(self.database_password, safe="")
        return (
            f"postgresql://{user}:{password}"
            f"@{self.database_host}:{self.database_port}/{self.database_name}"
        )

    @model_validator(mode="after")
    def validate_settings(self) -> "Settings":
        # Critical settings must be explicitly configured; fail fast rather than silently defaulting.
        # Shared secret policy (D7) is applied at startup, not just documented:
        # report.placeholders catches values copied from .env.example such as
        # "your_database_password". Only setting NAMES reach the error message;
        # the candidate value is never logged or echoed. FEEDBACK_SESSION_SALT
        # stays optional here (auth is off by default), so an unset salt is fine.
        database_password = (self.database_password or "").strip()
        report = secret_policy({"DATABASE_PASSWORD": database_password})
        if not report.valid or report.placeholders:
            raise ValueError(
                "DATABASE_PASSWORD must be injected via the DATABASE_PASSWORD environment variable "
                "or .env file and must not be empty or a documented placeholder value"
            )
        if self.database_port < 1 or self.database_port > 65535:
            raise ValueError(f"DATABASE_PORT must be between 1 and 65535, got {self.database_port}")
        if self.api_port < 1 or self.api_port > 65535:
            raise ValueError(f"API_PORT must be between 1 and 65535, got {self.api_port}")
        if not self.cors_origins:
            raise ValueError(
                "CORS_ORIGINS must contain at least one origin, e.g. '[\"http://localhost:8501\"]'"
            )
        for origin in self.cors_origins:
            parsed_origin = urlparse(origin)
            if parsed_origin.scheme not in {"http", "https"} or not parsed_origin.netloc:
                raise ValueError(
                    f"CORS_ORIGINS must contain valid absolute http(s) URLs, got {origin!r}"
                )
        if self.log_level.upper() not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(
                f"LOG_LEVEL must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL, got {self.log_level}"
            )
        if not 0 <= self.observability_slow_request_ms <= 3_600_000:
            raise ValueError(
                "OBSERVABILITY_SLOW_REQUEST_MS must be between 0 and 3600000 "
                "(0 disables slow-request warnings), "
                f"got {self.observability_slow_request_ms}"
            )
        parsed_frontend_endpoint = urlparse(self.frontend_api_endpoint)
        if (
            parsed_frontend_endpoint.scheme not in {"http", "https"}
            or not parsed_frontend_endpoint.netloc
        ):
            raise ValueError(
                f"FRONTEND_API_ENDPOINT must be a valid absolute http(s) URL, got {self.frontend_api_endpoint!r}"
            )
        if not math.isfinite(self.rag_relevance_threshold):
            raise ValueError(
                "RAG_RELEVANCE_THRESHOLD must be a finite number; "
                f"got {self.rag_relevance_threshold}"
            )
        if (
            not math.isfinite(self.rag_index_lock_timeout_seconds)
            or self.rag_index_lock_timeout_seconds <= 0
        ):
            raise ValueError(
                "RAG_INDEX_LOCK_TIMEOUT_SECONDS must be a finite number greater "
                f"than 0, got {self.rag_index_lock_timeout_seconds}"
            )
        self.rag_index_recovery_mode = self.rag_index_recovery_mode.strip().lower()
        if self.rag_index_recovery_mode not in {"rebuild", "fail"}:
            raise ValueError(
                "RAG_INDEX_RECOVERY_MODE must be one of rebuild or fail, "
                f"got {self.rag_index_recovery_mode!r}"
            )
        if (
            not math.isfinite(self.rag_rebuild_debounce_seconds)
            or self.rag_rebuild_debounce_seconds < 0
            or self.rag_rebuild_debounce_seconds > 3600
        ):
            raise ValueError(
                "RAG_REBUILD_DEBOUNCE_SECONDS must be a finite number between 0 "
                f"and 3600, got {self.rag_rebuild_debounce_seconds}"
            )
        # Provider/runtime settings (ADR-0006). Only Ollama is implemented;
        # never fall back to a different provider when a value is unsupported.
        self.llm_provider = (self.llm_provider or "").strip().lower()
        if self.llm_provider != "ollama":
            raise ValueError(
                "LLM_PROVIDER must be 'ollama'; other providers are not implemented "
                "(see docs/PROVIDERS.md and ADR-0006) and require policy sign-off"
            )
        if not math.isfinite(self.ollama_temperature) or not 0 <= self.ollama_temperature <= 2:
            raise ValueError(
                "OLLAMA_TEMPERATURE must be a finite number between 0 and 2, "
                f"got {self.ollama_temperature}"
            )
        if (
            not math.isfinite(self.ollama_request_timeout_seconds)
            or self.ollama_request_timeout_seconds <= 0
            or self.ollama_request_timeout_seconds > 3600
        ):
            raise ValueError(
                "OLLAMA_REQUEST_TIMEOUT_SECONDS must be a finite number greater "
                f"than 0 and at most 3600, got {self.ollama_request_timeout_seconds}"
            )
        if not 0 <= self.ollama_max_retries <= 5:
            raise ValueError(
                f"OLLAMA_MAX_RETRIES must be between 0 and 5, got {self.ollama_max_retries}"
            )
        if not 1 <= self.rag_retrieval_k <= 20:
            raise ValueError(
                f"RAG_RETRIEVAL_K must be between 1 and 20, got {self.rag_retrieval_k}"
            )
        if self.ollama_embedding_dimensions is not None and self.ollama_embedding_dimensions <= 0:
            raise ValueError(
                "OLLAMA_EMBEDDING_DIMENSIONS must be a positive integer or unset, "
                f"got {self.ollama_embedding_dimensions}"
            )
        if self.ollama_max_tokens is not None and self.ollama_max_tokens <= 0:
            raise ValueError(
                "OLLAMA_MAX_TOKENS must be a positive integer or unset, "
                f"got {self.ollama_max_tokens}"
            )
        # A blank keep-alive means "use the Ollama default", like an unset value.
        self.ollama_keep_alive = (self.ollama_keep_alive or "").strip() or None
        # Request/network limits must be positive and within sane bounds.
        if (
            not math.isfinite(self.max_request_body_bytes)
            or self.max_request_body_bytes < 1
            or self.max_request_body_bytes > 100 * 1024 * 1024
        ):
            raise ValueError(
                "MAX_REQUEST_BODY_BYTES must be between 1 and 104857600 (100 MiB), "
                f"got {self.max_request_body_bytes}"
            )
        # Abuse-control limits. The upload ceiling may not exceed the import
        # endpoint's own 5 MiB cap; the effective upload size is additionally
        # bounded by MAX_REQUEST_BODY_BYTES at the HTTP layer.
        if not 0 <= self.rate_limit_requests_per_minute <= 1_000_000:
            raise ValueError(
                "RATE_LIMIT_REQUESTS_PER_MINUTE must be between 0 and 1000000 "
                f"(0 disables rate limiting), got {self.rate_limit_requests_per_minute}"
            )
        if not 1 <= self.rate_limit_burst <= 100_000:
            raise ValueError(
                f"RATE_LIMIT_BURST must be between 1 and 100000, got {self.rate_limit_burst}"
            )
        if (
            self.rate_limit_requests_per_minute > 0
            and self.rate_limit_burst > self.rate_limit_requests_per_minute
        ):
            raise ValueError(
                "RATE_LIMIT_BURST must not exceed RATE_LIMIT_REQUESTS_PER_MINUTE "
                "when rate limiting is enabled"
            )
        if not 1 <= self.max_upload_bytes <= 5 * 1024 * 1024:
            raise ValueError(
                "MAX_UPLOAD_BYTES must be between 1 and 5242880 (5 MiB, the import "
                f"endpoint cap), got {self.max_upload_bytes}"
            )
        if not 0 <= self.model_daily_token_quota <= 100_000_000:
            raise ValueError(
                "MODEL_DAILY_TOKEN_QUOTA must be between 0 and 100000000 "
                f"(0 disables the quota), got {self.model_daily_token_quota}"
            )
        for name, value in (
            ("FRONTEND_CONNECT_TIMEOUT_SECONDS", self.frontend_connect_timeout_seconds),
            ("FRONTEND_READ_TIMEOUT_SECONDS", self.frontend_read_timeout_seconds),
            ("DATABASE_CONNECT_TIMEOUT_SECONDS", self.database_connect_timeout_seconds),
        ):
            if not math.isfinite(value) or value <= 0 or value > 3600:
                raise ValueError(
                    f"{name} must be a finite number greater than 0 and at most 3600 seconds, got {value}"
                )
        if not 1 <= self.session_max_messages <= 1000:
            raise ValueError(
                f"SESSION_MAX_MESSAGES must be between 1 and 1000, got {self.session_max_messages}"
            )
        if not 1 <= self.session_ttl_minutes <= 7 * 24 * 60:
            raise ValueError(
                "SESSION_TTL_MINUTES must be between 1 and 10080 (7 days), "
                f"got {self.session_ttl_minutes}"
            )
        if not 1 <= self.analytics_cache_ttl_seconds <= 24 * 60 * 60:
            raise ValueError(
                "ANALYTICS_CACHE_TTL_SECONDS must be between 1 and 86400 "
                f"(24 hours), got {self.analytics_cache_ttl_seconds}"
            )
        if not 1 <= self.analytics_cache_max_entries <= 100_000:
            raise ValueError(
                "ANALYTICS_CACHE_MAX_ENTRIES must be between 1 and 100000, "
                f"got {self.analytics_cache_max_entries}"
            )
        for field_name, field_value in (
            ("DATASET_VERSION", self.dataset_version),
            ("DATASET_SOURCE", self.dataset_source),
        ):
            if not (field_value or "").strip():
                raise ValueError(f"{field_name} must be a non-empty string")
        # Normalize once so route checks can do a case-insensitive exact match.
        self.mutation_required_role = self.mutation_required_role.strip().lower()
        if not self.mutation_required_role or len(self.mutation_required_role) > 128:
            raise ValueError(
                "MUTATION_REQUIRED_ROLE must be a non-empty string of at most 128 characters"
            )
        # Authentication (Phase 4 P0, ADR-0001). Error messages name FIELDS only:
        # deployment values are never logged, and no client secret is accepted.
        self.auth_enabled = bool(self.auth_enabled)
        # Enforcement switches are normalized to real booleans. Authorization
        # enforcement WITHOUT verified identity is refused at startup: the
        # provisional X-User-Role header is spoofable, so that combination
        # cannot fail closed safely. The runtime guard independently ignores
        # the header whenever enforcement is active, so an in-process flag
        # change cannot re-open the escalation path. TENANT_ISOLATION_ENFORCED
        # is different: its guard returns 503 until verified claims exist.
        self.authorization_enforced = bool(self.authorization_enforced)
        self.tenant_isolation_enforced = bool(self.tenant_isolation_enforced)
        if self.authorization_enforced and not self.auth_enabled:
            raise ValueError(
                "AUTHORIZATION_ENFORCED=true requires AUTH_ENABLED=true; "
                "enforcement without verified identity cannot fail closed"
            )
        for field_name in (
            "oidc_issuer_url",
            "oidc_audience",
            "oidc_client_id",
            "oidc_jwks_url",
        ):
            value = getattr(self, field_name)
            setattr(self, field_name, (value or "").strip() or None)
        self.oidc_claim_subject = (self.oidc_claim_subject or "").strip()
        self.oidc_claim_roles = (self.oidc_claim_roles or "").strip()
        if not self.oidc_claim_subject or not self.oidc_claim_roles:
            raise ValueError(
                "OIDC_CLAIM_SUBJECT and OIDC_CLAIM_ROLES must be non-empty claim names"
            )
        algorithms: list[str] = []
        for algorithm in self.oidc_allowed_algorithms or []:
            name = str(algorithm).strip()
            if not name or name.lower() == "none":
                raise ValueError(
                    "OIDC_ALLOWED_ALGORITHMS must contain named signing algorithms; "
                    "'none' is not allowed"
                )
            algorithms.append(name)
        if not algorithms:
            raise ValueError("OIDC_ALLOWED_ALGORITHMS must contain at least one algorithm")
        self.oidc_allowed_algorithms = algorithms
        if not 0 <= self.oidc_clock_skew_seconds <= 300:
            raise ValueError("OIDC_CLOCK_SKEW_SECONDS must be between 0 and 300")
        if self.auth_enabled:
            for field_name in (
                "oidc_issuer_url",
                "oidc_audience",
                "oidc_client_id",
                "oidc_jwks_url",
            ):
                if getattr(self, field_name) is None:
                    raise ValueError(
                        f"{field_name.upper()} must be a non-empty value when AUTH_ENABLED=true"
                    )
            for field_name in ("oidc_issuer_url", "oidc_jwks_url"):
                parsed = urlparse(getattr(self, field_name) or "")
                if parsed.scheme != "https" or not parsed.netloc:
                    raise ValueError(
                        f"{field_name.upper()} must be an absolute https URL when AUTH_ENABLED=true"
                    )
        optional_paths: set[str] = set()
        for path in self.auth_optional_paths or []:
            normalized = (path or "").strip().rstrip("/") or "/"
            if not normalized.startswith("/"):
                raise ValueError(
                    "AUTH_OPTIONAL_PATHS entries must be absolute paths starting with '/'"
                )
            optional_paths.add(normalized)
        for path in ("/docs", "/redoc", "/openapi.json", "/metrics"):
            optional_paths.add(path)
        for suffix in (
            "/health",
            "/health/live",
            "/health/ready",
            "/metrics",
            "/observability/status",
        ):
            optional_paths.add(f"{self.api_prefix}{suffix}".rstrip("/"))
        self.auth_optional_paths = sorted(optional_paths)
        return self


settings = Settings()
