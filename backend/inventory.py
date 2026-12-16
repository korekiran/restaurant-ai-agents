"""Agent 2 - Inventory Intelligence.

Stock, consumption, waste, supplier pricing, a deliberately simple demand
forecast and reorder proposals. The arithmetic is the kind an operator can
check on paper:

    average daily usage = usage over the trailing window / days in the window
    safety stock        = average daily usage x safety stock days
    reorder point       = average daily usage x supplier lead time + safety stock
    inventory position  = on hand - reserved + on order
    recommended order   = max(0, par level - inventory position), rounded up
                          to the supplier's pack size

Observed stock, estimated consumption, forecast demand and recommended order
quantities are kept distinct everywhere - each metric carries its `kind`, and
the UI labels forecasts and recommendations differently from measured values.

Purchase orders are proposals. Nothing here writes to the database or contacts
a supplier; `requires_human_approval` is set on every recommendation.
"""
from __future__ import annotations

import math
import re
from datetime import date, timedelta
from typing import Any

from analytics import (
    Period,
    all_restaurant_ids,
    evidence_from,
    fmt_money,
    id_list_clause,
    latest_business_date,
    scope_dict,
)
from database import QueryResult, run_query
from schemas import Chart, Evidence, Insight, Metric, Table

# ---------------------------------------------------------------------------
# Inventory metric dictionary
# ---------------------------------------------------------------------------

INVENTORY_METRICS: dict[str, dict[str, str]] = {
    "on_hand_qty": {
        "name": "On-hand quantity", "unit": "stock units",
        "definition": "Counted stock in the ingredient's stock unit of measure, "
                      "as of the latest inventory date.",
    },
    "available_qty": {
        "name": "Available quantity", "unit": "stock units",
        "definition": "On-hand minus quantity reserved for committed production.",
    },
    "on_order_qty": {
        "name": "On order", "unit": "stock units",
        "definition": "Quantity on open purchase orders not yet received.",
    },
    "inventory_position": {
        "name": "Inventory position", "unit": "stock units",
        "definition": "Available quantity plus quantity on order. The number "
                      "reorder decisions are made against.",
    },
    "inventory_value": {
        "name": "Inventory value", "unit": "USD",
        "definition": "On-hand quantity x unit cost, summed across items.",
    },
    "avg_daily_usage": {
        "name": "Average daily usage", "unit": "stock units/day",
        "definition": "Recorded USAGE movements over the trailing window divided "
                      "by the number of days in that window.",
    },
    "days_of_cover": {
        "name": "Days of cover", "unit": "days",
        "definition": "Available quantity divided by average daily usage.",
    },
    "reorder_point": {
        "name": "Reorder point", "unit": "stock units",
        "definition": "Average daily usage x supplier lead time + safety stock.",
    },
    "safety_stock": {
        "name": "Safety stock", "unit": "stock units",
        "definition": "Average daily usage x the item's safety stock days.",
    },
    "recommended_qty": {
        "name": "Recommended order quantity", "unit": "stock units",
        "definition": "max(0, par level - inventory position), rounded up to the "
                      "supplier's pack size. A proposal requiring human approval.",
    },
    "order_cost": {
        "name": "Estimated order cost", "unit": "USD",
        "definition": "Packs ordered x the supplier's price per purchase unit.",
    },
    "waste_qty": {
        "name": "Waste quantity", "unit": "stock units",
        "definition": "Sum of WASTE movements over the period.",
    },
    "waste_value": {
        "name": "Waste value", "unit": "USD",
        "definition": "Waste quantity valued at the movement's unit cost.",
    },
    "waste_pct": {
        "name": "Waste as % of usage", "unit": "%",
        "definition": "Waste value divided by product used (USAGE value) x 100.",
    },
    "usage_qty": {
        "name": "Quantity used", "unit": "stock units",
        "definition": "Sum of USAGE movements (recipe depletion) over the period.",
    },
    "usage_value": {
        "name": "Cost of product used", "unit": "USD",
        "definition": "USAGE movements valued at unit cost - the food cost of the period.",
    },
    "forecast_qty": {
        "name": "Forecast demand", "unit": "stock units",
        "definition": "Weekday-aware moving average of recent usage, projected "
                      "over the requested horizon. A forecast, not a measurement.",
    },
    "forecast_mape": {
        "name": "Forecast error (MAPE)", "unit": "%",
        "definition": "Mean absolute percentage error of the same method "
                      "backtested over the most recent 14 days.",
    },
}

USAGE_WINDOW_DAYS = 28       # trailing window for average daily usage
BACKTEST_DAYS = 14           # holdout used to report forecast error


def _metric(metric_id: str, value: float | None, *, kind: str = "observed",
            unit_override: str | None = None, digits: int = 2) -> Metric:
    spec = INVENTORY_METRICS.get(metric_id, {"name": metric_id, "unit": "", "definition": ""})
    unit = unit_override or spec["unit"]
    if value is None:
        display = "n/a"
    elif unit == "USD":
        display = fmt_money(value)
    elif unit == "%":
        display = f"{value:.1f}%"
    elif unit == "days":
        display = f"{value:.1f} days"
    else:
        display = f"{value:,.{digits}f}"
    return Metric(
        metric_id=metric_id, name=spec["name"], definition=spec["definition"],
        value=None if value is None else round(float(value), 4), unit=unit,
        display=display, kind=kind,  # type: ignore[arg-type]
    )


def _scope(restaurant_ids: list[int], params: dict[str, Any], column: str) -> str:
    if not restaurant_ids:
        return ""
    clause, bound = id_list_clause(restaurant_ids)
    params.update(bound)
    return f" AND {column} IN ({clause})"


# ---------------------------------------------------------------------------
# Ingredient resolution
# ---------------------------------------------------------------------------

