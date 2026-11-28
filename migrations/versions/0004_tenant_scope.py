"""Add nullable tenant scope columns to ``hotel_bookings``.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-26

PROVISIONAL SCHEMA PREPARATION — NOT tenant isolation. The ``default``
server_default is a compatibility value for existing single-tenant rows; it is
not a verified scope and must never be accepted as an authorization decision.
ADR-0003 decided single-tenant v1 (D3, 2026-11-26): multi-tenancy is out of
scope. The identifier format and claim owner are future implementation inputs
that require a new/superseding ADR before these columns are used as mandatory
query predicates.

Both columns are nullable so datasets imported before this revision remain
valid. The composite index supports the mandatory ``tenant_id`` (left prefix)
and optional ``tenant_id + property_id`` predicates that tenant-aware reads
will apply; without it every scoped analytical query would scan the table.
The connection URL is supplied by ``migrations/env.py`` from env-based
settings; there are no hardcoded credentials or URLs here.

Model sync: ``backend/models.py`` declares the same ``tenant_id`` and
``property_id`` nullable String columns with ``server_default="default"`` and
the ``ix_hotel_bookings_tenant_property`` index so ``Base.metadata`` matches
this migration. Repository reads remain unscoped until a new ADR reopens D3.
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TABLE_NAME = "hotel_bookings"
DEFAULT_TENANT = "default"

# (column name, provisional server default) in the order upgrade() adds them.
SCOPE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("tenant_id", DEFAULT_TENANT),
    ("property_id", DEFAULT_TENANT),
)

INDEX_NAME = "ix_hotel_bookings_tenant_property"
INDEX_COLUMNS: tuple[str, ...] = ("tenant_id", "property_id")


def upgrade() -> None:
    """Add both nullable scope columns and the composite lookup index."""
    for name, server_default in SCOPE_COLUMNS:
        op.add_column(
            TABLE_NAME,
            sa.Column(name, sa.String(), nullable=True, server_default=server_default),
        )
    op.create_index(INDEX_NAME, TABLE_NAME, list(INDEX_COLUMNS), unique=False)


def downgrade() -> None:
    """Drop the index, then the columns added by ``upgrade()`` in reverse."""
    op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
    for name, _server_default in reversed(SCOPE_COLUMNS):
        op.drop_column(TABLE_NAME, name)
