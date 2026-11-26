"""PostgreSQL-backed tests for the real booking schema and seed validation.

These tests need ``TEST_DATABASE_URL`` (see the README). The engine fixture
creates and drops the tables from ``backend.models`` for each test, so a
developer's or CI's test database is never left with fixture rows behind.
"""

from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import inspect, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import seed
from models import HotelBooking

_EXPECTED_INDEXES = {
    "ix_hotel_bookings_arrival_date_year",
    "ix_hotel_bookings_arrival_date_month",
    "ix_hotel_bookings_hotel",
    "ix_hotel_bookings_country",
    "ix_hotel_bookings_year_month",
}
_EXPECTED_CHECKS = {
    "ck_hotel_bookings_is_canceled",
    "ck_hotel_bookings_adr_nonnegative",
    "ck_hotel_bookings_stays_nonnegative",
}


@pytest.mark.integration
def test_booking_constraints_and_indexes_work_against_real_schema(test_engine) -> None:
    """Model columns, named CHECK constraints, and indexes must exist and hold."""
    inspector = inspect(test_engine)
    columns = {column["name"] for column in inspector.get_columns("hotel_bookings")}
    assert set(HotelBooking.__table__.columns.keys()) <= columns

    checks = {
        check["name"] for check in inspector.get_check_constraints("hotel_bookings")
    }
    assert _EXPECTED_CHECKS <= checks

    indexes = {index["name"] for index in inspector.get_indexes("hotel_bookings")}
    assert _EXPECTED_INDEXES <= indexes

    bookings = [
        HotelBooking(
            hotel="City Hotel",
            is_canceled=0,
            lead_time=10,
            arrival_date_year=2017,
            arrival_date_month="July",
            arrival_date_day_of_month=3,
            adr=Decimal("120.50"),
            stays_in_week_nights=3,
            stays_in_weekend_nights=1,
            country="PRT",
            revenue=Decimal("482.00"),
        ),
        HotelBooking(
            hotel="Resort Hotel",
            is_canceled=1,
            lead_time=20,
            arrival_date_year=2017,
            arrival_date_month="July",
            adr=Decimal("200.00"),
            stays_in_week_nights=2,
            stays_in_weekend_nights=2,
            country="GBR",
            revenue=Decimal("800.00"),
        ),
        HotelBooking(
            hotel="City Hotel",
            is_canceled=0,
            arrival_date_year=2016,
            arrival_date_month="January",
            adr=Decimal("90.00"),
            stays_in_week_nights=1,
            stays_in_weekend_nights=0,
            country="ESP",
            revenue=Decimal("90.00"),
        ),
    ]
    with Session(test_engine) as session:
        session.add_all(bookings)
        session.commit()

        july_2017 = session.scalars(
            select(HotelBooking).where(
                HotelBooking.arrival_date_year == 2017,
                HotelBooking.arrival_date_month == "July",
            )
        ).all()
        assert len(july_2017) == 2
        assert {row.hotel for row in july_2017} == {"City Hotel", "Resort Hotel"}

        city_hotels = session.scalars(
            select(HotelBooking).where(HotelBooking.hotel == "City Hotel")
        ).all()
        assert {row.arrival_date_year for row in city_hotels} == {2016, 2017}

    # Raw inserts bypass ORM validation, so rejection proves the database's
    # CHECK constraints (not just application code) enforce the schema.
    invalid_canceled = (
        "INSERT INTO hotel_bookings (hotel, is_canceled) VALUES ('City Hotel', 2)"
    )
    with pytest.raises(IntegrityError) as exc_info:
        with test_engine.begin() as connection:
            connection.execute(text(invalid_canceled))
    assert "ck_hotel_bookings_is_canceled" in str(exc_info.value)

    for invalid_row in (
        "INSERT INTO hotel_bookings (hotel, is_canceled, adr) "
        "VALUES ('City Hotel', 0, -1.00)",
        "INSERT INTO hotel_bookings (hotel, is_canceled, stays_in_week_nights) "
        "VALUES ('Resort Hotel', 1, -1)",
    ):
        with pytest.raises(IntegrityError):
            with test_engine.begin() as connection:
                connection.execute(text(invalid_row))


@pytest.mark.integration
def test_seed_prepare_rows_derives_revenue_and_skips_invalid_rows(
    test_engine, tmp_path: Path
) -> None:
    """The CSV helper validates rows and derives revenue before any DB write."""
    csv_path = tmp_path / "seed_bookings.csv"
    csv_path.write_text(
        "hotel,is_canceled,lead_time,arrival_date_year,arrival_date_month,"
        "stays_in_week_nights,stays_in_weekend_nights,adr,country\n"
        "City Hotel,0,10,2017,July,3,1,120.50,PRT\n"
        "Resort Hotel,1,,2017,July,2,2,200.00,GBR\n"
        "City Hotel,2,5,2017,August,1,1,90.00,ESP\n"
        "Resort Hotel,0,7,2016,January,-1,1,150.00,FRA\n",
        encoding="utf-8",
    )

    # Only the validation helper is exercised: no CLI run against the real DB.
    records, rows_read, rows_skipped = seed.prepare_rows(csv_path)

    assert rows_read == 4
    assert rows_skipped == 2
    assert len(records) == 2
    assert all(record["is_canceled"] in (0, 1) for record in records)
    assert all(record["adr"] is None or record["adr"] >= 0 for record in records)

    by_hotel = {record["hotel"]: record for record in records}
    # No revenue column in the CSV: adr x (week + weekend stays).
    assert by_hotel["City Hotel"]["revenue"] == pytest.approx(482.00)
    assert by_hotel["Resort Hotel"]["revenue"] == pytest.approx(800.00)
    assert by_hotel["Resort Hotel"]["lead_time"] is None  # blank -> SQL NULL

    # The validated records also load into the real table without violation.
    with test_engine.begin() as connection:
        connection.execute(insert(HotelBooking.__table__), records)
    with test_engine.connect() as connection:
        stored = connection.execute(text("SELECT COUNT(*) FROM hotel_bookings"))
        assert stored.scalar_one() == len(records)