_STOPWORDS = {
    "how", "much", "many", "do", "we", "have", "at", "each", "the", "of", "in",
    "our", "what", "is", "are", "for", "this", "weekend", "week", "today",
    "restaurant", "restaurants", "stock", "inventory", "left", "will", "run",
    "out", "when", "which", "ingredients", "ingredient", "low", "running",
    "enough", "and", "or", "me", "show", "list", "tell", "need", "reorder",
    "order", "should", "cost", "price", "supplier", "suppliers", "waste",
    "wasted", "usage", "used", "use", "per", "last", "next", "days", "day",
    "expiring", "expire", "value", "tied", "up", "all", "any", "from", "on",
    # Service periods and generic business words appear inside ingredient names
    # ("Dinner Roll", "House Red"), so they must not pull a question into the
    # inventory agent on their own.
    "dinner", "lunch", "breakfast", "brunch", "service", "business", "house",
    "classic", "local", "prime", "organic", "reserve", "imported", "much",
    "many", "total", "average", "best", "worst", "compare", "versus",
}


def resolve_ingredients(text: str, limit: int = 40) -> list[dict[str, Any]]:
    """Find ingredients mentioned in a question.

    Matches whole words against ingredient names so "chicken" returns every
    chicken item while "mozzarella" returns the mozzarella family.
    """
    tokens = [t for t in re.findall(r"[a-z]+", text.lower())
              if len(t) > 2 and t not in _STOPWORDS]
    if not tokens:
        return []
    rows = run_query(
        "SELECT ingredient_id, ingredient_name, category, stock_uom, unit_cost, "
        "shelf_life_days, safety_stock_days FROM ingredients WHERE is_active = 1"
    ).rows
    scored: list[tuple[int, dict[str, Any]]] = []
    for row in rows:
        name = row["ingredient_name"].lower()
        words = set(re.findall(r"[a-z]+", name))
        hits = sum(1 for t in tokens if t in words)
        if hits:
            # Prefer multi-word matches and the unsuffixed base item.
            score = hits * 10 - len(name.split())
            scored.append((score, row))
    scored.sort(key=lambda s: (-s[0], s[1]["ingredient_name"]))
    return [row for _score, row in scored[:limit]]


# ---------------------------------------------------------------------------
# Certified queries
# ---------------------------------------------------------------------------

def stock_query(restaurant_ids: list[int], ingredient_ids: list[int] | None = None,
                only_low: bool = False, limit: int = 200) -> QueryResult:
    params: dict[str, Any] = {}
    where = _scope(restaurant_ids, params, "inv.restaurant_id")
    if ingredient_ids:
        clause, bound = id_list_clause(ingredient_ids, "i")
        params.update(bound)
        where += f" AND inv.ingredient_id IN ({clause})"
    if only_low:
        where += " AND inv.available_qty < inv.reorder_point"
    return run_query(
        f"""
        SELECT r.restaurant_name                        AS restaurant_name,
               inv.restaurant_id                        AS restaurant_id,
               ing.ingredient_name                      AS ingredient_name,
               inv.ingredient_id                        AS ingredient_id,
               ing.category                             AS category,
               inv.on_hand_qty                          AS on_hand_qty,
               inv.reserved_qty                         AS reserved_qty,
               inv.on_order_qty                         AS on_order_qty,
               inv.available_qty                        AS available_qty,
               inv.stock_uom                            AS stock_uom,
               inv.unit_cost                            AS unit_cost,
               inv.stock_value                          AS stock_value,
               inv.reorder_point                        AS reorder_point,
               inv.par_level                            AS par_level,
               inv.earliest_expiry_date                 AS earliest_expiry_date,
               inv.as_of_date                           AS as_of_date,
               sup.supplier_name                        AS supplier_name,
               sup.supplier_id                          AS supplier_id,
               sup.lead_time_days                       AS lead_time_days,
               ing.safety_stock_days                    AS safety_stock_days
        FROM inventory inv
        JOIN restaurants r ON r.restaurant_id = inv.restaurant_id
        JOIN ingredients ing ON ing.ingredient_id = inv.ingredient_id
        LEFT JOIN suppliers sup ON sup.supplier_id = inv.primary_supplier_id
        WHERE 1 = 1{where}
        ORDER BY inv.available_qty / (CASE WHEN inv.reorder_point > 0
                                      THEN inv.reorder_point ELSE 1 END),
                 ing.ingredient_name
        LIMIT {int(limit)}
        """,
        params,
    )


def usage_query(restaurant_ids: list[int], period: Period,
                ingredient_ids: list[int] | None = None,
                movement_type: str = "USAGE", by_day: bool = False) -> QueryResult:
    params: dict[str, Any] = {
        "start": period.start.isoformat(), "end": period.end.isoformat(),
        "mtype": movement_type,
    }
    where = _scope(restaurant_ids, params, "m.restaurant_id")
    if ingredient_ids:
        clause, bound = id_list_clause(ingredient_ids, "i")
        params.update(bound)
        where += f" AND m.ingredient_id IN ({clause})"
    group = "m.business_date" if by_day else "ing.ingredient_id, ing.ingredient_name"
    select = ("m.business_date AS business_date" if by_day
              else "ing.ingredient_id AS ingredient_id, "
                   "ing.ingredient_name AS ingredient_name, "
                   "ing.stock_uom AS stock_uom")
    return run_query(
        f"""
        SELECT {select},
               COALESCE(SUM(-m.quantity), 0)            AS quantity,
               COALESCE(SUM(-m.value_usd), 0)           AS value_usd
        FROM inventory_movements m
        JOIN ingredients ing ON ing.ingredient_id = m.ingredient_id
        WHERE m.movement_type = :mtype
          AND m.business_date BETWEEN :start AND :end{where}
        GROUP BY {group}
        ORDER BY value_usd DESC
        """,
        params,
    )


