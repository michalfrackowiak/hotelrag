"""SQLAlchemy 2.x declarative models for the hotel booking database.

The schema declared here is the single source of truth for the Alembic
migrations in ``migrations/versions/`` (0001 creates the table, 0002 adds
performance indexes, 0003 adds the optional global-filter columns and 0004 adds
provisional tenant columns). Column names and types match
``Datasets/hotel_bookings_cleaned.csv`` and the analytics/RAG queries that read
the ``hotel_bookings`` table. Migration 0004 is schema preparation only (D3):
the scope columns below stay nullable with a compatibility default and are not
used as query predicates or authorization decisions.
"""

from decimal import Decimal

from sqlalchemy import CheckConstraint, Index, Integer, Numeric, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Declarative base shared by all hotel database models."""


class HotelBooking(Base):
    """A single hotel booking used by both analytics and RAG insights."""

    __tablename__ = "hotel_bookings"

    # Named constraints/indexes keep the migration and the model in sync.
    __table_args__ = (
        CheckConstraint("is_canceled IN (0, 1)", name="ck_hotel_bookings_is_canceled"),
        CheckConstraint("adr >= 0", name="ck_hotel_bookings_adr_nonnegative"),
        CheckConstraint(
            "stays_in_week_nights >= 0 AND stays_in_weekend_nights >= 0",
            name="ck_hotel_bookings_stays_nonnegative",
        ),
        Index("ix_hotel_bookings_arrival_date_year", "arrival_date_year"),
        Index("ix_hotel_bookings_arrival_date_month", "arrival_date_month"),
        Index("ix_hotel_bookings_hotel", "hotel"),
        Index("ix_hotel_bookings_country", "country"),
        Index("ix_hotel_bookings_year_month", "arrival_date_year", "arrival_date_month"),
        # Composite indexes for the filtered/grouped reads documented in
        # docs/PERFORMANCE.md. Names are mirrored by migration 0002.
        Index(
            "ix_hotel_bookings_hotel_year_month",
            "hotel",
            "arrival_date_year",
            "arrival_date_month",
        ),
        Index("ix_hotel_bookings_country_year", "country", "arrival_date_year"),
        Index("ix_hotel_bookings_canceled_year", "is_canceled", "arrival_date_year"),
        # Provisional schema prep from migration 0004 (D3). Present so
        # Base.metadata matches the live schema; NOT used for scoping yet.
        Index("ix_hotel_bookings_tenant_property", "tenant_id", "property_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hotel: Mapped[str] = mapped_column(String, nullable=False)
    is_canceled: Mapped[int] = mapped_column(Integer, nullable=False)
    lead_time: Mapped[int | None] = mapped_column(Integer, nullable=True)
    arrival_date_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    arrival_date_month: Mapped[str | None] = mapped_column(String, nullable=True)
    arrival_date_day_of_month: Mapped[int | None] = mapped_column(Integer, nullable=True)
    adr: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    stays_in_week_nights: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stays_in_weekend_nights: Mapped[int | None] = mapped_column(Integer, nullable=True)
    country: Mapped[str | None] = mapped_column(String, nullable=True)
    revenue: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    # Optional global-filter columns. Both stay nullable so datasets imported
    # before 0003 (or without these fields) remain valid; new rows default to
    # the same "dev" version used by settings.DATASET_VERSION.
    market_segment: Mapped[str | None] = mapped_column(String, nullable=True)
    dataset_version: Mapped[str | None] = mapped_column(
        String, nullable=True, default="dev", server_default="dev"
    )
    # Migration 0004 tenant-scope schema prep. Nullable with a compatibility
    # server default so pre-0004 rows stay valid; tenant isolation stays a
    # deferred decision (D3), so no repository code filters on these columns.
    tenant_id: Mapped[str | None] = mapped_column(String, nullable=True, server_default="default")
    property_id: Mapped[str | None] = mapped_column(String, nullable=True, server_default="default")
