"""Agent 1 numerical correctness.

Each expected value is recomputed independently - from the source CSV files or
with SQL written directly in the test - then compared with what the application
returns.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from conftest import approx, scalar

import analytics
from analytics import Period, parse_period


def period_of(latest_day: str, days: int = 1) -> Period:
    end = date.fromisoformat(latest_day)
    return Period(end - timedelta(days=days - 1), end, f"last {days} days")


def test_latest_business_date_matches_the_pos_feed(conn, latest_day):
    assert analytics.latest_business_date().isoformat() == latest_day
    assert latest_day == "2026-10-25"


def test_net_sales_match_the_source_extract(csv_rows, latest_day):
    expected = sum(float(r["net_sales"]) for r in csv_rows["pos_daily.csv"]
                   if r["biz_date"] == latest_day)
    insight = analytics.sales_insight([], period_of(latest_day))
    assert approx(insight.metric("net_sales").value, expected, 0.01)


def test_checks_covers_and_average_check(csv_rows, latest_day):
    rows = [r for r in csv_rows["pos_daily.csv"] if r["biz_date"] == latest_day]
    checks = sum(int(r["checks"]) for r in rows)
    covers = sum(int(r["covers"]) for r in rows)
    net = sum(float(r["net_sales"]) for r in rows)

    insight = analytics.sales_insight([], period_of(latest_day))
    assert insight.metric("checks").value == checks
    assert insight.metric("covers").value == covers
    assert approx(insight.metric("average_check").value, net / checks, 0.005)
    assert approx(insight.metric("sales_per_cover").value, net / covers, 0.005)
    assert approx(insight.metric("party_size").value, covers / checks, 0.005)


def test_weekly_sales_match_the_date_range(conn, latest_day):
    end = date.fromisoformat(latest_day)
    start = end - timedelta(days=6)
    expected = scalar(
        conn,
        "SELECT SUM(net_sales) FROM sales_daily WHERE business_date BETWEEN ? AND ?",
        (start.isoformat(), end.isoformat()),
    )
    insight = analytics.sales_insight([], parse_period("last week"))
    assert approx(insight.metric("net_sales").value, expected)


def test_single_restaurant_scope_is_enforced(conn, latest_day):
    expected = scalar(
        conn,
        "SELECT SUM(s.net_sales) FROM sales_daily s JOIN restaurants r "
        "USING(restaurant_id) WHERE s.business_date = ? AND r.location_id = 'HAL'",
        (latest_day,),
    )
    ids = analytics.resolve_restaurants("halyard oyster bar")
    insight = analytics.sales_insight(ids, period_of(latest_day))
    assert approx(insight.metric("net_sales").value, expected)
    assert insight.scope["restaurant_names"] == ["Halyard Oyster Bar"]


def test_revpash_uses_seats_and_service_hours(conn, latest_day):
    net = scalar(conn, "SELECT SUM(net_sales) FROM sales_daily WHERE business_date = ?",
                 (latest_day,))
    seat_hours = scalar(conn, "SELECT SUM(seat_count * open_hours) FROM restaurants")
    insight = analytics.sales_insight([], period_of(latest_day))
    assert approx(insight.metric("revpash").value, net / seat_hours, 0.01)


def test_seat_turns_use_capacity(conn, latest_day):
    covers = scalar(conn, "SELECT SUM(covers) FROM sales_daily WHERE business_date = ?",
                    (latest_day,))
    seats = scalar(conn, "SELECT SUM(seat_count) FROM restaurants")
    insight = analytics.sales_insight([], period_of(latest_day))
    assert approx(insight.metric("seat_turns").value, covers / seats, 0.01)


# ------------------------------------------------------------------- labour

def test_labor_cost_and_hours_match_the_extract(csv_rows, latest_day):
    rows = [r for r in csv_rows["labor_daily.csv"] if r["biz_date"] == latest_day]
    cost = sum(float(r["labor_cost"]) for r in rows)
    hours = sum(float(r["labor_hours"]) for r in rows)
    insight = analytics.labor_insight([], period_of(latest_day))
    assert approx(insight.metric("labor_cost").value, cost, 0.01)
    assert approx(insight.metric("labor_hours").value, hours, 0.01)


def test_labor_percentage_compares_matched_days_only(conn, latest_day):
    """The missing Halyard record must not inflate the denominator."""
    cost = scalar(conn, "SELECT SUM(labor_cost) FROM labor_daily WHERE business_date = ?",
                  (latest_day,))
    matched_sales = scalar(
        conn,
        "SELECT SUM(s.net_sales) FROM sales_daily s JOIN labor_daily l "
        "ON l.business_date = s.business_date AND l.restaurant_id = s.restaurant_id "
        "WHERE s.business_date = ?",
        (latest_day,),
    )
    all_sales = scalar(conn, "SELECT SUM(net_sales) FROM sales_daily "
                             "WHERE business_date = ?", (latest_day,))
    assert matched_sales < all_sales, "this date should have an unmatched restaurant"

    insight = analytics.labor_insight([], period_of(latest_day))
    assert approx(insight.metric("labor_pct").value, cost / matched_sales * 100, 0.01)
    # The naive calculation would be lower; the agent must not report it.
    assert not approx(insight.metric("labor_pct").value, cost / all_sales * 100, 0.01)


def test_labor_gap_is_warned_about(latest_day):
    insight = analytics.labor_insight([], period_of(latest_day))
    assert insight.warnings, "an incomplete labour feed must raise a warning"
    assert "Halyard Oyster Bar" in insight.warnings[0]
    assert "2026-10-25" in insight.warnings[0]


def test_no_warning_when_the_period_is_fully_covered(latest_day):
    """A window that predates the gap should be clean."""
    period = Period(date(2026, 9, 1), date(2026, 9, 30), "September 2026")
    insight = analytics.labor_insight([], period)
    assert insight.warnings == []


def test_sales_per_labor_hour_is_consistent(latest_day):
    insight = analytics.labor_insight([], period_of(latest_day, 7))
    net = insight.metric("net_sales").value
    hours = insight.metric("labor_hours").value
    assert approx(insight.metric("sales_per_labor_hour").value, net / hours, 0.01)
    assert approx(insight.metric("avg_hourly_rate").value,
                  insight.metric("labor_cost").value / hours, 0.01)


# ----------------------------------------------------- reservations & survey

def test_reservations_match_the_extract(csv_rows, latest_day):
    rows = [r for r in csv_rows["reservations.csv"] if r["biz_date"] == latest_day]
    booked = sum(int(r["booked_covers"]) for r in rows)
    no_shows = sum(int(r["no_shows"]) for r in rows)
    insight = analytics.reservations_insight([], period_of(latest_day))
    assert insight.metric("booked_covers").value == booked
    assert insight.metric("no_shows").value == no_shows
    assert approx(insight.metric("no_show_rate").value, no_shows / booked * 100, 0.01)


def test_reserved_share_is_against_covers_served(conn, latest_day):
    insight = analytics.reservations_insight([], period_of(latest_day))
    booked = insight.metric("booked_covers").value
    no_shows = insight.metric("no_shows").value
    covers = insight.metric("covers").value
    assert approx(insight.metric("booked_share").value,
                  (booked - no_shows) / covers * 100, 0.01)
    assert 0 < insight.metric("booked_share").value < 100


def test_guest_score_is_response_weighted(csv_rows, latest_day):
    rows = [r for r in csv_rows["guest_survey.csv"] if r["biz_date"] == latest_day]
    responses = sum(int(r["responses"]) for r in rows)
    weighted = sum(float(r["avg_score"]) * int(r["responses"]) for r in rows) / responses
    plain_mean = sum(float(r["avg_score"]) for r in rows) / len(rows)

    insight = analytics.guest_satisfaction_insight([], period_of(latest_day))
    assert insight.metric("survey_responses").value == responses
    assert approx(insight.metric("guest_score").value, weighted, 0.005)
    if abs(weighted - plain_mean) > 0.01:
        assert not approx(insight.metric("guest_score").value, plain_mean, 0.005)


# ------------------------------------------------------------- comparisons

def test_restaurant_ranking_matches_sql(conn):
    period = parse_period("last week")
    row = conn.execute(
        "SELECT r.restaurant_name AS n, SUM(s.net_sales) AS v FROM sales_daily s "
        "JOIN restaurants r USING(restaurant_id) "
        "WHERE s.business_date BETWEEN ? AND ? GROUP BY 1 ORDER BY v DESC LIMIT 1",
        (period.start.isoformat(), period.end.isoformat()),
    ).fetchone()
    insight = analytics.restaurant_comparison_insight([], period)
    assert insight.tables[0].rows[0]["restaurant_name"] == row["n"]
    assert approx(insight.tables[0].rows[0]["net_sales"], row["v"])


def test_labor_ranking_puts_lowest_percentage_first():
    insight = analytics.restaurant_comparison_insight(
        [], parse_period("last week"), "labor_pct")
    values = [r["labor_pct"] for r in insight.tables[0].rows]
    assert values == sorted(values)


def test_daypart_breakdown_sums_to_the_period_total(conn):
    period = parse_period("last week")
    breakdown = analytics.daypart_insight([], period)
    total = sum(r["net_sales"] for r in breakdown.tables[0].rows)
    sales = analytics.sales_insight([], period, compare=False)
    assert approx(total, sales.metric("net_sales").value, 1.0)
    assert {r["daypart"] for r in breakdown.tables[0].rows} == {"Lunch", "Dinner"}


# ---------------------------------------------------------------- behaviour

def test_period_parsing(latest_day):
    anchor = date.fromisoformat(latest_day)
    assert parse_period("yesterday").start == anchor
    assert parse_period("last week").days == 7
    assert parse_period("last 14 days").days == 14
    september = parse_period("how did september look")
    assert september.start.month == 9 and september.end.month == 9


def test_period_is_clamped_to_the_loaded_window():
    """A month before the extract starts cannot run off the end of the data."""
    period = parse_period("august")
    assert period.start >= analytics.earliest_business_date()
    assert period.end <= analytics.latest_business_date()


def test_prior_period_comparison_is_the_preceding_window(conn):
    period = parse_period("last week")
    prior = period.previous()
    expected = scalar(
        conn,
        "SELECT SUM(net_sales) FROM sales_daily WHERE business_date BETWEEN ? AND ?",
        (prior.start.isoformat(), prior.end.isoformat()),
    )
    insight = analytics.sales_insight([], period)
    assert approx(insight.metric("net_sales").comparison_value, expected)


def test_empty_period_reports_no_data_rather_than_zero_silently():
    future = Period(date(2030, 1, 1), date(2030, 1, 2), "a period with no data")
    insight = analytics.sales_insight([], future, compare=False)
    assert insight.metric("checks").value == 0
    assert insight.warnings
    assert "no sales records" in insight.headline.lower()


@pytest.mark.parametrize("topic", sorted(analytics.UNAVAILABLE))
def test_unsupported_topics_decline_with_a_reason(topic):
    insight = analytics.unsupported_insight(topic, "question")
    assert "not available" in insight.headline.lower()
    assert len(insight.headline) > 60, "the refusal must explain why"
    assert insight.metrics == []
    assert insight.warnings


def test_every_metric_carries_a_definition(latest_day):
    insight = analytics.sales_insight([], period_of(latest_day))
    for metric in insight.metrics:
        assert metric.definition, f"{metric.metric_id} has no certified definition"
        assert metric.unit


def test_insights_always_carry_sql_evidence(latest_day):
    for insight in (
        analytics.sales_insight([], period_of(latest_day)),
        analytics.labor_insight([], period_of(latest_day)),
        analytics.reservations_insight([], period_of(latest_day)),
        analytics.guest_satisfaction_insight([], period_of(latest_day)),
        analytics.restaurant_comparison_insight([], period_of(latest_day, 7)),
    ):
        assert insight.evidence
        assert all(e.sql.strip().lower().startswith("select") for e in insight.evidence)


def test_data_quality_insight_surfaces_the_known_gap():
    insight = analytics.data_quality_insight()
    assert insight.tables, "the labour gap should appear as an open issue"
    details = " ".join(r["details"] for r in insight.tables[0].rows)
    assert "HAL" in details or "Halyard" in details


@pytest.mark.parametrize("text,expected", [
    ("how did larkspur do", ["Larkspur Trattoria"]),
    ("compare halyard and ember street grill", ["Halyard Oyster Bar",
                                                "Ember Street Grill"]),
    ("total sales", []),
])
def test_restaurant_resolution(text, expected):
    ids = analytics.resolve_restaurants(text)
    assert sorted(analytics.restaurant_names(ids)) == sorted(expected)


def test_joining_labour_to_sales_does_not_double_count(conn):
    """sales_daily has two rows per restaurant-day (lunch and dinner).

    Summing the labour side across that join would double it. The application
    only ever sums the many-side (sales) across this join, so the labour total
    must equal the labour table on its own.
    """
    period = parse_period("last week")
    window = (period.start.isoformat(), period.end.isoformat())

    labour_alone = scalar(
        conn,
        "SELECT SUM(labor_cost) FROM labor_daily WHERE business_date BETWEEN ? AND ?",
        window,
    )
    labour_across_join = scalar(
        conn,
        "SELECT SUM(l.labor_cost) FROM sales_daily s JOIN labor_daily l "
        "ON l.business_date = s.business_date AND l.restaurant_id = s.restaurant_id "
        "WHERE s.business_date BETWEEN ? AND ?",
        window,
    )
    assert approx(labour_across_join, labour_alone * 2, 1.0), (
        "the fan-out this test guards against should exist in the raw join"
    )

    insight = analytics.labor_insight([], period)
    assert approx(insight.metric("labor_cost").value, labour_alone, 0.01)