def daily_usage_series(restaurant_id: int, ingredient_id: int,
                       days: int = 56) -> QueryResult:
    anchor = latest_business_date()
    start = anchor - timedelta(days=days - 1)
    return run_query(
        """
        SELECT m.business_date                          AS business_date,
               COALESCE(SUM(-m.quantity), 0)            AS quantity
        FROM inventory_movements m
        WHERE m.movement_type = 'USAGE'
          AND m.restaurant_id = :rid
          AND m.ingredient_id = :iid
          AND m.business_date BETWEEN :start AND :end
        GROUP BY m.business_date
        ORDER BY m.business_date
        """,
        {"rid": restaurant_id, "iid": ingredient_id,
         "start": start.isoformat(), "end": anchor.isoformat()},
    )


def average_daily_usage(restaurant_ids: list[int],
                        ingredient_ids: list[int] | None = None,
                        window_days: int = USAGE_WINDOW_DAYS) -> QueryResult:
    anchor = latest_business_date()
    start = anchor - timedelta(days=window_days - 1)
    params: dict[str, Any] = {"start": start.isoformat(), "end": anchor.isoformat(),
                              "window": float(window_days)}
    where = _scope(restaurant_ids, params, "m.restaurant_id")
    if ingredient_ids:
        clause, bound = id_list_clause(ingredient_ids, "i")
        params.update(bound)
        where += f" AND m.ingredient_id IN ({clause})"
    return run_query(
        f"""
        SELECT m.restaurant_id                          AS restaurant_id,
               m.ingredient_id                          AS ingredient_id,
               COALESCE(SUM(-m.quantity), 0) / :window  AS avg_daily_usage,
               COALESCE(SUM(-m.quantity), 0)            AS window_usage
        FROM inventory_movements m
        WHERE m.movement_type = 'USAGE'
          AND m.business_date BETWEEN :start AND :end{where}
        GROUP BY m.restaurant_id, m.ingredient_id
        """,
        params,
    )


def supplier_price_query(ingredient_ids: list[int]) -> QueryResult:
    clause, params = id_list_clause(ingredient_ids, "i")
    if not clause:
        clause, params = ":i0", {"i0": -1}
    return run_query(
        f"""
        SELECT ing.ingredient_name                      AS ingredient_name,
               sp.ingredient_id                         AS ingredient_id,
               s.supplier_name                          AS supplier_name,
               s.supplier_id                            AS supplier_id,
               s.lead_time_days                         AS lead_time_days,
               s.on_time_target_pct                     AS on_time_target_pct,
               sp.pack_description                      AS pack_description,
               sp.pack_size                             AS pack_size,
               sp.purchase_uom                          AS purchase_uom,
               sp.price_per_purchase_uom                AS price_per_purchase_uom,
               sp.price_per_stock_uom                   AS price_per_stock_uom,
               ing.stock_uom                            AS stock_uom,
               sp.is_preferred                          AS is_preferred
        FROM supplier_prices sp
        JOIN suppliers s ON s.supplier_id = sp.supplier_id
        JOIN ingredients ing ON ing.ingredient_id = sp.ingredient_id
        WHERE sp.ingredient_id IN ({clause})
        ORDER BY ing.ingredient_name, sp.price_per_stock_uom
        """,
        params,
    )


def supplier_performance_query() -> QueryResult:
    """On-time delivery measured from the purchase order ledger, not a stored rate."""
    return run_query(
        """
        SELECT s.supplier_name                          AS supplier_name,
               s.lead_time_days                         AS lead_time_days,
               s.on_time_target_pct                     AS on_time_target_pct,
               COUNT(*)                                 AS purchase_orders,
               SUM(CASE WHEN po.days_late = 0 THEN 1 ELSE 0 END) AS on_time_orders,
               100.0 * SUM(CASE WHEN po.days_late = 0 THEN 1 ELSE 0 END)
                     / COUNT(*)                         AS on_time_pct,
               AVG(po.days_late)                        AS avg_days_late,
               SUM(po.total_cost)                       AS total_spend
        FROM purchase_orders po
        JOIN suppliers s ON s.supplier_id = po.supplier_id
        GROUP BY s.supplier_id, s.supplier_name, s.lead_time_days, s.on_time_target_pct
        ORDER BY on_time_pct
        """
    )


# ---------------------------------------------------------------------------
# Forecasting (simple, explainable)
# ---------------------------------------------------------------------------

def weekday_forecast(restaurant_id: int, ingredient_id: int,
                     horizon_days: int = 7) -> dict[str, Any]:
    """Weekday-aware moving average with a 14-day backtest.

    Deliberately simple: demand for a given weekday is the mean of that
    weekday's recent usage, blended with the overall recent mean to damp noise.
    Anything more sophisticated would need more history than 90 days.
    """
    series = daily_usage_series(restaurant_id, ingredient_id, days=56)
    rows = [(date.fromisoformat(r["business_date"]), float(r["quantity"]))
            for r in series.rows]
    if not rows:
        return {"daily": [], "total": 0.0, "mape": None, "evidence": series,
                "method": "no usage history"}

    def build_model(observations: list[tuple[date, float]]) -> tuple[dict[int, float], float]:
        by_weekday: dict[int, list[float]] = {}
        for day, qty in observations:
            by_weekday.setdefault(day.weekday(), []).append(qty)
        overall = sum(q for _d, q in observations) / len(observations)
        weekday_mean = {wd: sum(v) / len(v) for wd, v in by_weekday.items()}
        return weekday_mean, overall

    def predict(weekday_mean: dict[int, float], overall: float, day: date) -> float:
        base = weekday_mean.get(day.weekday(), overall)
        return 0.65 * base + 0.35 * overall

    # Backtest: fit on everything before the holdout, score on the holdout.
    mape = None
    if len(rows) > BACKTEST_DAYS + 7:
        train, holdout = rows[:-BACKTEST_DAYS], rows[-BACKTEST_DAYS:]
        wd_mean, overall = build_model(train)
        errors = [abs(predict(wd_mean, overall, d) - actual) / actual
                  for d, actual in holdout if actual > 0]
        if errors:
            mape = sum(errors) / len(errors) * 100.0

    wd_mean, overall = build_model(rows)
    anchor = latest_business_date()
    daily = []
    for offset in range(1, horizon_days + 1):
        day = anchor + timedelta(days=offset)
        daily.append({"business_date": day.isoformat(),
                      "day_name": day.strftime("%a"),
                      "forecast_qty": round(predict(wd_mean, overall, day), 3)})
    return {
        "daily": daily,
        "total": round(sum(d["forecast_qty"] for d in daily), 3),
        "mape": None if mape is None else round(mape, 1),
        "evidence": series,
        "method": "weekday-aware moving average (65% weekday mean / 35% overall mean)",
    }


