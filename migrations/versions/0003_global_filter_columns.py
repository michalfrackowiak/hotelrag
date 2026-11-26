"""Add the optional columns used by the global analytics filters.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-26

``market_segment`` powers the segment filter/comparison; ``dataset_version``
lets a view pin the imported source version. Both are nullable so rows written
before this migration (or by imports without those fields) stay valid. New rows
get ``dev`` as the dataset version, matching the model and application settings.
The connection URL is supplied by migrations/env.py from env-based settings;
there are no hardcoded credentials or URLs in this migration.
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TABLE_NAME = "hotel_bookings"


def upgrade() -> None:
    """Add both nullable filter columns; leave constraints/indexes untouched."""
    op.add_column(
        TABLE_NAME,
        sa.Column("market_segment", sa.String(), nullable=True),
    )
    op.add_column(
        TABLE_NAME,
        sa.Column(
            "dataset_version",
            sa.String(),
            nullable=True,
            server_default="dev",
        ),
    )


def downgrade() -> None:
    """Drop exactly the columns added by ``upgrade()``, in reverse order."""
    op.drop_column(TABLE_NAME, "dataset_version")
    op.drop_column(TABLE_NAME, "market_segment")
