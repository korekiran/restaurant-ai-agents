"""Agent 1 - Business Analytics & Reporting.

Every number here comes from a certified query against the loaded operational
extracts plus deterministic arithmetic over the rows that query returned.
Nothing is produced by a language model; the model only narrates values
computed here.

The source feeds are daily aggregates (POS by daypart, labour, reservations and
guest survey per day). The metric dictionary reflects that grain honestly: what
the feeds support is certified, and what they cannot support is declined with a
reason rather than estimated. `UNAVAILABLE` lists the latter.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, Iterable

from database import QueryResult, open_data_quality_issues, run_query
from schemas import Chart, Evidence, Insight, Metric, Table

# ---------------------------------------------------------------------------
# Certified metric dictionary
# ---------------------------------------------------------------------------

METRICS: dict[str, dict[str, str]] = {
    "net_sales": {
        "name": "Net sales", "unit": "USD",
        "definition": "Sum of sales_daily.net_sales from the POS extract. "
                      "Excludes sales tax and tips.",
    },
    "checks": {
        "name": "Checks", "unit": "checks",
        "definition": "Number of checks closed, as reported by the POS extract.",
    },
    "covers": {
        "name": "Covers", "unit": "guests",
        "definition": "Guests served, as reported by the POS extract.",
    },
    "average_check": {
        "name": "Average check", "unit": "USD",
        "definition": "Net sales divided by checks. Excludes tax and tips.",
    },
    "sales_per_cover": {
        "name": "Sales per cover", "unit": "USD",
        "definition": "Net sales divided by covers.",
    },
    "party_size": {
        "name": "Average party size", "unit": "guests",
        "definition": "Covers divided by checks.",
    },
    "labor_cost": {
        "name": "Labor cost", "unit": "USD",
        "definition": "Sum of labor_daily.labor_cost from the labour extract. "
                      "The feed supplies a daily total per restaurant; it does "
                      "not break out base pay, overtime or payroll burden.",
    },
    "labor_hours": {
        "name": "Labor hours", "unit": "hours",
        "definition": "Sum of labor_daily.labor_hours from the labour extract.",
    },
    "labor_pct": {
        "name": "Labor cost percentage", "unit": "%",
        "definition": "Labor cost divided by net sales for the same dates and "
                      "restaurants, as a percentage.",
    },
    "sales_per_labor_hour": {
        "name": "Sales per labor hour", "unit": "USD/hour",
        "definition": "Net sales divided by labour hours.",
    },
    "avg_hourly_rate": {
        "name": "Average hourly labor rate", "unit": "USD/hour",
        "definition": "Labor cost divided by labour hours - a blended rate "
                      "across all roles. Individual pay is not in the feed.",
    },
    "revpash": {
        "name": "RevPASH", "unit": "USD",
        "definition": "Revenue per available seat hour: net sales divided by "
                      "(seats x service hours per day x days in the period).",
    },
    "seat_turns": {
        "name": "Seat turns per day", "unit": "turns",
        "definition": "Covers divided by (seats x days in the period).",
    },
    "booked_covers": {
        "name": "Booked covers", "unit": "guests",
        "definition": "Covers reserved in advance, from the reservations extract.",
    },
    "no_shows": {
        "name": "No-shows", "unit": "guests",
        "definition": "Booked covers that did not arrive, from the reservations extract.",
    },
    "no_show_rate": {
        "name": "No-show rate", "unit": "%",
        "definition": "No-shows divided by booked covers, as a percentage.",
    },
    "booked_share": {
        "name": "Reserved share of covers", "unit": "%",
        "definition": "Covers that arrived on a reservation (booked covers minus "
                      "no-shows) divided by total covers served. The remainder "
                      "walked in.",
    },
    "guest_score": {
        "name": "Guest satisfaction score", "unit": "/5",
        "definition": "Average survey score, weighted by the number of responses "
                      "each day contributed.",
    },
    "survey_responses": {
        "name": "Survey responses", "unit": "responses",
        "definition": "Number of guest survey responses received.",
    },
}

# Questions the feeds genuinely cannot answer. Declining with the reason is the
# honest response; estimating would be worse than useless.
UNAVAILABLE: dict[str, str] = {
    "overtime": "The labour extract supplies a daily cost and hours total per "
                "restaurant. It has no shift-level detail, so overtime cannot be "
                "separated from base hours.",
    "employee_count": "The labour extract has no employee identifiers, so the "
                      "number of people scheduled or working cannot be derived.",
    "individual_pay": "The labour extract contains no per-employee pay data, and "
                      "individual compensation would not be exposed here in any case.",
    "discounts": "The POS extract reports net sales only. Discounts, comps and "
                 "voids are not broken out in this feed.",
    "tips": "The POS extract reports net sales only, which excludes tips and tax; "
            "neither is supplied separately.",
    "menu_category": "The POS extract is summarised by daypart, not by menu item "
                     "or category, so a category breakdown is not available.",
    "payment_method": "Payment method is not present in the POS extract.",
}


def metric_definition(metric_id: str) -> str:
    return METRICS.get(metric_id, {}).get("definition", "")


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def fmt_money(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"${value:,.2f}" if abs(value) < 1000 else f"${value:,.0f}"


def fmt_number(value: float | None, digits: int = 0) -> str:
    return "n/a" if value is None else f"{value:,.{digits}f}"


def fmt_pct(value: float | None, digits: int = 1) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}%"


def _display(metric_id: str, value: float | None) -> str:
    unit = METRICS.get(metric_id, {}).get("unit", "")
    if value is None:
        return "n/a"
    if unit == "USD":
        return fmt_money(value)
    if unit == "%":
        return fmt_pct(value)
    if unit == "USD/hour":
        return f"${value:,.2f}/hr"
    if unit == "hours":
        return fmt_number(value, 1)
    if unit == "/5":
        return f"{value:.2f} / 5"
    if metric_id in {"party_size", "seat_turns"}:
        return fmt_number(value, 2)
    return fmt_number(value)


def make_metric(metric_id: str, value: float | None, *, kind: str = "observed",
                comparison_value: float | None = None,
                comparison_label: str | None = None) -> Metric:
    spec = METRICS.get(metric_id, {"name": metric_id, "unit": "", "definition": ""})
    delta = None
    if comparison_value not in (None, 0) and value is not None:
        delta = (value - comparison_value) / abs(comparison_value) * 100.0
    return Metric(
        metric_id=metric_id, name=spec["name"], definition=spec["definition"],
        value=None if value is None else round(float(value), 4), unit=spec["unit"],
        display=_display(metric_id, value), kind=kind,  # type: ignore[arg-type]
        comparison_value=comparison_value, comparison_label=comparison_label,
        delta_pct=None if delta is None else round(delta, 2),
    )


def evidence_from(result: QueryResult) -> Evidence:
    data = result.evidence()
    return Evidence(sql=data["sql"], parameters=data["parameters"],
                    row_count=data["row_count"], duration_ms=data["duration_ms"],
                    source_tables=data["source_tables"], truncated=data["truncated"])


def id_list_clause(ids: Iterable[int], prefix: str = "r") -> tuple[str, dict[str, Any]]:
    """Build a bound IN (...) clause. Names are generated, values are bound."""
    ids = list(ids)
    if not ids:
        return "", {}
    names = [f"{prefix}{i}" for i in range(len(ids))]
    return ", ".join(f":{n}" for n in names), {n: int(v) for n, v in zip(names, ids)}


def safe_div(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or not denominator:
        return None
    return numerator / denominator


# ---------------------------------------------------------------------------
# Restaurants and the demo clock
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def restaurant_directory() -> list[dict[str, Any]]:
    return run_query(
        "SELECT restaurant_id, location_id, restaurant_name, seat_count, open_hours "
        "FROM restaurants ORDER BY restaurant_id"
    ).rows


def restaurant_names(ids: Iterable[int]) -> list[str]:
    lookup = {r["restaurant_id"]: r["restaurant_name"] for r in restaurant_directory()}
    return [lookup[i] for i in ids if i in lookup]


def all_restaurant_ids() -> list[int]:
    return [r["restaurant_id"] for r in restaurant_directory()]


def resolve_restaurants(text: str) -> list[int]:
    """Find restaurants named in a question. Empty list means 'all restaurants'."""
    lowered = text.lower()
    found: list[int] = []
    for row in restaurant_directory():
        name = row["restaurant_name"].lower()
        code = row["location_id"].lower()
        words = [w for w in re.findall(r"[a-z]+", name) if len(w) > 3]
        candidates = [name, name.replace(" & ", " and ")] + words[:1]
        if any(c in lowered for c in candidates) or f" {code} " in f" {lowered} ":
            found.append(row["restaurant_id"])
    return sorted(set(found))


@lru_cache(maxsize=1)
def latest_business_date() -> date:
    """The most recent business day present in the POS feed.

    The extracts are a fixed 56-day window, so 'yesterday' and 'last week' are
    resolved against this date rather than the wall clock. Every answer states
    the period it used.
    """
    value = run_query("SELECT MAX(business_date) AS d FROM sales_daily").scalar("d")
    return date.fromisoformat(value) if value else date.today()


@lru_cache(maxsize=1)
def earliest_business_date() -> date:
    value = run_query("SELECT MIN(business_date) AS d FROM sales_daily").scalar("d")
    return date.fromisoformat(value) if value else date.today()


def clear_caches() -> None:
    """Drop cached reference data (used after a reload)."""
    restaurant_directory.cache_clear()
    latest_business_date.cache_clear()
    earliest_business_date.cache_clear()


# ---------------------------------------------------------------------------
# Period parsing
# ---------------------------------------------------------------------------

@dataclass
class Period:
    start: date
    end: date
    label: str
    grain: str = "day"

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(),
                "label": self.label, "days": self.days, "grain": self.grain}

    def previous(self) -> "Period":
        span = timedelta(days=self.days)
        return Period(self.start - span, self.end - span,
                      f"prior {self.days} days", self.grain)


_WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
             "friday": 4, "saturday": 5, "sunday": 6}
_MONTHS = {"january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
           "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
           "december": 12}


def parse_period(text: str, default_days: int = 7) -> Period:
    """Map natural-language time expressions onto concrete date ranges."""
    lowered = text.lower()
    anchor = latest_business_date()

    explicit = re.findall(r"(\d{4}-\d{2}-\d{2})", lowered)
    if explicit:
        first = date.fromisoformat(explicit[0])
        if len(explicit) > 1:
            return Period(first, date.fromisoformat(explicit[1]),
                          f"{explicit[0]} to {explicit[1]}")
        return Period(first, first, first.isoformat())

    month_match = re.search(r"\b(" + "|".join(_MONTHS) + r")\b", lowered)
    if month_match and "last month" not in lowered:
        month = _MONTHS[month_match.group(1)]
        year = anchor.year if month <= anchor.month else anchor.year - 1
        start = date(year, month, 1)
        end = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
        return Period(max(start, earliest_business_date()), min(end, anchor),
                      f"{month_match.group(1).title()} {year}")

    if "yesterday" in lowered or "last night" in lowered:
        return Period(anchor, anchor, f"{anchor.isoformat()} (most recent business day)")

    if re.search(r"\btoday\b|\bso far\b", lowered):
        return Period(anchor, anchor, f"{anchor.isoformat()} (latest day in the data)")

    weekday = next((w for w in _WEEKDAYS if w in lowered), None)
    if weekday:
        target = _WEEKDAYS[weekday]
        day = anchor
        for _ in range(8):
            if day.weekday() == target:
                break
            day -= timedelta(days=1)
        return Period(day, day, f"{weekday.title()} {day.isoformat()}")

    if any(p in lowered for p in ("last week", "past week", "previous week")):
        return Period(anchor - timedelta(days=6), anchor, "last 7 days")

    if "this week" in lowered:
        return Period(anchor - timedelta(days=anchor.weekday()), anchor, "week to date")

    if "last month" in lowered or "past month" in lowered:
        return Period(anchor - timedelta(days=29), anchor, "last 30 days")

    if any(p in lowered for p in ("all time", "entire", "whole period", "full period",
                                  "everything", "all the data")):
        return Period(earliest_business_date(), anchor, "the full loaded history", "week")

    span = re.search(r"last\s+(\d{1,3})\s+days?", lowered)
    if span:
        days = max(1, min(365, int(span.group(1))))
        return Period(anchor - timedelta(days=days - 1), anchor, f"last {days} days")

    weeks = re.search(r"last\s+(\d{1,2})\s+weeks?", lowered)
    if weeks:
        days = max(7, min(365, int(weeks.group(1)) * 7))
        return Period(anchor - timedelta(days=days - 1), anchor, f"last {days} days",
                      "week")

    return Period(anchor - timedelta(days=default_days - 1), anchor,
                  f"last {default_days} days")


def scope_dict(restaurant_ids: list[int]) -> dict[str, Any]:
    ids = restaurant_ids or all_restaurant_ids()
    names = restaurant_names(ids)
    return {"restaurant_ids": ids, "restaurant_names": names,
            "label": "all restaurants" if len(ids) == len(all_restaurant_ids())
            else ", ".join(names)}


def _scope(restaurant_ids: list[int], params: dict[str, Any], column: str) -> str:
    if not restaurant_ids:
        return ""
    clause, bound = id_list_clause(restaurant_ids)
    params.update(bound)
    return f" AND {column} IN ({clause})"


def _window(period: Period) -> dict[str, Any]:
    return {"start": period.start.isoformat(), "end": period.end.isoformat()}


# ---------------------------------------------------------------------------
# Certified queries
# ---------------------------------------------------------------------------

def sales_totals(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "s.restaurant_id")
    return run_query(
        f"""
        SELECT COALESCE(SUM(s.net_sales), 0)     AS net_sales,
               COALESCE(SUM(s.checks), 0)        AS checks,
               COALESCE(SUM(s.covers), 0)        AS covers,
               COUNT(DISTINCT s.business_date)   AS days_with_sales,
               COUNT(DISTINCT s.restaurant_id)   AS restaurants_reporting
        FROM sales_daily s
        WHERE s.business_date BETWEEN :start AND :end{where}
        """,
        params,
    )


def sales_by_day(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "s.restaurant_id")
    return run_query(
        f"""
        SELECT s.business_date                   AS business_date,
               COALESCE(SUM(s.net_sales), 0)     AS net_sales,
               COALESCE(SUM(s.checks), 0)        AS checks,
               COALESCE(SUM(s.covers), 0)        AS covers
        FROM sales_daily s
        WHERE s.business_date BETWEEN :start AND :end{where}
        GROUP BY s.business_date
        ORDER BY s.business_date
        """,
        params,
    )


def sales_by_restaurant(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "s.restaurant_id")
    return run_query(
        f"""
        SELECT r.restaurant_id                   AS restaurant_id,
               r.restaurant_name                 AS restaurant_name,
               r.seat_count                      AS seat_count,
               r.open_hours                      AS open_hours,
               COALESCE(SUM(s.net_sales), 0)     AS net_sales,
               COALESCE(SUM(s.checks), 0)        AS checks,
               COALESCE(SUM(s.covers), 0)        AS covers,
               COUNT(DISTINCT s.business_date)   AS days
        FROM sales_daily s
        JOIN restaurants r ON r.restaurant_id = s.restaurant_id
        WHERE s.business_date BETWEEN :start AND :end{where}
        GROUP BY r.restaurant_id, r.restaurant_name, r.seat_count, r.open_hours
        ORDER BY net_sales DESC
        """,
        params,
    )


def sales_by_daypart(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "s.restaurant_id")
    return run_query(
        f"""
        SELECT s.daypart                         AS daypart,
               COALESCE(SUM(s.net_sales), 0)     AS net_sales,
               COALESCE(SUM(s.covers), 0)        AS covers,
               COALESCE(SUM(s.checks), 0)        AS checks
        FROM sales_daily s
        WHERE s.business_date BETWEEN :start AND :end{where}
        GROUP BY s.daypart
        ORDER BY net_sales DESC
        """,
        params,
    )


def labor_totals(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "l.restaurant_id")
    return run_query(
        f"""
        SELECT COALESCE(SUM(l.labor_cost), 0)    AS labor_cost,
               COALESCE(SUM(l.labor_hours), 0)   AS labor_hours,
               COUNT(*)                          AS records,
               COUNT(DISTINCT l.business_date)   AS days_reported
        FROM labor_daily l
        WHERE l.business_date BETWEEN :start AND :end{where}
        """,
        params,
    )


def sales_where_labor_reported(restaurant_ids: list[int], period: Period) -> QueryResult:
    """Net sales restricted to the days/restaurants the labour feed covers.

    Labour percentage must compare like with like: if a labour record is
    missing, that day's sales are excluded from the denominator rather than
    quietly inflating it.
    """
    params = _window(period)
    where = _scope(restaurant_ids, params, "s.restaurant_id")
    return run_query(
        f"""
        SELECT COALESCE(SUM(s.net_sales), 0)     AS net_sales
        FROM sales_daily s
        JOIN labor_daily l
          ON l.business_date = s.business_date
         AND l.restaurant_id = s.restaurant_id
        WHERE s.business_date BETWEEN :start AND :end{where}
        """,
        params,
    )


def labor_coverage_gaps(restaurant_ids: list[int], period: Period) -> QueryResult:
    """Days the POS reported trading but the labour feed has no record."""
    params = _window(period)
    where = _scope(restaurant_ids, params, "s.restaurant_id")
    return run_query(
        f"""
        SELECT s.business_date                   AS business_date,
               r.restaurant_name                 AS restaurant_name
        FROM (SELECT DISTINCT business_date, restaurant_id FROM sales_daily
              WHERE business_date BETWEEN :start AND :end) s
        JOIN restaurants r ON r.restaurant_id = s.restaurant_id
        LEFT JOIN labor_daily l
          ON l.business_date = s.business_date AND l.restaurant_id = s.restaurant_id
        WHERE l.labor_daily_id IS NULL{where}
        ORDER BY s.business_date, r.restaurant_name
        """,
        params,
    )


def labor_by_day(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "l.restaurant_id")
    return run_query(
        f"""
        SELECT l.business_date                   AS business_date,
               COALESCE(SUM(l.labor_cost), 0)    AS labor_cost,
               COALESCE(SUM(l.labor_hours), 0)   AS labor_hours
        FROM labor_daily l
        WHERE l.business_date BETWEEN :start AND :end{where}
        GROUP BY l.business_date
        ORDER BY l.business_date
        """,
        params,
    )


def labor_by_restaurant(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "l.restaurant_id")
    return run_query(
        f"""
        SELECT r.restaurant_id                   AS restaurant_id,
               r.restaurant_name                 AS restaurant_name,
               COALESCE(SUM(l.labor_cost), 0)    AS labor_cost,
               COALESCE(SUM(l.labor_hours), 0)   AS labor_hours
        FROM labor_daily l
        JOIN restaurants r ON r.restaurant_id = l.restaurant_id
        WHERE l.business_date BETWEEN :start AND :end{where}
        GROUP BY r.restaurant_id, r.restaurant_name
        ORDER BY labor_cost DESC
        """,
        params,
    )


def reservations_totals(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "v.restaurant_id")
    return run_query(
        f"""
        SELECT COALESCE(SUM(v.booked_covers), 0) AS booked_covers,
               COALESCE(SUM(v.no_shows), 0)      AS no_shows,
               COUNT(*)                          AS records
        FROM reservations_daily v
        WHERE v.business_date BETWEEN :start AND :end{where}
        """,
        params,
    )


def reservations_by_restaurant(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "v.restaurant_id")
    return run_query(
        f"""
        SELECT r.restaurant_name                 AS restaurant_name,
               COALESCE(SUM(v.booked_covers), 0) AS booked_covers,
               COALESCE(SUM(v.no_shows), 0)      AS no_shows,
               100.0 * COALESCE(SUM(v.no_shows), 0)
                     / NULLIF(SUM(v.booked_covers), 0) AS no_show_rate
        FROM reservations_daily v
        JOIN restaurants r ON r.restaurant_id = v.restaurant_id
        WHERE v.business_date BETWEEN :start AND :end{where}
        GROUP BY r.restaurant_id, r.restaurant_name
        ORDER BY no_show_rate DESC
        """,
        params,
    )


def survey_totals(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "g.restaurant_id")
    return run_query(
        f"""
        SELECT COALESCE(SUM(g.responses), 0)     AS responses,
               COALESCE(SUM(g.avg_score * g.responses), 0)
                   / NULLIF(SUM(g.responses), 0) AS guest_score
        FROM guest_survey_daily g
        WHERE g.business_date BETWEEN :start AND :end{where}
        """,
        params,
    )


def survey_by_restaurant(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "g.restaurant_id")
    return run_query(
        f"""
        SELECT r.restaurant_name                 AS restaurant_name,
               COALESCE(SUM(g.responses), 0)     AS responses,
               COALESCE(SUM(g.avg_score * g.responses), 0)
                   / NULLIF(SUM(g.responses), 0) AS guest_score
        FROM guest_survey_daily g
        JOIN restaurants r ON r.restaurant_id = g.restaurant_id
        WHERE g.business_date BETWEEN :start AND :end{where}
        GROUP BY r.restaurant_id, r.restaurant_name
        ORDER BY guest_score DESC
        """,
        params,
    )


def survey_by_day(restaurant_ids: list[int], period: Period) -> QueryResult:
    params = _window(period)
    where = _scope(restaurant_ids, params, "g.restaurant_id")
    return run_query(
        f"""
        SELECT g.business_date                   AS business_date,
               COALESCE(SUM(g.avg_score * g.responses), 0)
                   / NULLIF(SUM(g.responses), 0) AS guest_score,
               COALESCE(SUM(g.responses), 0)     AS responses
        FROM guest_survey_daily g
        WHERE g.business_date BETWEEN :start AND :end{where}
        GROUP BY g.business_date
        ORDER BY g.business_date
        """,
        params,
    )


def capacity_for(restaurant_ids: list[int], period: Period) -> tuple[float, float]:
    """(seat hours, seat days) available over the period for the scope."""
    ids = restaurant_ids or all_restaurant_ids()
    seat_hours = 0.0
    seat_days = 0.0
    for row in restaurant_directory():
        if row["restaurant_id"] in ids:
            seat_hours += row["seat_count"] * row["open_hours"] * period.days
            seat_days += row["seat_count"] * period.days
    return seat_hours, seat_days


# ---------------------------------------------------------------------------
# Insight builders
# ---------------------------------------------------------------------------

def unsupported_insight(topic: str, question: str) -> Insight:
    """Decline a question the source feeds cannot answer, with the reason."""
    reason = UNAVAILABLE[topic]
    return Insight(
        headline=f"That is not available from the loaded feeds. {reason}",
        period={"label": "n/a"}, scope={"label": "n/a"},
        warnings=["No figure was estimated - the underlying data does not exist "
                  "at the grain the question needs."],
        assumptions=["Answering would require a source extract at a finer grain "
                     "than the one provided."],
    )


def _period_warnings(checks: int, partial_comparison: bool,
                     period: Period) -> list[str]:
    warnings: list[str] = []
    if not checks:
        warnings.append(
            "The period returned no rows - check the date range against the "
            f"loaded window ({earliest_business_date()} to {latest_business_date()})."
        )
    if partial_comparison:
        warnings.append(
            f"No prior-period comparison: the {period.days} days before "
            f"{period.start.isoformat()} fall outside the loaded history, which "
            "starts on "
            f"{earliest_business_date().isoformat()}."
        )
    return warnings


def sales_insight(restaurant_ids: list[int], period: Period,
                  compare: bool = True, focus: str | None = None) -> Insight:
    """Headline sales figures.

    `focus` names a metric the question asked for specifically (RevPASH, covers,
    party size...). It is surfaced first so the answer leads with the number
    that was requested rather than with net sales every time.
    """
    totals = sales_totals(restaurant_ids, period)
    row = totals.first
    net = float(row.get("net_sales") or 0)
    checks = int(row.get("checks") or 0)
    covers = int(row.get("covers") or 0)

    evidence = [evidence_from(totals)]
    prior_net = None
    prior_label = None
    partial_comparison = False
    if compare:
        prior = period.previous()
        # Only compare against a window the data fully covers. A prior period
        # that runs off the start of the loaded history would produce a
        # spectacular and meaningless percentage change.
        if prior.start >= earliest_business_date():
            prior_result = sales_totals(restaurant_ids, prior)
            prior_net = float(prior_result.first.get("net_sales") or 0)
            prior_label = f"{prior.start.isoformat()} to {prior.end.isoformat()}"
            evidence.append(evidence_from(prior_result))
        else:
            partial_comparison = True

    seat_hours, seat_days = capacity_for(restaurant_ids, period)
    metrics = [
        make_metric("net_sales", net, comparison_value=prior_net,
                    comparison_label=prior_label),
        make_metric("checks", checks),
        make_metric("average_check", safe_div(net, checks), kind="calculated"),
        make_metric("covers", covers),
        make_metric("sales_per_cover", safe_div(net, covers), kind="calculated"),
        make_metric("party_size", safe_div(covers, checks), kind="calculated"),
        make_metric("revpash", safe_div(net, seat_hours), kind="calculated"),
        make_metric("seat_turns", safe_div(covers, seat_days), kind="calculated"),
    ]

    daily = sales_by_day(restaurant_ids, period)
    evidence.append(evidence_from(daily))
    charts = []
    if len(daily.rows) > 1:
        charts.append(Chart(
            chart_type="line", title="Net sales by day", x_key="business_date",
            y_keys=["net_sales"], unit="USD",
            series_labels={"net_sales": "Net sales"},
            data=[{"business_date": r["business_date"],
                   "net_sales": round(float(r["net_sales"]), 2)} for r in daily.rows],
        ))

    scope = scope_dict(restaurant_ids)
    headline = (
        f"Net sales for {scope['label']} over {period.label} were {fmt_money(net)} "
        f"across {fmt_number(checks)} checks, an average check of "
        f"{fmt_money(safe_div(net, checks))}."
    )
    if focus and focus != "net_sales":
        focused = next((m for m in metrics if m.metric_id == focus), None)
        if focused is not None and focused.value is not None:
            metrics = [focused] + [m for m in metrics if m.metric_id != focus]
            headline = (
                f"{focused.name} for {scope['label']} over {period.label} is "
                f"{focused.display}. {headline}"
            )
    if checks == 0:
        headline = f"No sales records found for {scope['label']} over {period.label}."

    return Insight(
        headline=headline, metrics=metrics, evidence=evidence, charts=charts,
        period=period.to_dict(), scope=scope,
        assumptions=["Net sales come from the POS extract and exclude tax and tips.",
                     "RevPASH uses the seat count and service hours in locations.csv."],
        warnings=_period_warnings(checks, partial_comparison, period),
    )


def labor_insight(restaurant_ids: list[int], period: Period) -> Insight:
    labor = labor_totals(restaurant_ids, period)
    matched_sales = sales_where_labor_reported(restaurant_ids, period)
    all_sales = sales_totals(restaurant_ids, period)
    gaps = labor_coverage_gaps(restaurant_ids, period)

    row = labor.first
    cost = float(row.get("labor_cost") or 0)
    hours = float(row.get("labor_hours") or 0)
    comparable_sales = float(matched_sales.first.get("net_sales") or 0)
    total_sales = float(all_sales.first.get("net_sales") or 0)
    labor_pct = safe_div(cost, comparable_sales)
    labor_pct = None if labor_pct is None else labor_pct * 100.0

    metrics = [
        make_metric("labor_cost", cost),
        make_metric("labor_pct", labor_pct, kind="calculated"),
        make_metric("labor_hours", hours),
        make_metric("sales_per_labor_hour", safe_div(comparable_sales, hours),
                    kind="calculated"),
        make_metric("avg_hourly_rate", safe_div(cost, hours), kind="calculated"),
        make_metric("net_sales", comparable_sales),
    ]

    daily_labor = labor_by_day(restaurant_ids, period)
    daily_sales = sales_by_day(restaurant_ids, period)
    sales_lookup = {r["business_date"]: float(r["net_sales"]) for r in daily_sales.rows}
    chart_rows = []
    for r in daily_labor.rows:
        day_sales = sales_lookup.get(r["business_date"], 0.0)
        chart_rows.append({
            "business_date": r["business_date"],
            "labor_cost": round(float(r["labor_cost"]), 2),
            "labor_pct": round(float(r["labor_cost"]) / day_sales * 100, 2)
            if day_sales else None,
        })

    charts = []
    if len(chart_rows) > 1:
        charts.append(Chart(
            chart_type="line", title="Labor cost percentage by day",
            x_key="business_date", y_keys=["labor_pct"], unit="%",
            series_labels={"labor_pct": "Labor %"}, data=chart_rows,
        ))

    warnings: list[str] = []
    if gaps.rows:
        missing = ", ".join(f"{g['restaurant_name']} on {g['business_date']}"
                            for g in gaps.rows[:5])
        more = "" if len(gaps.rows) <= 5 else f" (+{len(gaps.rows) - 5} more)"
        warnings.append(
            f"The labour feed has no record for {missing}{more}. Those days are "
            "excluded from both sides of the labour percentage, so the figure "
            "covers "
            f"{fmt_money(comparable_sales)} of the {fmt_money(total_sales)} in net "
            "sales for this period."
        )

    scope = scope_dict(restaurant_ids)
    headline = (
        f"Labor cost for {scope['label']} over {period.label} was {fmt_money(cost)} "
        f"on {fmt_number(hours, 1)} hours, which is {fmt_pct(labor_pct)} of the "
        f"{fmt_money(comparable_sales)} in net sales recorded on the same days."
    )
    if not row.get("records"):
        headline = (f"The labour feed has no records for {scope['label']} over "
                    f"{period.label}.")

    return Insight(
        headline=headline, metrics=metrics,
        evidence=[evidence_from(labor), evidence_from(matched_sales),
                  evidence_from(gaps), evidence_from(daily_labor)],
        charts=charts, period=period.to_dict(), scope=scope,
        warnings=warnings,
        assumptions=[
            "Labor cost is the daily total supplied by the labour feed; it is not "
            "broken into base pay, overtime or payroll burden.",
            "Labour percentage compares like with like: only days present in both "
            "the labour and POS feeds are counted on either side.",
        ],
    )


def restaurant_comparison_insight(restaurant_ids: list[int], period: Period,
                                  metric_id: str = "net_sales",
                                  want_worst: bool = False) -> Insight:
    """Rank restaurants on a certified metric.

    "Best" and "worst" are directional, and the direction depends on the metric:
    high net sales is good, high labour percentage is not.
    """
    sales = sales_by_restaurant(restaurant_ids, period)
    labor = labor_by_restaurant(restaurant_ids, period)
    survey = survey_by_restaurant(restaurant_ids, period)
    labor_lookup = {r["restaurant_id"]: r for r in labor.rows}
    survey_lookup = {r["restaurant_name"]: r for r in survey.rows}

    rows = []
    for r in sales.rows:
        lab = labor_lookup.get(r["restaurant_id"], {})
        net = float(r["net_sales"])
        labor_cost = float(lab.get("labor_cost") or 0)
        hours = float(lab.get("labor_hours") or 0)
        days = int(r["days"]) or 1
        seat_hours = float(r["seat_count"]) * float(r["open_hours"]) * days
        rows.append({
            "restaurant_name": r["restaurant_name"],
            "net_sales": round(net, 2),
            "checks": int(r["checks"]),
            "covers": int(r["covers"]),
            "average_check": round(net / int(r["checks"]), 2) if r["checks"] else None,
            "labor_cost": round(labor_cost, 2),
            "labor_pct": round(labor_cost / net * 100, 2) if net else None,
            "sales_per_labor_hour": round(net / hours, 2) if hours else None,
            "revpash": round(net / seat_hours, 2) if seat_hours else None,
            "guest_score": round(float(survey_lookup[r["restaurant_name"]]["guest_score"]), 2)
            if r["restaurant_name"] in survey_lookup
            and survey_lookup[r["restaurant_name"]]["guest_score"] is not None else None,
        })

    key = metric_id if metric_id in {"net_sales", "average_check", "labor_pct",
                                     "covers", "revpash", "guest_score"} else "net_sales"
    higher_is_better = key != "labor_pct"
    descending = higher_is_better != want_worst
    ranked = sorted(rows, key=lambda r: (r[key] is None, r[key] or 0),
                    reverse=descending)

    best = ranked[0] if ranked else {}
    label = METRICS.get(key, {}).get("name", key)
    verb = "is weakest on" if want_worst else "leads on"
    headline = (
        f"Over {period.label}, {best.get('restaurant_name', 'n/a')} {verb} "
        f"{label.lower()} at {_display(key, best.get(key))}."
        if ranked else "No restaurant data for this period."
    )

    charts = [Chart(chart_type="bar", title=f"{label} by restaurant",
                    x_key="restaurant_name", y_keys=[key],
                    unit=METRICS.get(key, {}).get("unit", ""),
                    series_labels={key: label}, data=ranked)] if ranked else []

    return Insight(
        headline=headline,
        metrics=[make_metric(key, best.get(key))] if ranked else [],
        evidence=[evidence_from(sales), evidence_from(labor), evidence_from(survey)],
        charts=charts,
        tables=[Table(title=f"Restaurant comparison - {period.label}",
                      columns=["restaurant_name", "net_sales", "checks", "covers",
                               "average_check", "labor_cost", "labor_pct",
                               "sales_per_labor_hour", "revpash", "guest_score"],
                      rows=ranked)],
        period=period.to_dict(), scope=scope_dict(restaurant_ids),
        assumptions=[
            "Ranking uses the certified metric named above. Lower is better for "
            "labour percentage, higher for every other metric here, so 'best' "
            "and 'worst' sort in opposite directions by metric.",
        ],
    )


def daypart_insight(restaurant_ids: list[int], period: Period) -> Insight:
    result = sales_by_daypart(restaurant_ids, period)
    rows = [{"daypart": r["daypart"].title(),
             "net_sales": round(float(r["net_sales"]), 2),
             "covers": int(r["covers"]),
             "checks": int(r["checks"]),
             "sales_per_cover": round(float(r["net_sales"]) / int(r["covers"]), 2)
             if r["covers"] else None} for r in result.rows]
    total = sum(r["net_sales"] for r in rows)
    top = rows[0] if rows else {}
    share = (top.get("net_sales", 0) / total * 100) if total else 0
    headline = (
        f"By daypart over {period.label}, {top.get('daypart', 'n/a')} leads with "
        f"{fmt_money(top.get('net_sales'))} ({share:.1f}% of {fmt_money(total)}), "
        f"at {fmt_money(top.get('sales_per_cover'))} per cover."
        if rows else f"No sales rows for {period.label}."
    )
    return Insight(
        headline=headline, metrics=[make_metric("net_sales", total)],
        evidence=[evidence_from(result)],
        charts=[Chart(chart_type="bar", title="Net sales by daypart", x_key="daypart",
                      y_keys=["net_sales"], unit="USD",
                      series_labels={"net_sales": "Net sales"},
                      data=rows)] if rows else [],
        tables=[Table(title="Daypart breakdown",
                      columns=["daypart", "net_sales", "covers", "checks",
                               "sales_per_cover"], rows=rows)] if rows else [],
        period=period.to_dict(), scope=scope_dict(restaurant_ids),
        assumptions=["The POS extract reports lunch and dinner only; it carries no "
                     "menu-item or category detail."],
    )


def reservations_insight(restaurant_ids: list[int], period: Period) -> Insight:
    totals = reservations_totals(restaurant_ids, period)
    sales = sales_totals(restaurant_ids, period)
    by_restaurant = reservations_by_restaurant(restaurant_ids, period)

    booked = int(totals.first.get("booked_covers") or 0)
    no_shows = int(totals.first.get("no_shows") or 0)
    covers = int(sales.first.get("covers") or 0)
    arrived = max(0, booked - no_shows)

    metrics = [
        make_metric("booked_covers", booked),
        make_metric("no_shows", no_shows),
        make_metric("no_show_rate", safe_div(no_shows, booked) * 100
                    if booked else None, kind="calculated"),
        make_metric("booked_share", safe_div(arrived, covers) * 100
                    if covers else None, kind="calculated"),
        make_metric("covers", covers),
    ]

    rows = [{"restaurant_name": r["restaurant_name"],
             "booked_covers": int(r["booked_covers"]),
             "no_shows": int(r["no_shows"]),
             "no_show_rate": round(float(r["no_show_rate"]), 2)
             if r["no_show_rate"] is not None else None} for r in by_restaurant.rows]

    scope = scope_dict(restaurant_ids)
    headline = (
        f"Over {period.label}, {scope['label']} booked {fmt_number(booked)} covers "
        f"with {fmt_number(no_shows)} no-shows "
        f"({fmt_pct(safe_div(no_shows, booked) * 100 if booked else None)}). "
        f"Reserved guests were {fmt_pct(safe_div(arrived, covers) * 100 if covers else None)} "
        f"of the {fmt_number(covers)} covers served; the rest walked in."
        if booked else f"No reservation records for {scope['label']} over {period.label}."
    )
    return Insight(
        headline=headline, metrics=metrics,
        evidence=[evidence_from(totals), evidence_from(sales),
                  evidence_from(by_restaurant)],
        charts=[Chart(chart_type="bar", title="No-show rate by restaurant",
                      x_key="restaurant_name", y_keys=["no_show_rate"], unit="%",
                      series_labels={"no_show_rate": "No-show rate"},
                      data=rows)] if rows else [],
        tables=[Table(title="Reservations", columns=list(rows[0].keys()),
                      rows=rows)] if rows else [],
        period=period.to_dict(), scope=scope,
        assumptions=["Booked covers and no-shows come from the reservations extract; "
                     "covers served come from the POS extract.",
                     "Walk-in share is inferred as covers served minus reserved "
                     "covers that arrived."],
    )


def guest_satisfaction_insight(restaurant_ids: list[int], period: Period) -> Insight:
    totals = survey_totals(restaurant_ids, period)
    by_restaurant = survey_by_restaurant(restaurant_ids, period)
    daily = survey_by_day(restaurant_ids, period)

    score = totals.first.get("guest_score")
    score = float(score) if score is not None else None
    responses = int(totals.first.get("responses") or 0)

    rows = [{"restaurant_name": r["restaurant_name"],
             "guest_score": round(float(r["guest_score"]), 2)
             if r["guest_score"] is not None else None,
             "responses": int(r["responses"])} for r in by_restaurant.rows]

    chart_rows = [{"business_date": r["business_date"],
                   "guest_score": round(float(r["guest_score"]), 3)}
                  for r in daily.rows if r["guest_score"] is not None]

    scope = scope_dict(restaurant_ids)
    best = rows[0] if rows else {}
    worst = rows[-1] if rows else {}
    headline = (
        f"Guest satisfaction for {scope['label']} over {period.label} averaged "
        f"{score:.2f} out of 5 across {fmt_number(responses)} responses."
        if score is not None else
        f"No survey responses for {scope['label']} over {period.label}."
    )
    if len(rows) > 1:
        headline += (f" {best['restaurant_name']} scores highest at "
                     f"{best['guest_score']}; {worst['restaurant_name']} lowest at "
                     f"{worst['guest_score']}.")

    return Insight(
        headline=headline,
        metrics=[make_metric("guest_score", score),
                 make_metric("survey_responses", responses)],
        evidence=[evidence_from(totals), evidence_from(by_restaurant),
                  evidence_from(daily)],
        charts=[Chart(chart_type="line", title="Guest score by day",
                      x_key="business_date", y_keys=["guest_score"], unit="",
                      series_labels={"guest_score": "Guest score"},
                      data=chart_rows)] if len(chart_rows) > 1 else [],
        tables=[Table(title="Guest satisfaction",
                      columns=["restaurant_name", "guest_score", "responses"],
                      rows=rows)] if rows else [],
        period=period.to_dict(), scope=scope,
        assumptions=["The portfolio score is weighted by the number of responses "
                     "each day contributed, not a plain average of daily averages."],
    )


def business_summary_insight(restaurant_ids: list[int], period: Period) -> Insight:
    sales = sales_insight(restaurant_ids, period, compare=True)
    labor = labor_insight(restaurant_ids, period)
    guest = guest_satisfaction_insight(restaurant_ids, period)
    reservations = reservations_insight(restaurant_ids, period)
    comparison = restaurant_comparison_insight(restaurant_ids, period)

    net = sales.metric("net_sales")
    labor_pct = labor.metric("labor_pct")
    check = sales.metric("average_check")
    covers = sales.metric("covers")
    score = guest.metric("guest_score")
    no_show = reservations.metric("no_show_rate")

    delta_text = ""
    if net and net.delta_pct is not None:
        direction = "up" if net.delta_pct >= 0 else "down"
        delta_text = (f" That is {direction} {abs(net.delta_pct):.1f}% against the "
                      "prior period.")

    headline = (
        f"{period.label}: {net.display if net else 'n/a'} net sales, "
        f"{covers.display if covers else 'n/a'} covers, "
        f"{check.display if check else 'n/a'} average check, labour at "
        f"{labor_pct.display if labor_pct else 'n/a'}, guest score "
        f"{score.display if score else 'n/a'}, no-shows "
        f"{no_show.display if no_show else 'n/a'}.{delta_text}"
    )

    return Insight(
        headline=headline,
        metrics=[m for m in sales.metrics
                 if m.metric_id in {"net_sales", "checks", "average_check", "covers"}]
        + [m for m in labor.metrics if m.metric_id in {"labor_cost", "labor_pct"}]
        + [m for m in guest.metrics if m.metric_id == "guest_score"]
        + [m for m in reservations.metrics if m.metric_id == "no_show_rate"],
        evidence=sales.evidence + labor.evidence[:2] + guest.evidence[:1],
        charts=sales.charts + labor.charts,
        tables=comparison.tables,
        period=period.to_dict(), scope=scope_dict(restaurant_ids),
        warnings=sales.warnings + labor.warnings,
        assumptions=sales.assumptions + labor.assumptions[:1],
    )


def anomaly_insight(restaurant_ids: list[int], period: Period) -> Insight:
    """Flag days where revenue or labour percentage moved outside the norm.

    Deterministic statistics only: a day is flagged when it sits more than two
    standard deviations from that restaurant's mean for the period. This
    describes what moved; it does not assert why.
    """
    ids = restaurant_ids or all_restaurant_ids()
    findings: list[dict[str, Any]] = []
    evidence: list[Evidence] = []

    for rid in ids:
        daily_sales = sales_by_day([rid], period)
        daily_labor = labor_by_day([rid], period)
        if not evidence:
            evidence.extend([evidence_from(daily_sales), evidence_from(daily_labor)])
        values = [float(r["net_sales"]) for r in daily_sales.rows]
        if len(values) < 7:
            continue
        mean = sum(values) / len(values)
        std = (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5
        name = restaurant_names([rid])[0]
        labor_lookup = {r["business_date"]: float(r["labor_cost"])
                        for r in daily_labor.rows}

        for row in daily_sales.rows:
            value = float(row["net_sales"])
            if std > 0 and abs(value - mean) > 2 * std:
                findings.append({
                    "restaurant_name": name, "business_date": row["business_date"],
                    "type": "revenue above trend" if value > mean else "revenue drop",
                    "value": round(value, 2), "expected": round(mean, 2),
                    "delta_pct": round((value - mean) / mean * 100, 1),
                })
            day_labor = labor_lookup.get(row["business_date"])
            if day_labor is not None and value:
                pct = day_labor / value * 100
                if pct > 38:
                    findings.append({
                        "restaurant_name": name, "business_date": row["business_date"],
                        "type": "labor percentage high", "value": round(pct, 1),
                        "expected": 30.0, "delta_pct": round(pct - 30.0, 1),
                    })

    findings.sort(key=lambda f: abs(f["delta_pct"]), reverse=True)
    findings = findings[:15]

    headline = (
        f"Found {len(findings)} exception day(s) over {period.label}: days more than "
        "two standard deviations from that restaurant's mean, or labour above 38% "
        "of sales."
        if findings else f"No exceptions over {period.label} on the thresholds used."
    )
    return Insight(
        headline=headline, metrics=[], evidence=evidence,
        tables=[Table(title="Exceptions",
                      columns=["restaurant_name", "business_date", "type", "value",
                               "expected", "delta_pct"],
                      rows=findings)] if findings else [],
        period=period.to_dict(), scope=scope_dict(restaurant_ids),
        assumptions=[
            "Exceptions are statistical outliers, not explanations - the cause "
            "still needs investigation.",
            "Revenue threshold: more than 2 standard deviations from the period mean.",
            "Labour threshold: daily labour cost above 38% of that day's net sales.",
        ],
    )


def data_quality_insight() -> Insight:
    """What the pipeline knows about its own gaps."""
    issues = open_data_quality_issues()
    rows = [{"feed": i["source_system"], "table": i["target_table"],
             "check": i["check_name"], "status": i["status"],
             "details": i["details"] or ""} for i in issues]
    headline = (
        f"{len(rows)} data quality check(s) are not passing on the loaded feeds."
        if rows else "All data quality checks are passing on the loaded feeds."
    )
    if rows:
        headline += " " + rows[0]["details"]
    return Insight(
        headline=headline,
        tables=[Table(title="Open data quality issues",
                      columns=["feed", "table", "check", "status", "details"],
                      rows=rows)] if rows else [],
        period={"label": "current load"}, scope=scope_dict([]),
        warnings=["Figures covering an affected feed are reported with the gap "
                  "stated rather than silently adjusted."] if rows else [],
        assumptions=["Checks run at load time: schema, validity, completeness and "
                     "reconciliation against the source files."],
    )


# ---------------------------------------------------------------------------
# Dashboard aggregate (GET /api/dashboard)
# ---------------------------------------------------------------------------

def dashboard_payload(days: int = 30) -> dict[str, Any]:
    anchor = latest_business_date()
    period = Period(max(anchor - timedelta(days=days - 1), earliest_business_date()),
                    anchor, f"last {days} days")
    today = Period(anchor, anchor, anchor.isoformat())

    totals = sales_totals([], period)
    labor = labor_totals([], period)
    comparable = sales_where_labor_reported([], period)
    gaps = labor_coverage_gaps([], period)
    today_totals = sales_totals([], today)
    daily = sales_by_day([], period)
    labor_daily = labor_by_day([], period)
    by_restaurant = sales_by_restaurant([], period)
    labor_by_rest = labor_by_restaurant([], period)
    dayparts = sales_by_daypart([], period)
    survey = survey_totals([], period)
    survey_rest = survey_by_restaurant([], period)
    reservations = reservations_totals([], period)

    net = float(totals.first.get("net_sales") or 0)
    cost = float(labor.first.get("labor_cost") or 0)
    comparable_sales = float(comparable.first.get("net_sales") or 0)
    checks = int(totals.first.get("checks") or 0)
    covers = int(totals.first.get("covers") or 0)
    booked = int(reservations.first.get("booked_covers") or 0)
    no_shows = int(reservations.first.get("no_shows") or 0)
    seat_hours, _seat_days = capacity_for([], period)

    labor_lookup = {r["business_date"]: float(r["labor_cost"]) for r in labor_daily.rows}
    trend = [{"business_date": r["business_date"],
              "net_sales": round(float(r["net_sales"]), 2),
              "labor_cost": round(labor_lookup.get(r["business_date"], 0.0), 2),
              "covers": int(r["covers"])} for r in daily.rows]

    labor_rest = {r["restaurant_id"]: r for r in labor_by_rest.rows}
    survey_lookup = {r["restaurant_name"]: r for r in survey_rest.rows}
    restaurants = []
    for r in by_restaurant.rows:
        lab = labor_rest.get(r["restaurant_id"], {})
        r_net = float(r["net_sales"])
        r_cost = float(lab.get("labor_cost") or 0)
        seat_hrs = float(r["seat_count"]) * float(r["open_hours"]) * (int(r["days"]) or 1)
        guest = survey_lookup.get(r["restaurant_name"], {})
        restaurants.append({
            "restaurant_name": r["restaurant_name"],
            "net_sales": round(r_net, 2),
            "checks": int(r["checks"]),
            "covers": int(r["covers"]),
            "average_check": round(r_net / int(r["checks"]), 2) if r["checks"] else None,
            "labor_cost": round(r_cost, 2),
            "labor_pct": round(r_cost / r_net * 100, 2) if r_net else None,
            "revpash": round(r_net / seat_hrs, 2) if seat_hrs else None,
            "guest_score": round(float(guest["guest_score"]), 2)
            if guest.get("guest_score") is not None else None,
        })

    return {
        "period": period.to_dict(),
        "kpis": {
            "net_sales": round(net, 2),
            "checks": checks,
            "average_check": round(net / checks, 2) if checks else None,
            "covers": covers,
            "labor_cost": round(cost, 2),
            "labor_pct": round(cost / comparable_sales * 100, 2)
            if comparable_sales else None,
            "labor_hours": round(float(labor.first.get("labor_hours") or 0), 1),
            "revpash": round(net / seat_hours, 2) if seat_hours else None,
            "guest_score": round(float(survey.first["guest_score"]), 2)
            if survey.first.get("guest_score") is not None else None,
            "no_show_rate": round(no_shows / booked * 100, 2) if booked else None,
            "booked_covers": booked,
            "latest_day_net_sales": round(float(today_totals.first.get("net_sales") or 0), 2),
            "latest_day": anchor.isoformat(),
        },
        "revenue_trend": trend,
        "restaurants": restaurants,
        "dayparts": [{"daypart": r["daypart"].title(),
                      "net_sales": round(float(r["net_sales"]), 2),
                      "covers": int(r["covers"])} for r in dayparts.rows],
        "labor_coverage_gaps": [{"business_date": g["business_date"],
                                 "restaurant_name": g["restaurant_name"]}
                                for g in gaps.rows],
        "data_quality": open_data_quality_issues(),
        "metric_definitions": {
            k: {"name": v["name"], "unit": v["unit"], "definition": v["definition"]}
            for k, v in METRICS.items()
        },
    }


__all__ = [
    "METRICS", "Period", "UNAVAILABLE", "all_restaurant_ids", "anomaly_insight",
    "business_summary_insight", "capacity_for", "clear_caches",
    "dashboard_payload", "data_quality_insight", "daypart_insight",
    "earliest_business_date", "evidence_from", "fmt_money", "fmt_number",
    "fmt_pct", "guest_satisfaction_insight", "id_list_clause", "labor_insight",
    "latest_business_date", "make_metric", "metric_definition", "parse_period",
    "reservations_insight", "resolve_restaurants", "restaurant_comparison_insight",
    "restaurant_directory", "restaurant_names", "safe_div", "sales_insight",
    "scope_dict", "unsupported_insight",
]