# ---------------------------------------------------------------------------
# Insight builders
# ---------------------------------------------------------------------------

def stock_insight(restaurant_ids: list[int], ingredient_ids: list[int] | None,
                  question: str = "") -> Insight:
    result = stock_query(restaurant_ids, ingredient_ids, limit=200)
    rows = result.rows
    if not rows:
        return Insight(
            headline="No stock records matched that ingredient or restaurant.",
            evidence=[evidence_from(result)], scope=scope_dict(restaurant_ids),
            warnings=["The warehouse has no inventory row for that combination."],
        )

    total_value = sum(float(r["stock_value"]) for r in rows)
    display_rows = [{
        "restaurant_name": r["restaurant_name"],
        "ingredient_name": r["ingredient_name"],
        "on_hand_qty": round(float(r["on_hand_qty"]), 2),
        "available_qty": round(float(r["available_qty"]), 2),
        "on_order_qty": round(float(r["on_order_qty"]), 2),
        "stock_uom": r["stock_uom"],
        "reorder_point": round(float(r["reorder_point"]), 2),
        "stock_value": round(float(r["stock_value"]), 2),
        "supplier_name": r["supplier_name"],
    } for r in rows[:60]]

    as_of = rows[0]["as_of_date"]
    names = sorted({r["ingredient_name"] for r in rows})
    if len(names) == 1:
        per_restaurant = ", ".join(
            f"{r['restaurant_name']} {float(r['on_hand_qty']):,.1f} {r['stock_uom']}"
            for r in rows
        )
        headline = f"{names[0]} on hand as of {as_of}: {per_restaurant}."
    else:
        headline = (
            f"{len(rows)} stock records matched across "
            f"{len({r['restaurant_name'] for r in rows})} restaurant(s), "
            f"{fmt_money(total_value)} of inventory value, as of {as_of}."
        )

    charts = []
    if len(names) == 1 and len(rows) > 1:
        charts.append(Chart(
            chart_type="bar", title=f"{names[0]} on hand by restaurant",
            x_key="restaurant_name", y_keys=["on_hand_qty"],
            unit=rows[0]["stock_uom"], series_labels={"on_hand_qty": "On hand"},
            data=[{"restaurant_name": r["restaurant_name"],
                   "on_hand_qty": round(float(r["on_hand_qty"]), 2)} for r in rows],
        ))

    return Insight(
        headline=headline,
        metrics=[
            _metric("on_hand_qty", sum(float(r["on_hand_qty"]) for r in rows)),
            _metric("available_qty", sum(float(r["available_qty"]) for r in rows)),
            _metric("inventory_value", total_value),
        ],
        evidence=[evidence_from(result)],
        charts=charts,
        tables=[Table(title=f"Stock on hand (as of {as_of})",
                      columns=list(display_rows[0].keys()), rows=display_rows)],
        period={"as_of": as_of, "label": f"stock as of {as_of}"},
        scope=scope_dict(restaurant_ids),
        assumptions=["Quantities are in each ingredient's stock unit of measure.",
                     "Available quantity excludes stock reserved for committed production."],
    )


def low_stock_insight(restaurant_ids: list[int], limit: int = 25) -> Insight:
    result = stock_query(restaurant_ids, None, only_low=True, limit=limit)
    usage = average_daily_usage(restaurant_ids)
    usage_lookup = {(u["restaurant_id"], u["ingredient_id"]): float(u["avg_daily_usage"])
                    for u in usage.rows}

    rows = []
    for r in result.rows:
        avg = usage_lookup.get((r["restaurant_id"], r["ingredient_id"]), 0.0)
        available = float(r["available_qty"])
        cover = available / avg if avg > 0 else None
        rows.append({
            "restaurant_name": r["restaurant_name"],
            "ingredient_name": r["ingredient_name"],
            "available_qty": round(available, 2),
            "stock_uom": r["stock_uom"],
            "reorder_point": round(float(r["reorder_point"]), 2),
            "on_order_qty": round(float(r["on_order_qty"]), 2),
            "avg_daily_usage": round(avg, 3),
            "days_of_cover": None if cover is None else round(cover, 1),
            "expected_stockout_date": (
                (latest_business_date() + timedelta(days=math.floor(cover))).isoformat()
                if cover is not None and cover < 30 else None
            ),
            "supplier_name": r["supplier_name"],
        })

    rows.sort(key=lambda r: (r["days_of_cover"] is None, r["days_of_cover"] or 0))
    critical = [r for r in rows if (r["days_of_cover"] or 99) < 2]
    scope = scope_dict(restaurant_ids)
    headline = (
        f"{len(rows)} item(s) are below their reorder point for {scope['label']}; "
        f"{len(critical)} have under two days of cover."
        if rows else f"No items are below their reorder point for {scope['label']}."
    )
    return Insight(
        headline=headline,
        metrics=[_metric("days_of_cover", rows[0]["days_of_cover"])] if rows else [],
        evidence=[evidence_from(result), evidence_from(usage)],
        tables=[Table(title="Below reorder point",
                      columns=list(rows[0].keys()), rows=rows)] if rows else [],
        period={"as_of": latest_business_date().isoformat(),
                "label": f"stock position as of {latest_business_date().isoformat()}"},
        scope=scope,
        assumptions=[
            f"Average daily usage uses the trailing {USAGE_WINDOW_DAYS} days.",
            "Days of cover and the expected stockout date are projections, not "
            "measured values; they assume usage continues at the recent average.",
        ],
    )


