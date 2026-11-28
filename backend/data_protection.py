"""Data classification, minimization and retention policy declarations.

STATUS: APPROVED POLICY (D7, 2026-11-27). The retention values are approved as
policy, but the controls are NOT implemented here (TLS, encrypted backups,
secret-manager integration, automated deletion jobs and legal-hold workflow).
See ``docs/DATA_PROTECTION.md`` and ``docs/RETENTION.md``.

This module is deliberately dependency-free (standard library only): it does
not import SQLAlchemy, FastAPI, Pydantic, pandas or the application settings, so
policy checks can run without a database, a model or any network service. It
stores no credentials, emits no logs, and reads no ``.env`` files.

Field keys follow two clearly separated namespaces:

* Booking fields (``hotel``, ``adr``, ...) mirror the real columns of
  ``backend/models.py`` verbatim. ``model_columns()`` reads that source with a
  regex (no SQLAlchemy import) so drift can be detected in tests.
* Semantic classes use a ``prefix:name`` key (``metric:revenue``,
  ``feedback:comment``, ``audit:caller``, ``candidate:guest_email``) and never
  collide with a stored column. ``candidate:`` fields are explicitly NOT in the
  current schema; they document what must not be added without a policy change.

Unknown fields fail closed: ``classify()`` returns a sensitive/PII entry and
``redact_record()`` drops them.
"""

import hashlib
import os
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Literal

Classification = Literal["public", "internal", "sensitive"]
RedactionStrategy = Literal["keep", "drop", "round", "hash", "replace"]
RetentionCategory = Literal["analytics_raw", "feedback", "audit", "sessions", "derived_indexes"]

PUBLIC: Classification = "public"
INTERNAL: Classification = "internal"
SENSITIVE: Classification = "sensitive"
CLASSIFICATIONS: tuple[str, ...] = (PUBLIC, INTERNAL, SENSITIVE)

KEEP: RedactionStrategy = "keep"
DROP: RedactionStrategy = "drop"
ROUND: RedactionStrategy = "round"
HASH: RedactionStrategy = "hash"
REPLACE: RedactionStrategy = "replace"
REDACTION_STRATEGIES: tuple[str, ...] = (KEEP, DROP, ROUND, HASH, REPLACE)

ANALYTICS_RAW: RetentionCategory = "analytics_raw"
FEEDBACK: RetentionCategory = "feedback"
AUDIT: RetentionCategory = "audit"
SESSIONS: RetentionCategory = "sessions"
DERIVED_INDEXES: RetentionCategory = "derived_indexes"
RETENTION_CATEGORIES: tuple[str, ...] = (
    ANALYTICS_RAW,
    FEEDBACK,
    AUDIT,
    SESSIONS,
    DERIVED_INDEXES,
)

# Redaction parameters. Rounding is coarse on purpose: rates/revenue are
# commercially sensitive, and a rounded figure is not a substitute for an
# approved aggregation policy.
MONETARY_ROUNDING_STEP = 10
REPLACEMENT_TEXT = "[redacted]"

# Per-process salt for the "hash" strategy. Like abuse.py / feedback.py, this is
# a correlation helper, not a durable pseudonym: it is not persisted and is not
# stable across restarts. It is never written to logs or returned by reports.
_REDACTION_SALT = secrets.token_hex(16)


# ---------------------------------------------------------------------------
# Field classification registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldClassification:
    """Policy for one stored column or one clearly-namespaced semantic field."""

    field: str
    classification: Classification
    pii: bool
    exportable: bool
    retention_category: RetentionCategory
    redaction: RedactionStrategy
    source: str  # "model" | "semantic" | "unknown"
    note: str = ""


def _field(
    name: str,
    classification: Classification,
    *,
    pii: bool,
    exportable: bool,
    retention: RetentionCategory,
    redaction: RedactionStrategy,
    note: str = "",
    source: str = "model",
) -> FieldClassification:
    """Build one registry entry with explicit (never inferred) policy values."""
    return FieldClassification(
        field=name,
        classification=classification,
        pii=pii,
        exportable=exportable,
        retention_category=retention,
        redaction=redaction,
        source=source,
        note=note,
    )


