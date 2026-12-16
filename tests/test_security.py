"""The SQL guard and data-access rules.

The defence is structural, so these tests poke at the structure: the validator,
the read-only connection, parameter binding and the column policy.
"""
from __future__ import annotations

import sqlite3

import pytest

import database
from database import (
    MAX_ROWS,
    UnsafeSQLError,
    get_adapter,
    run_query,
    validate_readonly_sql,
)


@pytest.mark.parametrize("sql", [
    "INSERT INTO sales_daily (covers) VALUES (1)",
    "UPDATE sales_daily SET net_sales = 0",
    "DELETE FROM sales_daily",
    "DROP TABLE sales_daily",
    "ALTER TABLE sales_daily ADD COLUMN x TEXT",
    "CREATE TABLE evil (id INT)",
    "ATTACH DATABASE 'other.db' AS other",
    "PRAGMA table_info(sales_daily)",
    "VACUUM",
])
def test_write_and_ddl_statements_are_rejected(sql):
    with pytest.raises(UnsafeSQLError):
        validate_readonly_sql(sql)


def test_stacked_statements_are_rejected():
    with pytest.raises(UnsafeSQLError):
        validate_readonly_sql("SELECT 1 FROM sales_daily; DROP TABLE sales_daily")


def test_comment_smuggling_is_rejected():
    with pytest.raises(UnsafeSQLError):
        validate_readonly_sql(
            "SELECT 1 FROM sales_daily -- harmless\n; DELETE FROM sales_daily"
        )


def test_tables_outside_the_allow_list_are_rejected():
    with pytest.raises(UnsafeSQLError) as exc:
        validate_readonly_sql("SELECT * FROM sqlite_master")
    assert "allow-list" in str(exc.value)


def test_a_table_that_is_not_in_the_warehouse_is_rejected():
    """The allow-list is the boundary, not whatever happens to exist."""
    with pytest.raises(UnsafeSQLError):
        validate_readonly_sql("SELECT * FROM employees")


def test_select_and_cte_queries_are_allowed():
    validate_readonly_sql("SELECT SUM(net_sales) FROM sales_daily")
    validate_readonly_sql(
        "WITH daily AS (SELECT business_date, SUM(net_sales) v FROM sales_daily "
        "GROUP BY 1) SELECT AVG(v) FROM daily"
    )


# ------------------------------------------------------------- column policy

def test_a_never_column_cannot_be_selected(monkeypatch):
    monkeypatch.setattr(database, "RESTRICTED_COLUMNS", {"restaurants.seat_count": "never"})
    with pytest.raises(UnsafeSQLError) as exc:
        validate_readonly_sql("SELECT seat_count FROM restaurants")
    assert "restricted column" in str(exc.value)


def test_an_aggregate_only_column_is_blocked_bare_and_allowed_in_an_aggregate(monkeypatch):
    monkeypatch.setattr(
        database, "RESTRICTED_COLUMNS", {"labor_daily.labor_cost": "aggregate_only"}
    )
    with pytest.raises(UnsafeSQLError):
        validate_readonly_sql("SELECT labor_cost FROM labor_daily")
    with pytest.raises(UnsafeSQLError):
        validate_readonly_sql("SELECT ROUND(labor_cost, 2) FROM labor_daily")
    # Aggregates pass, including inside an expression.
    validate_readonly_sql("SELECT SUM(labor_cost) FROM labor_daily")
    validate_readonly_sql("SELECT SUM(labor_cost / labor_hours) FROM labor_daily")


def test_the_current_policy_is_empty_because_the_feeds_hold_no_personal_data():
    assert database.RESTRICTED_COLUMNS == {}


# --------------------------------------------------------------- execution

def test_run_query_refuses_to_execute_a_write():
    with pytest.raises(UnsafeSQLError):
        run_query("DELETE FROM sales_daily")


def test_the_connection_itself_is_read_only():
    """Even if the validator were bypassed, the driver refuses to write."""
    conn = get_adapter().connect(readonly=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM sales_daily")
    finally:
        conn.close()


def test_user_values_are_bound_not_interpolated():
    """A SQL payload passed as a value stays a value."""
    result = run_query(
        "SELECT COUNT(*) AS c FROM sales_daily WHERE business_date = :d",
        {"d": "2026-09-01'; DROP TABLE sales_daily; --"},
    )
    assert result.first["c"] == 0
    assert run_query("SELECT COUNT(*) AS c FROM sales_daily").first["c"] > 0


def test_row_cap_is_applied():
    result = run_query("SELECT movement_id FROM inventory_movements", max_rows=50)
    assert result.row_count == 50
    assert result.truncated is True


def test_queries_report_their_source_tables():
    result = run_query(
        "SELECT SUM(s.net_sales) AS v FROM sales_daily s "
        "JOIN restaurants r ON r.restaurant_id = s.restaurant_id"
    )
    assert set(result.source_tables) == {"sales_daily", "restaurants"}


def test_evidence_payload_is_complete():
    evidence = run_query(
        "SELECT SUM(net_sales) AS v FROM sales_daily WHERE business_date = :d",
        {"d": "2026-10-25"},
    ).evidence()
    for key in ("sql", "parameters", "row_count", "duration_ms", "source_tables"):
        assert key in evidence
    assert evidence["parameters"] == {"d": "2026-10-25"}


def test_default_row_cap_is_sane():
    assert MAX_ROWS <= 10_000
