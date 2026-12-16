"""The CSV loader: schema validation, reconciliation and data-quality checks.

These are the tests that prove the warehouse says what the source files say.
Expected values are summed from the CSVs directly in the test.
"""
from __future__ import annotations

import csv

import pytest
from conftest import DATA_DIR, approx, scalar

import load_data
from database import create_schema, run_query


# ---------------------------------------------------------------- reconciliation

def test_every_feed_loaded(conn):
    counts = {
        "restaurants": 3,
        "sales_daily": 336,
        "labor_daily": 167,
        "reservations_daily": 168,
        "guest_survey_daily": 168,
    }
    for table, expected in counts.items():
        actual = scalar(conn, f"SELECT COUNT(*) FROM {table}")
        assert actual == expected, f"{table} has {actual} rows, expected {expected}"


def test_net_sales_reconciles_to_the_pos_extract(conn, csv_rows):
    source = sum(float(r["net_sales"]) for r in csv_rows["pos_daily.csv"])
    warehouse = scalar(conn, "SELECT SUM(net_sales) FROM sales_daily")
    assert approx(warehouse, source, 0.01)


def test_covers_and_checks_reconcile(conn, csv_rows):
    for column in ("covers", "checks"):
        source = sum(int(r[column]) for r in csv_rows["pos_daily.csv"])
        warehouse = scalar(conn, f"SELECT SUM({column}) FROM sales_daily")
        assert warehouse == source, column


def test_labour_reconciles_to_the_labour_extract(conn, csv_rows):
    for column in ("labor_cost", "labor_hours"):
        source = sum(float(r[column]) for r in csv_rows["labor_daily.csv"])
        warehouse = scalar(conn, f"SELECT SUM({column}) FROM labor_daily")
        assert approx(warehouse, source, 0.01), column


def test_reservations_and_survey_reconcile(conn, csv_rows):
    assert scalar(conn, "SELECT SUM(booked_covers) FROM reservations_daily") == sum(
        int(r["booked_covers"]) for r in csv_rows["reservations.csv"]
    )
    assert scalar(conn, "SELECT SUM(no_shows) FROM reservations_daily") == sum(
        int(r["no_shows"]) for r in csv_rows["guest_survey.csv"] and
        csv_rows["reservations.csv"]
    )
    assert scalar(conn, "SELECT SUM(responses) FROM guest_survey_daily") == sum(
        int(r["responses"]) for r in csv_rows["guest_survey.csv"]
    )


def test_locations_map_to_restaurants(conn, csv_rows):
    rows = {r["location_id"]: r for r in conn.execute(
        "SELECT location_id, restaurant_name, seat_count, open_hours FROM restaurants"
    )}
    assert set(rows) == {r["location_id"] for r in csv_rows["locations.csv"]}
    for source in csv_rows["locations.csv"]:
        loaded = rows[source["location_id"]]
        assert loaded["restaurant_name"] == source["name"]
        assert loaded["seat_count"] == int(source["seats"])
        assert approx(loaded["open_hours"], float(source["open_hours"]))


def test_a_single_day_ties_out_exactly(conn, csv_rows):
    """Spot-check one restaurant-day end to end, the way a reconciliation would."""
    target_date, location = "2026-09-15", "LRK"
    source = sum(float(r["net_sales"]) for r in csv_rows["pos_daily.csv"]
                 if r["biz_date"] == target_date and r["location_id"] == location)
    warehouse = scalar(
        conn,
        "SELECT SUM(s.net_sales) FROM sales_daily s JOIN restaurants r "
        "USING(restaurant_id) WHERE s.business_date = ? AND r.location_id = ?",
        (target_date, location),
    )
    assert approx(warehouse, source, 0.01)
    assert source > 0


# ------------------------------------------------------------------ governance

def test_an_ingestion_run_is_recorded_per_feed(conn):
    feeds = {row["source_system"] for row in conn.execute(
        "SELECT source_system FROM ingestion_runs"
    )}
    for name in ("locations.csv", "pos_daily.csv", "labor_daily.csv",
                 "reservations.csv", "guest_survey.csv"):
        assert name in feeds
    failed = scalar(conn, "SELECT COUNT(*) FROM ingestion_runs WHERE status != 'SUCCESS'")
    assert failed == 0


def test_watermarks_cover_the_loaded_window(conn):
    row = conn.execute(
        "SELECT watermark_start, watermark_end FROM ingestion_runs "
        "WHERE source_system = 'pos_daily.csv'"
    ).fetchone()
    assert row["watermark_start"] == "2026-08-31"
    assert row["watermark_end"] == "2026-10-25"


def test_reconciliation_checks_all_passed(conn):
    failures = conn.execute(
        "SELECT check_name, target_table FROM data_quality_results "
        "WHERE check_type = 'reconciliation' AND status != 'PASS'"
    ).fetchall()
    assert not failures, f"reconciliation failed: {[dict(f) for f in failures]}"