def consumption_insight(restaurant_ids: list[int], period: Period,
                        ingredient_ids: list[int] | None = None,
                        top_n: int = 15) -> Insight:
    result = usage_query(restaurant_ids, period, ingredient_ids)
    rows = [{
        "ingredient_name": r["ingredient_name"],
        "quantity": round(float(r["quantity"]), 2),
        "stock_uom": r["stock_uom"],
        "value_usd": round(float(r["value_usd"]), 2),
    } for r in result.rows[:top_n]]
    total_value = sum(float(r["value_usd"]) for r in result.rows)
    total_qty = sum(float(r["quantity"]) for r in result.rows)

    by_day = usage_query(restaurant_ids, period, ingredient_ids, by_day=True)
    charts = []
    if len(by_day.rows) > 1:
        charts.append(Chart(
            chart_type="line", title="Product used per day (cost)",
            x_key="business_date", y_keys=["value_usd"], unit="USD",
            series_labels={"value_usd": "Cost of product used"},
            data=[{"business_date": r["business_date"],
                   "value_usd": round(float(r["value_usd"]), 2)} for r in by_day.rows],
        ))

    scope = scope_dict(restaurant_ids)
    if ingredient_ids and rows:
        headline = (
            f"{rows[0]['ingredient_name']} usage over {period.label} for "
            f"{scope['label']}: {rows[0]['quantity']:,.2f} {rows[0]['stock_uom']} "
            f"costing {fmt_money(rows[0]['value_usd'])}."
            if len(rows) == 1 else
            f"Usage over {period.label} across {len(result.rows)} matching items: "
            f"{fmt_money(total_value)} of product."
        )
    else:
        top = rows[0] if rows else {}
        headline = (
            f"Over {period.label}, {scope['label']} used {fmt_money(total_value)} of "
            f"product. Highest consumption: {top.get('ingredient_name', 'n/a')} at "
            f"{fmt_money(top.get('value_usd'))}."
            if rows else f"No usage recorded over {period.label}."
        )

    return Insight(
        headline=headline,
        metrics=[_metric("usage_value", total_value), _metric("usage_qty", total_qty)],
        evidence=[evidence_from(result), evidence_from(by_day)],
        charts=charts,
        tables=[Table(title=f"Consumption - {period.label}",
                      columns=["ingredient_name", "quantity", "stock_uom", "value_usd"],
                      rows=rows)] if rows else [],
        period=period.to_dict(), scope=scope,
        assumptions=["Usage is taken from the inventory movement ledger "
                     "(movement_type = USAGE); waste is reported separately."],
    )


def waste_insight(restaurant_ids: list[int], period: Period,
                  ingredient_ids: list[int] | None = None) -> Insight:
    waste = usage_query(restaurant_ids, period, ingredient_ids, movement_type="WASTE")
    used = usage_query(restaurant_ids, period, ingredient_ids, movement_type="USAGE")
    waste_value = sum(float(r["value_usd"]) for r in waste.rows)
    waste_qty = sum(float(r["quantity"]) for r in waste.rows)
    usage_value = sum(float(r["value_usd"]) for r in used.rows)
    pct = (waste_value / usage_value * 100) if usage_value else None

    rows = [{
        "ingredient_name": r["ingredient_name"],
        "waste_qty": round(float(r["quantity"]), 2),
        "stock_uom": r["stock_uom"],
        "waste_value": round(float(r["value_usd"]), 2),
    } for r in waste.rows[:15]]

    scope = scope_dict(restaurant_ids)
    headline = (
        f"{scope['label']} recorded {fmt_money(waste_value)} of waste over "
        f"{period.label}, {pct:.1f}% of the {fmt_money(usage_value)} of product used."
        if pct is not None else
        f"No waste recorded for {scope['label']} over {period.label}."
    )
    if rows:
        headline += (f" Largest contributor: {rows[0]['ingredient_name']} "
                     f"at {fmt_money(rows[0]['waste_value'])}.")

    return Insight(
        headline=headline,
        metrics=[_metric("waste_value", waste_value), _metric("waste_qty", waste_qty),
                 _metric("waste_pct", pct), _metric("usage_value", usage_value)],
        evidence=[evidence_from(waste), evidence_from(used)],
        charts=[Chart(chart_type="bar", title="Waste value by ingredient",
                      x_key="ingredient_name", y_keys=["waste_value"], unit="USD",
                      series_labels={"waste_value": "Waste value"},
                      data=rows)] if rows else [],
        tables=[Table(title=f"Waste - {period.label}",
                      columns=["ingredient_name", "waste_qty", "stock_uom", "waste_value"],
                      rows=rows)] if rows else [],
        period=period.to_dict(), scope=scope,
        assumptions=["Waste is valued at the unit cost recorded on the movement.",
                     "Waste percentage is against product used, not net sales."],
    )


