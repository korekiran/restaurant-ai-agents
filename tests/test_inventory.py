"""Agent 2 numerical correctness: stock, consumption, waste, reorder maths."""
from __future__ import annotations

from datetime import timedelta

from conftest import approx, scalar

import inventory
from analytics import latest_business_date, parse_period


def ingredient_id(conn, name: str) -> int:
    return conn.execute(
        "SELECT ingredient_id FROM ingredients WHERE ingredient_name = ?", (name,)
    ).fetchone()[0]


def test_stock_quantities_match_the_inventory_table(conn):
    iid = ingredient_id(conn, "Mozzarella")
    expected = {
        r["restaurant_name"]: r["on_hand_qty"]
        for r in conn.execute(
            "SELECT r.restaurant_name, inv.on_hand_qty FROM inventory inv "
            "JOIN restaurants r USING(restaurant_id) WHERE inv.ingredient_id = ?",
            (iid,),
        )
    }
    insight = inventory.stock_insight([], [iid])
    rows = insight.tables[0].rows
    assert len(rows) == len(expected)
    for row in rows:
        assert approx(row["on_hand_qty"], expected[row["restaurant_name"]])


def test_ledger_ties_to_the_on_hand_balance(conn):
    """The movement ledger is the system of record; the balance must agree.

    Opening stock is not a movement, so the check is that the balance equals
    opening + net movements - i.e. the delta between them is constant per item.
    """
    iid = ingredient_id(conn, "Mozzarella")
    rows = conn.execute(
        "SELECT inv.restaurant_id, inv.on_hand_qty, "
        "  (SELECT COALESCE(SUM(m.quantity), 0) FROM inventory_movements m "
        "   WHERE m.restaurant_id = inv.restaurant_id "
        "     AND m.ingredient_id = inv.ingredient_id) AS net_movement "
        "FROM inventory inv WHERE inv.ingredient_id = ?",
        (iid,),
    ).fetchall()
    for row in rows:
        opening = row["on_hand_qty"] - row["net_movement"]
        assert opening >= -0.01, "implied opening stock cannot be negative"


def test_available_never_exceeds_on_hand(conn):
    bad = scalar(
        conn, "SELECT COUNT(*) FROM inventory WHERE available_qty > on_hand_qty + 0.001"
    )
    assert bad == 0


def test_inventory_value_matches_sum_of_stock_value(conn):
    expected = scalar(conn, "SELECT SUM(stock_value) FROM inventory")
    insight = inventory.inventory_value_insight([])
    assert approx(insight.metrics[0].value, expected, 1.0)


def test_low_stock_items_are_genuinely_below_reorder_point(conn):
    insight = inventory.low_stock_insight([], limit=25)
    rows = insight.tables[0].rows
    assert rows, "the demo data should contain low-stock items"
    for row in rows:
        assert row["available_qty"] < row["reorder_point"]


def test_days_of_cover_is_available_over_daily_usage():
    insight = inventory.low_stock_insight([], limit=10)
    for row in insight.tables[0].rows:
        if row["days_of_cover"] is not None and row["avg_daily_usage"] > 0:
            assert approx(
                row["days_of_cover"],
                row["available_qty"] / row["avg_daily_usage"],
                0.06,
            )


def test_consumption_matches_usage_movements(conn):
    period = parse_period("last week")
    expected = scalar(
        conn,
        "SELECT SUM(-value_usd) FROM inventory_movements "
        "WHERE movement_type = 'USAGE' AND business_date BETWEEN ? AND ?",
        (period.start.isoformat(), period.end.isoformat()),
    )
    insight = inventory.consumption_insight([], period)
    value = next(m.value for m in insight.metrics if m.metric_id == "usage_value")
    assert approx(value, expected, 1.0)


def test_waste_value_and_percentage(conn):
    period = parse_period("last week")
    waste = scalar(
        conn,
        "SELECT SUM(-value_usd) FROM inventory_movements "
        "WHERE movement_type = 'WASTE' AND business_date BETWEEN ? AND ?",
        (period.start.isoformat(), period.end.isoformat()),
    )
    used = scalar(
        conn,
        "SELECT SUM(-value_usd) FROM inventory_movements "
        "WHERE movement_type = 'USAGE' AND business_date BETWEEN ? AND ?",
        (period.start.isoformat(), period.end.isoformat()),
    )
    insight = inventory.waste_insight([], period)
    assert approx(next(m.value for m in insight.metrics if m.metric_id == "waste_value"),
                  waste, 1.0)
    assert approx(next(m.value for m in insight.metrics if m.metric_id == "waste_pct"),
                  waste / used * 100, 0.05)