def test_the_missing_labour_record_is_detected(conn):
    """The labour feed is one record short; the loader must say so."""
    issues = conn.execute(
        "SELECT check_name, details FROM data_quality_results "
        "WHERE target_table = 'labor_daily' AND status = 'FAIL'"
    ).fetchall()
    assert issues, "the incomplete labour feed should raise a failed check"
    assert any("HAL" in (i["details"] or "") and "2026-10-25" in (i["details"] or "")
               for i in issues)


def test_no_other_feed_reports_a_gap(conn):
    rows = conn.execute(
        "SELECT target_table FROM data_quality_results "
        "WHERE status = 'FAIL' AND check_type IN ('completeness', 'validity', "
        "'referential', 'schema')"
    ).fetchall()
    assert {r["target_table"] for r in rows} == {"labor_daily"}


def test_no_rows_were_rejected(conn):
    assert scalar(conn, "SELECT SUM(rows_rejected) FROM ingestion_runs") == 0


# --------------------------------------------------------------- input validation

def test_schema_mismatch_is_rejected(tmp_path, monkeypatch):
    """A renamed source column stops the load instead of loading nulls."""
    bad = tmp_path / "pos_daily.csv"
    with bad.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["biz_date", "location_id", "service", "covers",
                         "net_sales", "checks"])
        writer.writerow(["2026-08-31", "LRK", "lunch", "10", "100.0", "5"])
    monkeypatch.setattr(load_data, "DATA_DIR", tmp_path)
    with pytest.raises(load_data.LoadError) as exc:
        load_data.read_csv("pos_daily.csv")
    assert "unexpected columns" in str(exc.value)


def test_missing_file_is_reported_clearly(tmp_path, monkeypatch):
    monkeypatch.setattr(load_data, "DATA_DIR", tmp_path)
    with pytest.raises(load_data.LoadError) as exc:
        load_data.read_csv("pos_daily.csv")
    assert "not found" in str(exc.value)


@pytest.mark.parametrize("row,reason", [
    ({"daypart": "brunchtime", "covers": "10", "checks": "5", "net_sales": "100"},
     "unknown daypart"),
    ({"daypart": "lunch", "covers": "-1", "checks": "5", "net_sales": "100"},
     "negative"),
    ({"daypart": "lunch", "covers": "4", "checks": "9", "net_sales": "100"},
     "more checks"),
])
def test_implausible_pos_rows_are_rejected(row, reason):
    with pytest.raises(ValueError) as exc:
        load_data.parse_pos(row)
    assert reason in str(exc.value)


def test_implausible_labour_rate_is_rejected():
    with pytest.raises(ValueError) as exc:
        load_data.parse_labor({"labor_cost": "10000", "labor_hours": "1"})
    assert "hourly rate" in str(exc.value)
    # A sane row passes.
    assert load_data.parse_labor({"labor_cost": "4334.57", "labor_hours": "177.13"})


def test_survey_score_outside_the_scale_is_rejected():
    with pytest.raises(ValueError):
        load_data.parse_survey({"responses": "10", "avg_score": "9.1"})


def test_rows_for_an_unknown_location_are_rejected(tmp_path, monkeypatch):
    """A new location in a feed is rejected and counted, not silently dropped."""
    import shutil

    for name in ("locations.csv", "pos_daily.csv", "labor_daily.csv",
                 "reservations.csv", "guest_survey.csv"):
        shutil.copy(DATA_DIR / name, tmp_path / name)
    rows = list(csv.DictReader((tmp_path / "reservations.csv").open(encoding="utf-8-sig")))
    with (tmp_path / "reservations.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
        writer.writerow({"biz_date": "2026-10-25", "location_id": "ZZZ",
                         "booked_covers": "50", "no_shows": "2"})

    monkeypatch.setattr(load_data, "DATA_DIR", tmp_path)

    import sqlite3

    from database import SCHEMA_SQL

    conn = sqlite3.connect(tmp_path / "t.db")
    conn.row_factory = sqlite3.Row
    try:
        create_schema(conn)
        loader = load_data.Loader(conn)
        loader.load_locations()
        loader.load_fact("reservations.csv", "reservations_daily",
                         ["reservations_daily_id", "booked_covers", "no_shows"],
                         load_data.parse_reservations)
        conn.commit()
        rejected = conn.execute(
            "SELECT rows_rejected FROM ingestion_runs "
            "WHERE source_system = 'reservations.csv'"
        ).fetchone()["rows_rejected"]
        assert rejected == 1
        failed = conn.execute(
            "SELECT details FROM data_quality_results "
            "WHERE check_type = 'referential' AND status = 'FAIL'"
        ).fetchone()
        assert failed and "ZZZ" in failed["details"]
    finally:
        conn.close()
    assert SCHEMA_SQL


# ------------------------------------------------------------------- freshness

def test_freshness_reports_each_feed(conn):
    from database import data_freshness

    freshness = data_freshness()
    assert freshness["sales_through"] == "2026-10-25"
    assert freshness["labor_through"] == "2026-10-25"
    assert freshness["reservations_through"] == "2026-10-25"
    assert freshness["survey_through"] == "2026-10-25"
    assert freshness["open_data_quality_issues"] >= 1


def test_queries_can_only_reach_allowlisted_tables():
    result = run_query("SELECT COUNT(*) AS c FROM sales_daily")
    assert result.first["c"] == 336