def forecast_insight(restaurant_ids: list[int], ingredient_ids: list[int],
                     horizon_days: int = 7) -> Insight:
    ids = restaurant_ids or all_restaurant_ids()
    if not ingredient_ids:
        return Insight(
            headline="Name an ingredient to forecast, for example "
                     "\"will we have enough tomatoes this weekend?\".",
            warnings=["No ingredient matched the question."],
        )

    ingredient_id = ingredient_ids[0]
    stock = stock_query(ids, [ingredient_id], limit=20)
    stock_lookup = {r["restaurant_id"]: r for r in stock.rows}
    evidence: list[Evidence] = [evidence_from(stock)]
    rows = []
    chart_data: dict[str, dict[str, Any]] = {}
    mapes: list[float] = []

    for rid in ids:
        stock_row = stock_lookup.get(rid)
        if not stock_row:
            continue
        forecast = weekday_forecast(rid, ingredient_id, horizon_days)
        evidence.append(evidence_from(forecast["evidence"]))
        if forecast["mape"] is not None:
            mapes.append(forecast["mape"])
        available = float(stock_row["available_qty"])
        on_order = float(stock_row["on_order_qty"])
        needed = forecast["total"]
        position = available + on_order
        shortfall = max(0.0, needed - position)
        rows.append({
            "restaurant_name": stock_row["restaurant_name"],
            "available_qty": round(available, 2),
            "on_order_qty": round(on_order, 2),
            "forecast_qty": round(needed, 2),
            "stock_uom": stock_row["stock_uom"],
            "shortfall_qty": round(shortfall, 2),
            "sufficient": shortfall <= 0,
            "forecast_mape_pct": forecast["mape"],
        })
        for point in forecast["daily"]:
            bucket = chart_data.setdefault(
                point["business_date"], {"business_date": point["business_date"]}
            )
            bucket[stock_row["restaurant_name"]] = point["forecast_qty"]

    name = run_query(
        "SELECT ingredient_name, stock_uom FROM ingredients WHERE ingredient_id = :i",
        {"i": ingredient_id},
    ).first
    short = [r for r in rows if not r["sufficient"]]
    headline = (
        f"Forecast demand for {name.get('ingredient_name')} over the next "
        f"{horizon_days} days is covered at every restaurant in scope."
        if not short else
        f"Forecast demand for {name.get('ingredient_name')} over the next "
        f"{horizon_days} days exceeds stock at "
        + ", ".join(f"{r['restaurant_name']} (short "
                    f"{r['shortfall_qty']:,.1f} {r['stock_uom']})" for r in short) + "."
    )

    series_names = sorted({r["restaurant_name"] for r in rows})
    return Insight(
        headline=headline,
        metrics=[
            _metric("forecast_qty", sum(r["forecast_qty"] for r in rows), kind="forecast"),
            _metric("available_qty", sum(r["available_qty"] for r in rows)),
            _metric("forecast_mape", sum(mapes) / len(mapes) if mapes else None,
                    kind="calculated"),
        ],
        evidence=evidence,
        charts=[Chart(chart_type="line",
                      title=f"Forecast daily usage - {name.get('ingredient_name')}",
                      x_key="business_date", y_keys=series_names,
                      unit=name.get("stock_uom", ""),
                      series_labels={n: n for n in series_names},
                      data=[chart_data[k] for k in sorted(chart_data)])] if chart_data else [],
        tables=[Table(title="Forecast vs available stock",
                      columns=list(rows[0].keys()), rows=rows)] if rows else [],
        period={"label": f"next {horizon_days} days",
                "start": (latest_business_date() + timedelta(days=1)).isoformat(),
                "end": (latest_business_date() + timedelta(days=horizon_days)).isoformat()},
        scope=scope_dict(ids),
        assumptions=[
            "Forecast values are projections, not measurements.",
            "Method: weekday-aware moving average over the trailing 8 weeks; "
            "error is backtested on the most recent 14 days (MAPE).",
            "Assumes no menu change and no unusual event in the forecast window.",
        ],
    )


def reorder_insight(restaurant_ids: list[int], limit: int = 20,
                    ingredient_ids: list[int] | None = None) -> Insight:
    """Propose what to buy. Always a proposal - never an order."""
    # When the caller names ingredients, evaluate those specifically; otherwise
    # scan everything already below its reorder point.
    stock = stock_query(restaurant_ids, ingredient_ids,
                        only_low=not ingredient_ids, limit=limit * 3)
    usage = average_daily_usage(restaurant_ids)
    usage_lookup = {(u["restaurant_id"], u["ingredient_id"]): float(u["avg_daily_usage"])
                    for u in usage.rows}

    ingredient_ids = [r["ingredient_id"] for r in stock.rows]
    prices = supplier_price_query(ingredient_ids) if ingredient_ids else None
    price_lookup: dict[int, list[dict[str, Any]]] = {}
    if prices:
        for p in prices.rows:
            price_lookup.setdefault(p["ingredient_id"], []).append(p)

    proposals = []
    for r in stock.rows:
        avg = usage_lookup.get((r["restaurant_id"], r["ingredient_id"]), 0.0)
        lead = float(r["lead_time_days"] or 2.0)
        safety_days = float(r["safety_stock_days"] or 2.0)
        safety_stock = avg * safety_days
        reorder_point = avg * lead + safety_stock
        position = float(r["available_qty"]) + float(r["on_order_qty"])
        par = float(r["par_level"])
        shortfall = max(0.0, par - position)
        if shortfall <= 0:
            continue

        options = sorted(price_lookup.get(r["ingredient_id"], []),
                         key=lambda p: float(p["price_per_stock_uom"]))
        best = options[0] if options else None
        pack_size = float(best["pack_size"]) if best else 1.0
        packs = max(1, math.ceil(shortfall / pack_size))
        order_qty = packs * pack_size
        unit_price = float(best["price_per_purchase_uom"]) if best else float(r["unit_cost"])
        cost = packs * unit_price

        proposals.append({
            "restaurant_name": r["restaurant_name"],
            "ingredient_name": r["ingredient_name"],
            "available_qty": round(float(r["available_qty"]), 2),
            "on_order_qty": round(float(r["on_order_qty"]), 2),
            "inventory_position": round(position, 2),
            "avg_daily_usage": round(avg, 3),
            "reorder_point": round(reorder_point, 2),
            "par_level": round(par, 2),
            "recommended_qty": round(order_qty, 2),
            "stock_uom": r["stock_uom"],
            "packs": packs,
            "pack_description": best["pack_description"] if best else "n/a",
            "supplier_name": best["supplier_name"] if best else r["supplier_name"],
            "lead_time_days": float(best["lead_time_days"]) if best else lead,
            "estimated_cost": round(cost, 2),
        })

    proposals.sort(key=lambda p: p["estimated_cost"], reverse=True)
    proposals = proposals[:limit]
    total_cost = sum(p["estimated_cost"] for p in proposals)
    scope = scope_dict(restaurant_ids)

    headline = (
        f"{len(proposals)} reorder proposal(s) for {scope['label']}, estimated "
        f"{fmt_money(total_cost)}. These are proposals for review - nothing has "
        "been ordered."
        if proposals else
        f"Nothing needs reordering for {scope['label']} right now."
    )

    return Insight(
        headline=headline,
        metrics=[_metric("order_cost", total_cost, kind="recommendation"),
                 _metric("recommended_qty", sum(p["recommended_qty"] for p in proposals),
                         kind="recommendation")],
        evidence=[evidence_from(stock), evidence_from(usage)]
        + ([evidence_from(prices)] if prices else []),
        tables=[Table(title="Proposed purchases (require human approval)",
                      columns=list(proposals[0].keys()), rows=proposals)] if proposals else [],
        period={"as_of": latest_business_date().isoformat(),
                "label": f"stock position as of {latest_business_date().isoformat()}"},
        scope=scope,
        requires_human_approval=True,
        assumptions=[
            "Reorder point = average daily usage x supplier lead time + safety stock.",
            "Order quantity = par level - inventory position, rounded up to pack size.",
            f"Average daily usage uses the trailing {USAGE_WINDOW_DAYS} days.",
            "Supplier chosen by lowest comparable price per stock unit.",
        ],
        warnings=["Proposal only. This application never submits purchase orders."],
    )