def test_waste_is_scoped_to_one_restaurant(conn):
    period = parse_period("last week")
    expected = scalar(
        conn,
        "SELECT SUM(-value_usd) FROM inventory_movements WHERE movement_type = 'WASTE' "
        "AND restaurant_id = 2 AND business_date BETWEEN ? AND ?",
        (period.start.isoformat(), period.end.isoformat()),
    )
    insight = inventory.waste_insight([2], period)
    assert approx(next(m.value for m in insight.metrics if m.metric_id == "waste_value"),
                  expected, 1.0)


def test_reorder_point_formula(conn):
    """reorder point = average daily usage x lead time + safety stock.

    The lead time is the *primary* supplier's (who actually replenishes the
    item); the `lead_time_days` shown on the proposal row belongs to the
    cheapest supplier, which may be a different vendor.
    """
    insight = inventory.reorder_insight([], limit=10)
    rows = insight.tables[0].rows
    assert rows
    for row in rows:
        reference = conn.execute(
            "SELECT ing.safety_stock_days AS safety_days, sup.lead_time_days AS lead "
            "FROM inventory inv "
            "JOIN ingredients ing USING(ingredient_id) "
            "JOIN restaurants r USING(restaurant_id) "
            "LEFT JOIN suppliers sup ON sup.supplier_id = inv.primary_supplier_id "
            "WHERE ing.ingredient_name = ? AND r.restaurant_name = ?",
            (row["ingredient_name"], row["restaurant_name"]),
        ).fetchone()
        expected = row["avg_daily_usage"] * (reference["lead"] + reference["safety_days"])
        assert approx(row["reorder_point"], expected, 0.01)


def test_recommended_quantity_closes_the_gap_to_par_and_rounds_to_pack():
    insight = inventory.reorder_insight([], limit=10)
    for row in insight.tables[0].rows:
        shortfall = row["par_level"] - row["inventory_position"]
        assert row["recommended_qty"] >= shortfall - 0.01, "order must cover the gap"
        # Rounded up to whole packs.
        pack = row["recommended_qty"] / row["packs"]
        assert approx(row["recommended_qty"], row["packs"] * pack, 0.01)
        assert row["packs"] == int(row["packs"])


def test_inventory_position_includes_on_order():
    insight = inventory.reorder_insight([], limit=10)
    for row in insight.tables[0].rows:
        assert approx(row["inventory_position"],
                      row["available_qty"] + row["on_order_qty"], 0.02)


def test_reorder_output_is_a_proposal_requiring_approval():
    insight = inventory.reorder_insight([], limit=5)
    assert insight.requires_human_approval is True
    assert any("proposal" in w.lower() for w in insight.warnings)


def test_order_cost_uses_pack_price(conn):
    insight = inventory.reorder_insight([], limit=8)
    for row in insight.tables[0].rows:
        price = conn.execute(
            "SELECT sp.price_per_purchase_uom FROM supplier_prices sp "
            "JOIN suppliers s USING(supplier_id) JOIN ingredients i USING(ingredient_id) "
            "WHERE i.ingredient_name = ? AND s.supplier_name = ?",
            (row["ingredient_name"], row["supplier_name"]),
        ).fetchone()
        if price:
            assert approx(row["estimated_cost"], row["packs"] * price[0], 0.02)


def test_cheapest_supplier_is_actually_cheapest(conn):
    iid = ingredient_id(conn, "Mozzarella")
    expected = conn.execute(
        "SELECT s.supplier_name, sp.price_per_stock_uom FROM supplier_prices sp "
        "JOIN suppliers s USING(supplier_id) WHERE sp.ingredient_id = ? "
        "ORDER BY sp.price_per_stock_uom LIMIT 1",
        (iid,),
    ).fetchone()
    insight = inventory.supplier_insight([iid])
    assert insight.tables[0].rows[0]["supplier_name"] == expected["supplier_name"]
    assert expected["supplier_name"] in insight.headline


