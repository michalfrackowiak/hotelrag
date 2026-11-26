"""Create the hotel_bookings table, its constraints, and indexes.

Revision ID: 0001
Revises:
Create Date: 2026-11-25

The connection URL is provided by migrations/env.py from env-based settings;
there are no hardcoded credentials or URLs in this migration.
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table with CHECK constraints, then add its indexes."""
    op.create_table(
        "hotel_bookings",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("hotel", sa.String(), nullable=False),
        sa.Column("is_canceled", sa.Integer(), nullable=False),
        sa.Column("lead_time", sa.Integer(), nullable=True),
        sa.Column("arrival_date_year", sa.Integer(), nullable=True),
        sa.Column("arrival_date_month", sa.String(), nullable=True),
        # Not present in the cleaned CSV, so it stays nullable.
        sa.Column("arrival_date_day_of_month", sa.Integer(), nullable=True),
        sa.Column("adr", sa.Numeric(precision=10, scale=2), nullable=True),
        sa.Column("stays_in_week_nights", sa.Integer(), nullable=True),
        sa.Column("stays_in_weekend_nights", sa.Integer(), nullable=True),
        sa.Column("country", sa.String(), nullable=True),
        sa.Column("revenue", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.CheckConstraint("is_canceled IN (0, 1)", name="ck_hotel_bookings_is_canceled"),
        sa.CheckConstraint("adr >= 0", name="ck_hotel_bookings_adr_nonnegative"),
        sa.CheckConstraint(
            "stays_in_week_nights >= 0 AND stays_in_weekend_nights >= 0",
            name="ck_hotel_bookings_stays_nonnegative",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_hotel_bookings_arrival_date_year",
        "hotel_bookings",
        ["arrival_date_year"],
        unique=False,
    )
    op.create_index(
        "ix_hotel_bookings_arrival_date_month",
        "hotel_bookings",
        ["arrival_date_month"],
        unique=False,
    )
    op.create_index("ix_hotel_bookings_hotel", "hotel_bookings", ["hotel"], unique=False)
    op.create_index("ix_hotel_bookings_country", "hotel_bookings", ["country"], unique=False)
    op.create_index(
        "ix_hotel_bookings_year_month",
        "hotel_bookings",
        ["arrival_date_year", "arrival_date_month"],
        unique=False,
    )


def downgrade() -> None:
    """Reverse upgrade(): drop indexes, then the table (and its constraints)."""
    op.drop_index("ix_hotel_bookings_year_month", table_name="hotel_bookings")
    op.drop_index("ix_hotel_bookings_country", table_name="hotel_bookings")
    op.drop_index("ix_hotel_bookings_hotel", table_name="hotel_bookings")
    op.drop_index("ix_hotel_bookings_arrival_date_month", table_name="hotel_bookings")
    op.drop_index("ix_hotel_bookings_arrival_date_year", table_name="hotel_bookings")
    # The named CHECK constraints are removed together with the table.
    op.drop_table("hotel_bookings")