def supplier_insight(ingredient_ids: list[int] | None = None) -> Insight:
    """Price comparison for a named ingredient, or portfolio supplier performance."""
    if ingredient_ids:
        prices = supplier_price_query(ingredient_ids[:3])
        rows = [{
            "ingredient_name": p["ingredient_name"],
            "supplier_name": p["supplier_name"],
            "pack_description": p["pack_description"],
            "price_per_purchase_uom": round(float(p["price_per_purchase_uom"]), 2),
            "price_per_stock_uom": round(float(p["price_per_stock_uom"]), 4),
            "stock_uom": p["stock_uom"],
            "lead_time_days": float(p["lead_time_days"]),
        } for p in prices.rows]
        if not rows:
            return Insight(headline="No supplier prices found for that ingredient.",
                           evidence=[evidence_from(prices)])
        cheapest = rows[0]
        others = [r for r in rows if r["supplier_name"] != cheapest["supplier_name"]]
        saving = ""
        if others:
            diff = (others[0]["price_per_stock_uom"] - cheapest["price_per_stock_uom"])
            pct = diff / others[0]["price_per_stock_uom"] * 100
            saving = (f" That is {pct:.1f}% below the next option "
                      f"({others[0]['supplier_name']}).")
        headline = (
            f"For {cheapest['ingredient_name']}, {cheapest['supplier_name']} has the "
            f"lowest comparable price at ${cheapest['price_per_stock_uom']:.2f} per "
            f"{cheapest['stock_uom']} ({cheapest['pack_description']})." + saving
        )
        return Insight(
            headline=headline,
            evidence=[evidence_from(prices)],
            tables=[Table(title="Supplier price comparison",
                          columns=list(rows[0].keys()), rows=rows)],
            scope=scope_dict([]), period={"label": "current supplier price list"},
            charts=[Chart(chart_type="bar", title="Price per stock unit",
                          x_key="supplier_name", y_keys=["price_per_stock_uom"],
                          unit="USD", series_labels={"price_per_stock_uom": "Price/unit"},
                          data=rows)],
            assumptions=["Prices are compared per stock unit so different pack "
                         "sizes are directly comparable."],
        )

    performance = supplier_performance_query()
    rows = [{
        "supplier_name": r["supplier_name"],
        "purchase_orders": int(r["purchase_orders"]),
        "on_time_pct": round(float(r["on_time_pct"]), 1),
        "on_time_target_pct": round(float(r["on_time_target_pct"]), 1),
        "avg_days_late": round(float(r["avg_days_late"]), 2),
        "lead_time_days": float(r["lead_time_days"]),
        "total_spend": round(float(r["total_spend"]), 2),
    } for r in performance.rows]
    worst = rows[0] if rows else {}
    headline = (
        f"{worst.get('supplier_name')} is the weakest on delivery at "
        f"{worst.get('on_time_pct')}% on time across "
        f"{worst.get('purchase_orders')} orders, against a "
        f"{worst.get('on_time_target_pct')}% target."
        if rows else "No purchase order history available."
    )
    return Insight(
        headline=headline,
        evidence=[evidence_from(performance)],
        tables=[Table(title="Supplier delivery performance",
                      columns=list(rows[0].keys()), rows=rows)] if rows else [],
        charts=[Chart(chart_type="bar", title="On-time delivery rate",
                      x_key="supplier_name", y_keys=["on_time_pct"], unit="%",
                      series_labels={"on_time_pct": "On time %"}, data=rows)] if rows else [],
        scope=scope_dict([]), period={"label": "full purchase order history"},
        assumptions=["On-time rate is measured from the purchase order ledger "
                     "(days_late = 0), not from a stored supplier rating."],
    )