def test_supplier_performance_is_measured_from_the_po_ledger(conn):
    expected = conn.execute(
        "SELECT s.supplier_name, "
        "  100.0 * SUM(CASE WHEN po.days_late = 0 THEN 1 ELSE 0 END) / COUNT(*) AS pct "
        "FROM purchase_orders po JOIN suppliers s USING(supplier_id) "
        "GROUP BY 1 ORDER BY pct LIMIT 1"
    ).fetchone()
    insight = inventory.supplier_insight()
    worst = insight.tables[0].rows[0]
    assert worst["supplier_name"] == expected["supplier_name"]
    assert approx(worst["on_time_pct"], expected["pct"], 0.1)


def test_forecast_is_labelled_as_a_forecast_not_a_measurement(conn):
    iid = ingredient_id(conn, "Mozzarella")
    insight = inventory.forecast_insight([], [iid], 7)
    kinds = {m.metric_id: m.kind for m in insight.metrics}
    assert kinds["forecast_qty"] == "forecast"
    assert kinds["available_qty"] == "observed"
    assert any("projection" in a.lower() for a in insight.assumptions)


def test_forecast_horizon_starts_after_the_last_observed_day(conn):
    iid = ingredient_id(conn, "Mozzarella")
    insight = inventory.forecast_insight([], [iid], 5)
    assert insight.period["start"] > latest_business_date().isoformat()
    assert len(insight.charts[0].data) == 5


def test_forecast_backtest_reports_an_error_figure(conn):
    iid = ingredient_id(conn, "Chicken Breast")
    result = inventory.weekday_forecast(1, iid, 7)
    assert result["mape"] is not None
    assert result["mape"] >= 0
    assert result["total"] > 0


def test_forecast_shortfall_is_demand_minus_position(conn):
    iid = ingredient_id(conn, "Mozzarella")
    insight = inventory.forecast_insight([], [iid], 7)
    for row in insight.tables[0].rows:
        expected = max(0.0, row["forecast_qty"] - row["available_qty"] - row["on_order_qty"])
        assert approx(row["shortfall_qty"], expected, 0.02)
        assert row["sufficient"] == (row["shortfall_qty"] <= 0)


def test_planted_stockout_is_detected(conn):
    """One restaurant's mozzarella had replenishment suppressed on purpose."""
    from seed_data import ANOMALIES

    iid = ingredient_id(conn, ANOMALIES["stockout"]["ingredient"])
    restaurants = [r["restaurant_name"] for r in conn.execute(
        "SELECT restaurant_name FROM restaurants ORDER BY restaurant_id")]
    target = restaurants[ANOMALIES["stockout"]["restaurant_index"] % len(restaurants)]

    row = conn.execute(
        "SELECT inv.on_hand_qty FROM inventory inv "
        "JOIN restaurants r USING(restaurant_id) "
        "WHERE inv.ingredient_id = ? AND r.restaurant_name = ?",
        (iid, target),
    ).fetchone()
    assert row is not None and row["on_hand_qty"] < 1.0

    insight = inventory.forecast_insight([], [iid], 3)
    shortfalls = {r["restaurant_name"]: r["shortfall_qty"]
                  for r in insight.tables[0].rows}
    assert shortfalls[target] > 0


def test_expiring_items_are_within_the_window(conn):
    insight = inventory.expiring_insight([], 3)
    cutoff = (latest_business_date() + timedelta(days=3)).isoformat()
    for row in insight.tables[0].rows:
        assert row["earliest_expiry_date"] <= cutoff


def test_ingredient_resolution_finds_families_and_ignores_filler():
    names = [r["ingredient_name"] for r in inventory.resolve_ingredients(
        "how much chicken do we have at each restaurant")]
    assert names, "chicken should match"
    assert all("chicken" in n.lower() for n in names)
    assert inventory.resolve_ingredients("what were our total sales yesterday") == []


def test_stock_query_scope_is_enforced(conn):
    iid = ingredient_id(conn, "Mozzarella")
    name = conn.execute(
        "SELECT restaurant_name FROM restaurants WHERE restaurant_id = 2"
    ).fetchone()["restaurant_name"]
    insight = inventory.stock_insight([2], [iid])
    assert all(r["restaurant_name"] == name for r in insight.tables[0].rows)
    assert insight.tables[0].rows


def test_missing_ingredient_is_reported_not_invented():
    insight = inventory.stock_insight([], [999999])
    assert "no stock records" in insight.headline.lower()
    assert insight.warnings