# Real columns of backend.models.HotelBooking. Kept as an explicit table so the
# policy is reviewable; tests compare it with the columns parsed from models.py.
MODEL_FIELDS: tuple[FieldClassification, ...] = (
    _field(
        "id",
        INTERNAL,
        pii=False,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=DROP,
        note="Surrogate key; a row-level export would enable cross-dataset linkage.",
    ),
    _field(
        "hotel",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
        note="Property label used as an approved grouping dimension.",
    ),
    _field(
        "is_canceled",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
    ),
    _field(
        "lead_time",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
    ),
    _field(
        "arrival_date_year",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
    ),
    _field(
        "arrival_date_month",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
    ),
    _field(
        "arrival_date_day_of_month",
        SENSITIVE,
        pii=False,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=DROP,
        note="Fine-grained arrival date is a quasi-identifier; not used for periods.",
    ),
    _field(
        "adr",
        SENSITIVE,
        pii=False,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=ROUND,
        note="Commercially sensitive rate; export aggregates via metric:adr only.",
    ),
    _field(
        "stays_in_week_nights",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
    ),
    _field(
        "stays_in_weekend_nights",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
    ),
    _field(
        "country",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
        note="Quasi-identifier: export as grouped counts, not joined to fine dates.",
    ),
    _field(
        "revenue",
        SENSITIVE,
        pii=False,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=ROUND,
        note="Commercially sensitive amount; export aggregates via metric:revenue only.",
    ),
    _field(
        "market_segment",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
    ),
    _field(
        "dataset_version",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=ANALYTICS_RAW,
        redaction=KEEP,
    ),
    _field(
        "tenant_id",
        INTERNAL,
        pii=False,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=DROP,
        note="Schema-prep column from migration 0004; no tenant scoping in v1 (D3).",
    ),
    _field(
        "property_id",
        INTERNAL,
        pii=False,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=DROP,
        note="Schema-prep column from migration 0004; no tenant scoping in v1 (D3).",
    ),
)