def inventory_value_insight(restaurant_ids: list[int]) -> Insight:
    params: dict[str, Any] = {}
    where = _scope(restaurant_ids, params, "inv.restaurant_id")
    result = run_query(
        f"""
        SELECT r.restaurant_name                        AS restaurant_name,
               COUNT(*)                                 AS item_count,
               COALESCE(SUM(inv.stock_value), 0)        AS stock_value,
               COALESCE(SUM(inv.on_order_qty * inv.unit_cost), 0) AS on_order_value
        FROM inventory inv
        JOIN restaurants r ON r.restaurant_id = inv.restaurant_id
        WHERE 1 = 1{where}
        GROUP BY r.restaurant_id, r.restaurant_name
        ORDER BY stock_value DESC
        """,
        params,
    )
    rows = [{"restaurant_name": r["restaurant_name"],
             "item_count": int(r["item_count"]),
             "stock_value": round(float(r["stock_value"]), 2),
             "on_order_value": round(float(r["on_order_value"]), 2)}
            for r in result.rows]
    total = sum(r["stock_value"] for r in rows)
    scope = scope_dict(restaurant_ids)
    return Insight(
        headline=(f"{fmt_money(total)} of inventory value is on hand for "
                  f"{scope['label']} as of {latest_business_date().isoformat()}, "
                  f"across {sum(r['item_count'] for r in rows)} stocked items."),
        metrics=[_metric("inventory_value", total)],
        evidence=[evidence_from(result)],
        charts=[Chart(chart_type="bar", title="Inventory value by restaurant",
                      x_key="restaurant_name", y_keys=["stock_value"], unit="USD",
                      series_labels={"stock_value": "Stock value"}, data=rows)],
        tables=[Table(title="Inventory value", columns=list(rows[0].keys()), rows=rows)]
        if rows else [],
        period={"as_of": latest_business_date().isoformat(),
                "label": f"stock as of {latest_business_date().isoformat()}"},
        scope=scope,
        assumptions=["Valued at the unit cost stored on each inventory row."],
    )


def expiring_insight(restaurant_ids: list[int], within_days: int = 3) -> Insight:
    anchor = latest_business_date()
    cutoff = (anchor + timedelta(days=within_days)).isoformat()
    params: dict[str, Any] = {"cutoff": cutoff, "today": anchor.isoformat()}
    where = _scope(restaurant_ids, params, "inv.restaurant_id")
    result = run_query(
        f"""
        SELECT r.restaurant_name                        AS restaurant_name,
               ing.ingredient_name                      AS ingredient_name,
               inv.on_hand_qty                          AS on_hand_qty,
               inv.stock_uom                            AS stock_uom,
               inv.stock_value                          AS stock_value,
               inv.earliest_expiry_date                 AS earliest_expiry_date
        FROM inventory inv
        JOIN restaurants r ON r.restaurant_id = inv.restaurant_id
        JOIN ingredients ing ON ing.ingredient_id = inv.ingredient_id
        WHERE inv.earliest_expiry_date IS NOT NULL
          AND inv.earliest_expiry_date <= :cutoff
          AND inv.on_hand_qty > 0{where}
        ORDER BY inv.earliest_expiry_date, inv.stock_value DESC
        LIMIT 50
        """,
        params,
    )
    rows = [{"restaurant_name": r["restaurant_name"],
             "ingredient_name": r["ingredient_name"],
             "on_hand_qty": round(float(r["on_hand_qty"]), 2),
             "stock_uom": r["stock_uom"],
             "stock_value": round(float(r["stock_value"]), 2),
             "earliest_expiry_date": r["earliest_expiry_date"]} for r in result.rows]
    value = sum(r["stock_value"] for r in rows)
    return Insight(
        headline=(f"{len(rows)} item(s) expire on or before {cutoff}, "
                  f"{fmt_money(value)} of stock at risk."
                  if rows else f"No stock expires on or before {cutoff}."),
        metrics=[_metric("inventory_value", value)],
        evidence=[evidence_from(result)],
        tables=[Table(title=f"Expiring within {within_days} days",
                      columns=list(rows[0].keys()), rows=rows)] if rows else [],
        period={"as_of": anchor.isoformat(), "label": f"next {within_days} days"},
        scope=scope_dict(restaurant_ids),
        assumptions=["Expiry is the earliest expiry date recorded against the "
                     "current on-hand lot."],
    )


# ---------------------------------------------------------------------------
# Dashboard aggregate (used by GET /api/inventory)
# ---------------------------------------------------------------------------

def inventory_payload(low_stock_limit: int = 20, reorder_limit: int = 12) -> dict[str, Any]:
    anchor = latest_business_date()
    period = Period(anchor - timedelta(days=13), anchor, "last 14 days")

    value = inventory_value_insight([])
    low = low_stock_insight([], limit=low_stock_limit)
    reorder = reorder_insight([], limit=reorder_limit)
    waste = waste_insight([], period)
    consumption = consumption_insight([], period, top_n=10)
    suppliers = supplier_insight()

    usage_by_day = usage_query([], period, by_day=True)

    return {
        "as_of": anchor.isoformat(),
        "summary": {
            "inventory_value": value.metrics[0].value if value.metrics else 0,
            "items_below_reorder": len(low.tables[0].rows) if low.tables else 0,
            "reorder_proposals": len(reorder.tables[0].rows) if reorder.tables else 0,
            "proposed_spend": reorder.metrics[0].value if reorder.metrics else 0,
            "waste_value_14d": next(
                (m.value for m in waste.metrics if m.metric_id == "waste_value"), 0),
            "waste_pct_14d": next(
                (m.value for m in waste.metrics if m.metric_id == "waste_pct"), 0),
        },
        "value_by_restaurant": value.tables[0].rows if value.tables else [],
        "low_stock": low.tables[0].rows if low.tables else [],
        "reorder_proposals": reorder.tables[0].rows if reorder.tables else [],
        "top_consumption": consumption.tables[0].rows if consumption.tables else [],
        "waste_by_ingredient": waste.tables[0].rows if waste.tables else [],
        "usage_trend": [{"business_date": r["business_date"],
                         "value_usd": round(float(r["value_usd"]), 2)}
                        for r in usage_by_day.rows],
        "supplier_performance": suppliers.tables[0].rows if suppliers.tables else [],
        "metric_definitions": {
            k: {"name": v["name"], "unit": v["unit"], "definition": v["definition"]}
            for k, v in INVENTORY_METRICS.items()
        },
        "notice": "Reorder quantities are proposals requiring human approval. "
                  "This application never submits purchase orders.",
    }


__all__ = [
    "INVENTORY_METRICS", "consumption_insight", "expiring_insight",
    "forecast_insight", "inventory_payload", "inventory_value_insight",
    "low_stock_insight", "reorder_insight", "resolve_ingredients",
    "stock_insight", "supplier_insight", "waste_insight", "weekday_forecast",
]
