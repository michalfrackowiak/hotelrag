"""Add composite indexes for the filtered/grouped analytics reads.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-25

The three indexes mirror the query patterns documented in
``docs/PERFORMANCE.md`` (hotel + period, country + year, cancellation + year).
Names are declared once here so ``upgrade()`` and ``downgrade()`` cannot drift;
``backend/models.py`` declares the same names. Only these indexes are added or
dropped: the table, its columns, constraints and the 0001 indexes are untouched.

The connection URL is supplied by migrations/env.py from env-based settings;
there are no hardcoded credentials or URLs in this migration.
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLE_NAME = "hotel_bookings"

# (stable index name, indexed columns) in the order upgrade() creates them.
PERFORMANCE_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "ix_hotel_bookings_hotel_year_month",
        ("hotel", "arrival_date_year", "arrival_date_month"),
    ),
    ("ix_hotel_bookings_country_year", ("country", "arrival_date_year")),
    ("ix_hotel_bookings_canceled_year", ("is_canceled", "arrival_date_year")),
)


def upgrade() -> None:
    """Create the composite indexes; no table or constraint changes."""
    for name, columns in PERFORMANCE_INDEXES:
        op.create_index(name, TABLE_NAME, list(columns), unique=False)


def downgrade() -> None:
    """Drop exactly the indexes created by ``upgrade()``, in reverse order."""
    for name, _columns in reversed(PERFORMANCE_INDEXES):
        op.drop_index(name, table_name=TABLE_NAME)