# Semantic classes: computed metric outputs and feedback/audit fields. These
# names are NOT model columns and are never returned by exportable_columns().
SEMANTIC_FIELDS: tuple[FieldClassification, ...] = (
    _field(
        "metric:revenue",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=DERIVED_INDEXES,
        redaction=KEEP,
        note="Aggregate output; rebuildable from analytics_raw.",
        source="semantic",
    ),
    _field(
        "metric:adr",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=DERIVED_INDEXES,
        redaction=KEEP,
        note="Aggregate output; rebuildable from analytics_raw.",
        source="semantic",
    ),
    _field(
        "feedback:session_id",
        SENSITIVE,
        pii=True,
        exportable=False,
        retention=FEEDBACK,
        redaction=HASH,
        note="Pseudonymous client id; feedback.py stores only a salted digest.",
        source="semantic",
    ),
    _field(
        "feedback:session_id_hash",
        INTERNAL,
        pii=False,
        exportable=False,
        retention=FEEDBACK,
        redaction=DROP,
        note="Salted correlation digest; never exported or shown outside review.",
        source="semantic",
    ),
    _field(
        "feedback:audit_hash",
        INTERNAL,
        pii=False,
        exportable=False,
        retention=FEEDBACK,
        redaction=DROP,
        note="Salted digest of the provisional X-User-ID header; not identity.",
        source="semantic",
    ),
    _field(
        "feedback:comment",
        SENSITIVE,
        pii=True,
        exportable=False,
        retention=FEEDBACK,
        redaction=REPLACE,
        note="Free text may contain PII; feedback.py applies email/phone redaction.",
        source="semantic",
    ),
    _field(
        "feedback:rating",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=FEEDBACK,
        redaction=KEEP,
        source="semantic",
    ),
    _field(
        "feedback:eval_case_id",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=FEEDBACK,
        redaction=KEEP,
        source="semantic",
    ),
    _field(
        "feedback:app_version",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=FEEDBACK,
        redaction=KEEP,
        source="semantic",
    ),
    _field(
        "feedback:dataset_version",
        INTERNAL,
        pii=False,
        exportable=True,
        retention=FEEDBACK,
        redaction=KEEP,
        source="semantic",
    ),
    _field(
        "audit:caller",
        SENSITIVE,
        pii=True,
        exportable=False,
        retention=AUDIT,
        redaction=HASH,
        note="Spoofable X-User-ID; abuse.py logs only a salted hash.",
        source="semantic",
    ),
    _field(
        "audit:target_id",
        INTERNAL,
        pii=False,
        exportable=False,
        retention=AUDIT,
        redaction=KEEP,
        note="Allowlisted identifier only; free text is rejected by abuse.py.",
        source="semantic",
    ),
    _field(
        "audit:request_id",
        INTERNAL,
        pii=False,
        exportable=False,
        retention=AUDIT,
        redaction=KEEP,
        source="semantic",
    ),
    _field(
        "audit:action",
        PUBLIC,
        pii=False,
        exportable=True,
        retention=AUDIT,
        redaction=KEEP,
        note="Allowlisted action name, safe operational metadata.",
        source="semantic",
    ),
    _field(
        "audit:outcome",
        PUBLIC,
        pii=False,
        exportable=True,
        retention=AUDIT,
        redaction=KEEP,
        source="semantic",
    ),
    _field(
        "candidate:guest_name",
        SENSITIVE,
        pii=True,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=DROP,
        note="NOT in the schema. Adding direct guest identity requires owner sign-off.",
        source="semantic",
    ),
    _field(
        "candidate:guest_email",
        SENSITIVE,
        pii=True,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=DROP,
        note="NOT in the schema. Never import or log raw guest email addresses.",
        source="semantic",
    ),
    _field(
        "candidate:guest_phone",
        SENSITIVE,
        pii=True,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=DROP,
        note="NOT in the schema. Never import or log raw guest phone numbers.",
        source="semantic",
    ),
    _field(
        "candidate:guest_id",
        SENSITIVE,
        pii=True,
        exportable=False,
        retention=ANALYTICS_RAW,
        redaction=DROP,
        note="NOT in the schema. A stable guest id would be a direct identifier.",
        source="semantic",
    ),
)

_REGISTRY: Mapping[str, FieldClassification] = MappingProxyType(
    {entry.field: entry for entry in (*MODEL_FIELDS, *SEMANTIC_FIELDS)}
)

_MODEL_SOURCE = Path(__file__).resolve().parent / "models.py"
_COLUMN_RE = re.compile(r"^\s*([a-z][a-z0-9_]*):\s*Mapped\[", re.MULTILINE)


def model_columns() -> tuple[str, ...]:
    """Return real column names read from ``models.py`` without importing it.

    Returns an empty tuple when the source is unavailable (for example, in a
    packaged deployment) so importing this policy module never fails. Tests use
    the result to detect schema drift.
    """
    try:
        source = _MODEL_SOURCE.read_text(encoding="utf-8")
    except OSError:
        return ()
    return tuple(sorted(set(_COLUMN_RE.findall(source))))


def registry_covers_model() -> bool:
    """Return True when every parsed model column has a policy entry."""
    return set(model_columns()) <= set(_REGISTRY)


def all_classifications() -> tuple[FieldClassification, ...]:
    """Return every registry entry (model columns plus semantic classes)."""
    return tuple(_REGISTRY.values())


def _normalize(field: object) -> str:
    return field.strip().lower() if isinstance(field, str) else ""


def classify(field: object) -> FieldClassification:
    """Return the policy for ``field``; unknown fields fail closed.

    The fail-closed entry is sensitive, PII, non-exportable and dropped by
    ``redact_record()``, so a newly added column is safe until it is reviewed.
    """
    name = _normalize(field)
    entry = _REGISTRY.get(name)
    if entry is not None:
        return entry
    return FieldClassification(
        field=name or "<unknown>",
        classification=SENSITIVE,
        pii=True,
        exportable=False,
        retention_category=ANALYTICS_RAW,
        redaction=DROP,
        source="unknown",
        note="No approved policy; treated as potentially sensitive and dropped.",
    )


def exportable_columns() -> tuple[str, ...]:
    """Return sorted model columns allowed in field-level row exports.

    Semantic classes are excluded by design: aggregate metric outputs are
    exported through metric endpoints, not as booking columns. A caller must
    still apply the approved role matrix and single-tenant scope once verified
    identity lands (D1/D2/D3); both are opt-in/off by default.
    """
    return tuple(
        sorted(
            entry.field
            for entry in MODEL_FIELDS
            if entry.exportable and not entry.pii and entry.classification != SENSITIVE
        )
    )


def export_columns(analytical_columns: Sequence[str]) -> tuple[str, ...]:
    """Intersect caller-ordered analytical columns with the approved allowlist.

    ``exportable_columns()`` stays the single source of truth: this helper only
    preserves the caller's deterministic order (for example
    ``repository.ANALYTICAL_COLUMNS``) and drops every column the policy does
    not approve for row-level exposure. The policy is resolved on each call, so
    a change to the registry immediately changes the exported columns.
    """
    allowed = frozenset(exportable_columns())
    return tuple(name for name in analytical_columns if name in allowed)


def _round_value(value: object) -> object | None:
    """Coarsely round a numeric value, or return None for non-numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    return round(value / MONETARY_ROUNDING_STEP) * MONETARY_ROUNDING_STEP


def _hash_value(value: object) -> str:
    """Return a per-process salted digest; the salt is never persisted."""
    text = value if isinstance(value, str) else str(value)
    return hashlib.sha256(f"{_REDACTION_SALT}\0{text}".encode()).hexdigest()


def redact_record(record: Mapping[str, object]) -> dict[str, object]:
    """Apply field-level minimization to one record and return a new dict.

    Unknown keys are dropped. Values are never mutated in place, and no value
    is logged. ``replace`` substitutes a fixed marker; ``hash`` emits only a
    non-durable correlation digest.
    """
    if not isinstance(record, Mapping):
        raise TypeError("record must be a mapping")
    result: dict[str, object] = {}
    for key, value in record.items():
        entry = _REGISTRY.get(_normalize(key)) if isinstance(key, str) else None
        if entry is None:
            continue
        if entry.redaction == KEEP:
            result[key] = value
        elif entry.redaction == REPLACE:
            result[key] = REPLACEMENT_TEXT
        elif entry.redaction == HASH:
            result[key] = _hash_value(value)
        elif entry.redaction == ROUND:
            rounded = _round_value(value)
            if rounded is not None:
                result[key] = rounded
        # DROP (and any unrecognised strategy) omits the field entirely.
    return result


# ---------------------------------------------------------------------------
# Retention policies (PROPOSED — owner sign-off required)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetentionPolicy:
    """Declared retention/deletion rule for one category.

    ``legal_hold`` means a hold MAY suspend deletion for this category; it does
    not activate a hold. No legal-hold workflow is implemented in this module.
    ``retention_days`` is None when deletion is event-driven (rebuild-only).
    """

    category: str
    retention_days: int | None
    deletion_method: str
    legal_hold: bool
    note: str = ""


DELETE_ROWS = "hard_delete_rows"
DELETE_RECORDS = "hard_delete_records"
EXPIRE_THEN_DELETE = "expire_then_hard_delete"
REBUILD_ONLY = "rebuild_only"

RETENTION_POLICIES: Mapping[str, RetentionPolicy] = MappingProxyType(
    {
        ANALYTICS_RAW: RetentionPolicy(
            category=ANALYTICS_RAW,
            retention_days=1095,
            deletion_method=DELETE_ROWS,
            legal_hold=True,
            note="Proposed 3 years from ingestion timestamp; then hard-delete rows.",
        ),
        FEEDBACK: RetentionPolicy(
            category=FEEDBACK,
            retention_days=180,
            deletion_method=DELETE_RECORDS,
            legal_hold=True,
            note="Applies to comment and linkage metadata; redaction is separate.",
        ),
        AUDIT: RetentionPolicy(
            category=AUDIT,
            retention_days=365,
            deletion_method=DELETE_RECORDS,
            legal_hold=True,
            note="Audit lines carry hashes only; rotate and hard-delete after expiry.",
        ),
        SESSIONS: RetentionPolicy(
            category=SESSIONS,
            retention_days=30,
            deletion_method=EXPIRE_THEN_DELETE,
            legal_hold=False,
            note=(
                "Upper bound for any persisted session metadata; in-memory sessions "
                "expire sooner via SESSION_TTL_MINUTES and can be deleted explicitly."
            ),
        ),
        DERIVED_INDEXES: RetentionPolicy(
            category=DERIVED_INDEXES,
            retention_days=None,
            deletion_method=REBUILD_ONLY,
            legal_hold=False,
            note="No time-based retention: discard artifacts and rebuild from source.",
        ),
    }
)


def retention_policy(category: object) -> RetentionPolicy:
    """Return the proposed policy for ``category``; reject unknown categories."""
    name = _normalize(category)
    policy = RETENTION_POLICIES.get(name)
    if policy is None:
        raise ValueError(
            f"Unknown retention category {name!r}; expected one of {RETENTION_CATEGORIES}"
        )
    return policy


# ---------------------------------------------------------------------------
# Managed-secrets hand-off (report only; no credential storage)
# ---------------------------------------------------------------------------

# Settings whose values must be injected from a secret manager, never committed.
# DATABASE_PASSWORD is mandatory; the feedback salt is recommended so hashed
# correlation keys stay comparable across restarts. No API-key setting exists
# yet because only the local Ollama provider is implemented (ADR-0006).
SECRET_SETTINGS: tuple[str, ...] = ("DATABASE_PASSWORD", "FEEDBACK_SESSION_SALT")
REQUIRED_SECRET_SETTINGS: tuple[str, ...] = ("DATABASE_PASSWORD",)

# Heuristic markers of values copied from config defaults or .env.example. This
# is a detection aid, not a password-strength check.
_PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "changeme",
    "change-me",
    "change_me",
    "your_",
    "your-",
    "placeholder",
    "example",
    "dummy",
    "sample",
    "todo",
    "<",
    ">",
)


def looks_like_placeholder(value: object) -> bool:
    """Return True when an env value resembles a documented placeholder.

    Only the boolean is returned; the value is never logged or stored here.
    """
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower()
    return bool(normalized) and any(marker in normalized for marker in _PLACEHOLDER_MARKERS)


@dataclass(frozen=True)
class SecretPolicyReport:
    """Names-only result of a secret-policy check (never contains values)."""

    secret_settings: tuple[str, ...]
    env_present: tuple[str, ...]
    env_missing: tuple[str, ...]
    placeholders: tuple[str, ...]
    required_settings: tuple[str, ...]

    @property
    def valid(self) -> bool:
        """True when required values are injected and none looks committed."""
        return not self.placeholders and all(
            name in self.env_present for name in self.required_settings
        )


def secret_policy(environ: Mapping[str, str] | None = None) -> SecretPolicyReport:
    """Check env-injected secret values without reading files or logging values.

    ``environ`` defaults to ``os.environ``. Only values already provided by the
    environment (normally injected by a secret manager) are inspected: this
    function does not fall back to ``config.py`` defaults or open a ``.env``
    file, so an unset secret is reported as missing. The report contains setting
    names only; callers must not print raw values either.
    """
    source: Mapping[str, str] = os.environ if environ is None else environ
    present: list[str] = []
    missing: list[str] = []
    placeholders: list[str] = []
    for name in SECRET_SETTINGS:
        value = source.get(name)
        if value is None or not value.strip():
            missing.append(name)
            continue
        present.append(name)
        if looks_like_placeholder(value):
            placeholders.append(name)
    return SecretPolicyReport(
        secret_settings=SECRET_SETTINGS,
        env_present=tuple(present),
        env_missing=tuple(missing),
        placeholders=tuple(placeholders),
        required_settings=REQUIRED_SECRET_SETTINGS,
    )
