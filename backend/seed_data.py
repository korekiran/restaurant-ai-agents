"""Simulate the inventory domain on top of the loaded operational extracts.

    python backend/seed_data.py            # simulate inventory (after load_data.py)
    python backend/seed_data.py --force    # re-simulate, replacing what is there

The five provided extracts contain no inventory feed, so this domain is
generated. It is *not* generated independently: depletion is driven by the real
daily covers in `sales_daily`, and each restaurant's food cost is calibrated
against its real net sales. That keeps the simulated half consistent with the
real half - a busy Saturday at Ember Street Grill depletes more product than a
quiet Monday, because the covers driving it are the ones the POS extract
actually reported.

Everything here is seeded, so the same inputs always produce the same database.
What is real and what is simulated is stated in the UI, in `/api/health`, and in
every agent answer that touches inventory.
"""
from __future__ import annotations

import argparse
import math
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import logger, settings  # noqa: E402
from database import (  # noqa: E402
    bulk_insert,
    database_exists,
    run_query,
    table_counts,
    writable_connection,
)

INVENTORY_TABLES = (
    "inventory_movements", "inventory", "purchase_orders",
    "supplier_prices", "ingredients", "suppliers",
)

# category -> (uom, cost range per uom, shelf life days, storage, usage per cover)
INGREDIENT_CATEGORIES = [
    ("Protein", "kg", (7.5, 34.0), 5, "Cooler", (0.055, 0.135)),
    ("Seafood", "kg", (14.0, 46.0), 3, "Cooler", (0.030, 0.085)),
    ("Produce", "kg", (1.8, 9.5), 6, "Cooler", (0.045, 0.140)),
    ("Dairy", "kg", (4.2, 18.0), 12, "Cooler", (0.025, 0.080)),
    ("Dry Goods", "kg", (1.1, 8.0), 180, "Dry", (0.030, 0.110)),
    ("Bakery", "ea", (0.6, 3.4), 4, "Dry", (0.120, 0.450)),
    ("Beverage", "L", (1.4, 12.0), 120, "Dry", (0.060, 0.230)),
    ("Wine & Spirits", "L", (9.0, 58.0), 730, "Dry", (0.012, 0.055)),
    ("Frozen", "kg", (3.6, 16.0), 240, "Freezer", (0.020, 0.075)),
    ("Pantry", "kg", (2.2, 14.0), 365, "Dry", (0.010, 0.050)),
]

NAME_POOL = {
    "Protein": ["Chicken Breast", "Chicken Thigh", "Beef Striploin", "Beef Short Rib",
                "Pork Belly", "Lamb Rack", "Duck Breast", "Ground Beef", "Turkey Breast",
                "Bacon", "Prosciutto", "Chorizo"],
    "Seafood": ["Salmon Fillet", "Tuna Loin", "Sea Bass", "Shrimp 16/20", "Bay Scallops",
                "Blue Crab Meat", "Littleneck Clams", "Oysters", "Calamari", "Branzino"],
    "Produce": ["Tomatoes", "Baby Spinach", "Romaine Hearts", "Yellow Onions", "Shallots",
                "Cremini Mushrooms", "Asparagus", "Brussels Sprouts", "Carrots", "Lemons",
                "Limes", "Avocado", "Fingerling Potatoes", "Garlic", "Basil", "Arugula"],
    "Dairy": ["Mozzarella", "Parmesan", "Butter", "Heavy Cream", "Whole Milk",
              "Creme Fraiche", "Goat Cheese", "Gruyere", "Ricotta", "Buttermilk"],
    "Dry Goods": ["All-Purpose Flour", "Semolina", "Arborio Rice", "Jasmine Rice",
                  "Chickpeas", "Lentils", "Polenta", "Sugar", "Kosher Salt",
                  "Black Peppercorn", "Olive Oil", "Canola Oil"],
    "Bakery": ["Sourdough Loaf", "Brioche Bun", "Baguette", "Focaccia", "Croissant",
               "Dinner Roll", "Pita"],
    "Beverage": ["Cold Brew Concentrate", "Espresso Beans", "Orange Juice",
                 "Sparkling Water", "Cola Syrup", "Iced Tea Concentrate", "Lemonade Base"],
    "Wine & Spirits": ["House Red", "House White", "Prosecco", "Bourbon", "Gin", "Vodka",
                       "Tequila", "Aperitif", "Dry Vermouth", "Rum"],
    "Frozen": ["Frozen Peas", "Frozen Corn", "Puff Pastry", "Vanilla Ice Cream",
               "Frozen Berries", "Fries"],
    "Pantry": ["Tomato Passata", "Chicken Stock", "Veal Demi-Glace", "Dijon Mustard",
               "Red Wine Vinegar", "Soy Sauce", "Honey", "Capers", "Anchovy Fillets"],
}

SUPPLIER_SEEDS = [
    ("Hudson Valley Provisions", "HVP", "Protein", 2.0),
    ("Fulton Street Seafood", "FSS", "Seafood", 1.0),
    ("Greenmarket Produce Co", "GMP", "Produce", 1.0),
    ("Catskill Creamery", "CCR", "Dairy", 2.0),
    ("Empire Dry Goods", "EDG", "Dry Goods", 3.0),
    ("Borough Bakehouse", "BBH", "Bakery", 1.0),
    ("Riverside Beverage", "RBV", "Beverage", 3.0),
    ("Vineyard & Vault", "VNV", "Wine & Spirits", 4.0),
    ("Northline Frozen", "NLF", "Frozen", 3.0),
    ("Pantry Partners", "PPT", "Pantry", 4.0),
    ("Metro Restaurant Supply", "MRS", "Multi", 2.0),
    ("Five Boroughs Wholesale", "FBW", "Multi", 3.0),
]

# Food cost as a share of the real net sales each restaurant reported.
TARGET_FOOD_COST_PCT = 0.30

# Planted in the simulated inventory so the agents have genuine findings. The
# restaurants are whichever ones the extracts provided, resolved at run time.
ANOMALIES = {
    "stockout": {
        "restaurant_index": 0, "ingredient": "Mozzarella",
        "effect": "replenishment suppressed over the final two weeks",
    },
    "waste_spike": {
        "restaurant_index": 2, "ingredient": "Baby Spinach",
        "effect": "waste multiplied ~4.5x over the final three weeks",
    },
    "late_delivery": {
        "supplier": "Fulton Street Seafood",
        "effect": "roughly a quarter of its purchase orders arrive 1-3 days late",
    },
}


def _round2(x: float) -> float:
    return float(f"{x:.2f}")


class InventorySimulator:
    """Generates the inventory domain from the loaded operational data."""

    def __init__(self) -> None:
        self.rng = random.Random(settings.seed)
        self.restaurants: list[dict] = []
        self.ingredients: list[dict] = []
        self.suppliers: list[dict] = []
        self.supplier_prices: list[dict] = []
        self.daily_covers: dict[tuple[int, str], int] = {}
        self.dates: list[date] = []
        self.usage_scale: dict[int, float] = {}
        self.net_sales: dict[int, float] = {}
        self.covers_total: dict[int, int] = {}

    # -- inputs from the real feeds ---------------------------------------
    def load_real_demand(self) -> None:
        """Read restaurants, daily covers and net sales from the loaded extracts."""
        self.restaurants = run_query(
            "SELECT restaurant_id, location_id, restaurant_name, seat_count, open_hours "
            "FROM restaurants ORDER BY restaurant_id"
        ).rows
        if not self.restaurants:
            raise SystemExit(
                "No restaurants in the warehouse. Run: python backend/load_data.py"
            )

        rows = run_query(
            """
            SELECT business_date, restaurant_id,
                   SUM(covers)    AS covers,
                   SUM(net_sales) AS net_sales
            FROM sales_daily
            GROUP BY business_date, restaurant_id
            ORDER BY business_date
            """
        ).rows
        if not rows:
            raise SystemExit("sales_daily is empty. Run: python backend/load_data.py")

        seen: list[str] = []
        for row in rows:
            rid = row["restaurant_id"]
            self.daily_covers[(rid, row["business_date"])] = int(row["covers"])
            self.net_sales[rid] = self.net_sales.get(rid, 0.0) + float(row["net_sales"])
            self.covers_total[rid] = self.covers_total.get(rid, 0) + int(row["covers"])
            if row["business_date"] not in seen:
                seen.append(row["business_date"])

        self.dates = [date.fromisoformat(d) for d in sorted(seen)]
        logger.info("Driving the inventory simulation from %s days of real covers "
                    "across %s restaurants (%s covers in total)",
                    len(self.dates), len(self.restaurants), sum(self.covers_total.values()))

    @property
    def start_date(self) -> date:
        return self.dates[0]

    @property
    def end_date(self) -> date:
        return self.dates[-1]

    # -- reference data ----------------------------------------------------
    def build_ingredients(self) -> list[tuple]:
        rng = self.rng
        rows: list[tuple] = []
        target = settings.ingredients
        pool = [(category, name)
                for category, *_rest in INGREDIENT_CATEGORIES
                for name in NAME_POOL[category]]
        suffixes = ["", " - Prime", " - Organic", " - Local", " - Reserve", " - Classic",
                    " - Imported", " - House"]
        used: set[str] = set()
        suffix_index = 0
        ingredient_id = 0

        while len(rows) < target:
            for category, base_name in pool:
                if len(rows) >= target:
                    break
                name = f"{base_name}{suffixes[suffix_index % len(suffixes)]}"
                if name in used:
                    continue
                used.add(name)
                spec = next(c for c in INGREDIENT_CATEGORIES if c[0] == category)
                _, uom, cost_range, shelf, storage, usage_range = spec
                ingredient_id += 1
                cost = _round2(rng.uniform(*cost_range))
                usage_per_cover = rng.uniform(*usage_range) / 6.0
                safety_days = 1.5 if shelf <= 6 else (2.5 if shelf <= 30 else 4.0)
                self.ingredients.append({
                    "ingredient_id": ingredient_id, "ingredient_name": name,
                    "category": category, "stock_uom": uom, "unit_cost": cost,
                    "shelf_life_days": shelf, "usage_per_cover": usage_per_cover,
                    "safety_stock_days": safety_days,
                })
                rows.append((ingredient_id, name, category, uom, cost, shelf, storage,
                             safety_days, 1))
            suffix_index += 1
        return rows

    def build_suppliers(self) -> list[tuple]:
        rng = self.rng
        rows = []
        limit = max(4, min(settings.suppliers, len(SUPPLIER_SEEDS)))
        for index, (name, code, category, lead) in enumerate(SUPPLIER_SEEDS[:limit], 1):
            target = (92.0 if name == ANOMALIES["late_delivery"]["supplier"]
                      else rng.uniform(94.0, 98.5))
            self.suppliers.append({"supplier_id": index, "supplier_name": name,
                                   "category": category, "lead_time_days": lead})
            rows.append((index, name, code, category,
                         f"orders@{code.lower()}.example.com", lead,
                         _round2(rng.uniform(150, 600)), _round2(target), 1))
        return rows

    def build_supplier_prices(self) -> list[tuple]:
        rng = self.rng
        rows = []
        price_id = 0
        by_category: dict[str, list[dict]] = {}
        for supplier in self.suppliers:
            by_category.setdefault(supplier["category"], []).append(supplier)
        multi = by_category.get("Multi", [])

        for ingredient in self.ingredients:
            candidates = list(by_category.get(ingredient["category"], []))
            if multi:
                candidates += rng.sample(multi, k=min(len(multi), 2))
            if not candidates:
                candidates = rng.sample(self.suppliers, k=min(2, len(self.suppliers)))
            for position, supplier in enumerate(candidates[:3]):
                price_id += 1
                pack_size = rng.choice([4.0, 5.0, 6.0, 10.0, 12.0, 20.0])
                if ingredient["stock_uom"] == "ea":
                    pack_size = rng.choice([12.0, 24.0, 36.0, 48.0])
                spread = 1.0 + position * rng.uniform(0.04, 0.13)
                per_stock = _round2(ingredient["unit_cost"] * spread)
                per_pack = _round2(per_stock * pack_size)
                rows.append((price_id, supplier["supplier_id"],
                             ingredient["ingredient_id"], "case", pack_size,
                             f"{pack_size:g} {ingredient['stock_uom']} case", per_pack,
                             per_stock, 1.0, 1 if position == 0 else 0))
                self.supplier_prices.append({
                    "ingredient_id": ingredient["ingredient_id"],
                    "supplier_id": supplier["supplier_id"], "pack_size": pack_size,
                    "price_per_stock_uom": per_stock, "price_per_purchase_uom": per_pack,
                    "is_preferred": position == 0,
                    "lead_time_days": supplier["lead_time_days"],
                })
        return rows

    # -- the simulation ----------------------------------------------------
    def calibrate(self) -> None:
        """Scale depletion so food cost lands near target against real sales."""
        raw_cost_per_cover = sum(i["usage_per_cover"] * i["unit_cost"]
                                 for i in self.ingredients)
        for restaurant in self.restaurants:
            rid = restaurant["restaurant_id"]
            covers = self.covers_total.get(rid, 0) or 1
            achieved_check = self.net_sales.get(rid, 0.0) / covers
            target_cost_per_cover = TARGET_FOOD_COST_PCT * achieved_check
            self.usage_scale[rid] = (target_cost_per_cover / raw_cost_per_cover
                                     if raw_cost_per_cover else 1.0)

    def simulate(self) -> tuple[list[tuple], list[tuple], list[tuple]]:
        rng = self.rng
        movements: list[tuple] = []
        balances: list[tuple] = []
        po_rows: list[tuple] = []
        movement_id = 0
        po_id = 0
        po_bucket: dict[tuple[int, int, str], dict] = {}

        price_lookup: dict[int, list[dict]] = {}
        for price in self.supplier_prices:
            price_lookup.setdefault(price["ingredient_id"], []).append(price)

        late_supplier = next(
            s["supplier_id"] for s in self.suppliers
            if s["supplier_name"] == ANOMALIES["late_delivery"]["supplier"]
        )
        stockout_rid = self._anomaly_restaurant("stockout")
        waste_rid = self._anomaly_restaurant("waste_spike")

        avg_covers = {}
        for restaurant in self.restaurants:
            rid = restaurant["restaurant_id"]
            values = [self.daily_covers.get((rid, d.isoformat()), 0) for d in self.dates]
            avg_covers[rid] = sum(values) / len(values) if values else 0.0

        for restaurant in self.restaurants:
            rid = restaurant["restaurant_id"]
            for ingredient in self.ingredients:
                iid = ingredient["ingredient_id"]
                prices = price_lookup.get(iid, [])
                preferred = next((p for p in prices if p["is_preferred"]),
                                 prices[0] if prices else None)
                lead_time = preferred["lead_time_days"] if preferred else 2.0
                pack_size = preferred["pack_size"] if preferred else 5.0
                supplier_id = (preferred["supplier_id"] if preferred
                               else self.suppliers[0]["supplier_id"])
                unit_cost = (preferred["price_per_stock_uom"] if preferred
                             else ingredient["unit_cost"])

                usage_per_cover = ingredient["usage_per_cover"] * self.usage_scale[rid]
                expected_daily = usage_per_cover * avg_covers[rid]
                safety_stock = expected_daily * ingredient["safety_stock_days"]
                reorder_point = expected_daily * lead_time + safety_stock
                par_level = expected_daily * (
                    lead_time + ingredient["safety_stock_days"] + 5.0
                )

                on_hand = par_level * rng.uniform(0.75, 1.05)
                arrivals: dict[str, float] = {}
                in_transit = 0.0
                last_receipt: date | None = None
                is_stockout_target = (
                    rid == stockout_rid
                    and ingredient["ingredient_name"] == ANOMALIES["stockout"]["ingredient"]
                )
                is_waste_target = (
                    rid == waste_rid
                    and ingredient["ingredient_name"] == ANOMALIES["waste_spike"]["ingredient"]
                )

                for day in self.dates:
                    iso = day.isoformat()

                    arrived = arrivals.pop(iso, 0.0)
                    if arrived:
                        on_hand += arrived
                        in_transit -= arrived
                        last_receipt = day
                        movement_id += 1
                        movements.append((
                            movement_id, rid, iid, iso, "RECEIPT",
                            _round2(arrived), ingredient["stock_uom"], unit_cost,
                            _round2(arrived * unit_cost), None,
                            f"PO receipt from supplier {supplier_id}",
                        ))

                    covers = self.daily_covers.get((rid, iso), 0)
                    usage = usage_per_cover * covers * rng.gauss(1.0, 0.12)
                    usage = max(0.0, min(usage, on_hand))
                    if usage > 0:
                        on_hand -= usage
                        movement_id += 1
                        movements.append((
                            movement_id, rid, iid, iso, "USAGE", _round2(-usage),
                            ingredient["stock_uom"], unit_cost,
                            _round2(-usage * unit_cost), "Recipe depletion", None,
                        ))

                    waste_chance = 0.42 if ingredient["shelf_life_days"] <= 7 else 0.28
                    waste_factor = 1.0
                    if is_waste_target and day >= self.end_date - timedelta(days=20):
                        waste_chance, waste_factor = 0.85, 4.5
                    if rng.random() < waste_chance and on_hand > 0:
                        waste = min(on_hand,
                                    usage * rng.uniform(0.02, 0.085) * waste_factor)
                        if waste > 0:
                            on_hand -= waste
                            movement_id += 1
                            movements.append((
                                movement_id, rid, iid, iso, "WASTE", _round2(-waste),
                                ingredient["stock_uom"], unit_cost,
                                _round2(-waste * unit_cost),
                                rng.choice(["Spoilage", "Prep Loss", "Overproduction"]),
                                None,
                            ))

                    if day.day == 28 and rng.random() < 0.25 and on_hand > 1:
                        variance = on_hand * rng.uniform(-0.03, 0.02)
                        on_hand = max(0.0, on_hand + variance)
                        movement_id += 1
                        movements.append((
                            movement_id, rid, iid, iso, "ADJUSTMENT", _round2(variance),
                            ingredient["stock_uom"], unit_cost,
                            _round2(variance * unit_cost), "Cycle count", None,
                        ))

                    position = on_hand + in_transit
                    suppress = (is_stockout_target
                                and day >= self.end_date - timedelta(days=14))
                    if position < reorder_point and not suppress:
                        needed = max(0.0, par_level - position)
                        packs = max(1, math.ceil(needed / pack_size))
                        order_qty = packs * pack_size
                        promised = day + timedelta(days=int(round(lead_time)))
                        late_chance = 0.12 if supplier_id == late_supplier else 0.015
                        late_days = rng.randint(1, 3) if rng.random() < late_chance else 0
                        arrival = promised + timedelta(days=late_days)
                        if arrival <= self.end_date:
                            arrivals[arrival.isoformat()] = (
                                arrivals.get(arrival.isoformat(), 0.0) + order_qty
                            )
                        in_transit += order_qty
                        bucket = po_bucket.setdefault((rid, supplier_id, iso), {
                            "promised": promised, "arrival": arrival,
                            "cost": 0.0, "late_days": 0,
                        })
                        bucket["cost"] += order_qty * unit_cost
                        if late_days > bucket["late_days"]:
                            bucket["late_days"] = late_days
                            bucket["arrival"] = arrival
                        bucket["promised"] = min(bucket["promised"], promised)

                reserved = max(0.0, on_hand * rng.uniform(0.0, 0.06))
                expiry = None
                if last_receipt is not None and ingredient["shelf_life_days"] <= 30:
                    expiry = (last_receipt
                              + timedelta(days=ingredient["shelf_life_days"])).isoformat()
                balances.append((
                    len(balances) + 1, rid, iid, self.end_date.isoformat(),
                    _round2(on_hand), _round2(reserved), _round2(max(0.0, in_transit)),
                    _round2(max(0.0, on_hand - reserved)), ingredient["stock_uom"],
                    unit_cost, _round2(on_hand * unit_cost), _round2(par_level),
                    _round2(reorder_point), expiry, self.end_date.isoformat(),
                    supplier_id,
                ))

        for (rid, supplier_id, iso), bucket in sorted(po_bucket.items()):
            po_id += 1
            received = bucket["arrival"] <= self.end_date
            po_rows.append((
                po_id, f"PO-{rid}-{po_id:06d}", rid, supplier_id, iso,
                bucket["promised"].isoformat(),
                bucket["arrival"].isoformat() if received else None,
                "RECEIVED" if received else "IN_TRANSIT",
                _round2(bucket["cost"]), bucket["late_days"], "simulation",
            ))
        return movements, balances, po_rows

    def _anomaly_restaurant(self, key: str) -> int:
        index = ANOMALIES[key]["restaurant_index"] % len(self.restaurants)
        return self.restaurants[index]["restaurant_id"]

    def anomaly_report(self) -> list[str]:
        lines = []
        for key, meta in ANOMALIES.items():
            if "restaurant_index" in meta:
                rid = self._anomaly_restaurant(key)
                name = next(r["restaurant_name"] for r in self.restaurants
                            if r["restaurant_id"] == rid)
                lines.append(f"{key}: {name} / {meta['ingredient']} - {meta['effect']}")
            else:
                lines.append(f"{key}: {meta['supplier']} - {meta['effect']}")
        return lines


def generate(force: bool = False) -> dict[str, int]:
    """Simulate the inventory domain. Existing inventory is kept unless forced."""
    if not database_exists():
        raise SystemExit("Warehouse not found. Run: python backend/load_data.py")

    if table_counts().get("inventory_movements", 0) > 0 and not force:
        logger.info("Inventory already simulated - keeping it (use --force to redo)")
        return table_counts()

    simulator = InventorySimulator()
    simulator.load_real_demand()

    conn = writable_connection()
    try:
        for table in INVENTORY_TABLES:
            conn.execute(f"DELETE FROM {table}")

        bulk_insert(conn, "ingredients",
                    ["ingredient_id", "ingredient_name", "category", "stock_uom",
                     "unit_cost", "shelf_life_days", "storage_type",
                     "safety_stock_days", "is_active"], simulator.build_ingredients())
        bulk_insert(conn, "suppliers",
                    ["supplier_id", "supplier_name", "supplier_code", "category",
                     "contact_email", "lead_time_days", "min_order_value",
                     "on_time_target_pct", "is_active"], simulator.build_suppliers())
        bulk_insert(conn, "supplier_prices",
                    ["price_id", "supplier_id", "ingredient_id", "purchase_uom",
                     "pack_size", "pack_description", "price_per_purchase_uom",
                     "price_per_stock_uom", "min_order_qty", "is_preferred"],
                    simulator.build_supplier_prices())

        simulator.calibrate()
        movements, balances, purchase_orders = simulator.simulate()

        bulk_insert(conn, "inventory_movements",
                    ["movement_id", "restaurant_id", "ingredient_id", "business_date",
                     "movement_type", "quantity", "stock_uom", "unit_cost", "value_usd",
                     "reason_code", "reference"], movements)
        bulk_insert(conn, "inventory",
                    ["inventory_id", "restaurant_id", "ingredient_id", "as_of_date",
                     "on_hand_qty", "reserved_qty", "on_order_qty", "available_qty",
                     "stock_uom", "unit_cost", "stock_value", "par_level",
                     "reorder_point", "earliest_expiry_date", "last_counted_date",
                     "primary_supplier_id"], balances)
        bulk_insert(conn, "purchase_orders",
                    ["purchase_order_id", "po_number", "restaurant_id", "supplier_id",
                     "ordered_date", "promised_date", "received_date", "status",
                     "total_cost", "days_late", "created_by"], purchase_orders)

        now = datetime.now().isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO ingestion_runs (source_system, target_table, started_at, "
            "finished_at, status, rows_read, rows_loaded, rows_rejected, "
            "watermark_start, watermark_end, message) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("simulation (no inventory feed provided)", "inventory_movements", now, now,
             "SUCCESS", 0, len(movements), 0, simulator.start_date.isoformat(),
             simulator.end_date.isoformat(),
             "Simulated from the real daily covers in sales_daily; seeded for "
             "reproducibility. Not a source-system extract."),
        )
        conn.commit()
        conn.execute("ANALYZE")
        conn.commit()
    finally:
        conn.close()

    counts = table_counts()
    logger.info("Inventory simulation complete: %s movements across %s stock rows",
                counts.get("inventory_movements"), counts.get("inventory"))
    generate.last_report = simulator.anomaly_report()  # type: ignore[attr-defined]
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Simulate the inventory domain from the loaded operational data."
    )
    parser.add_argument("--force", action="store_true",
                        help="regenerate even if inventory already exists")
    args = parser.parse_args()
    counts = generate(force=args.force)

    print("\nInventory domain: SIMULATED - the provided extracts contain no "
          "inventory feed.")
    print("Depletion is driven by the real daily covers in sales_daily.\n")
    width = max(len(t) for t in counts)
    for table, count in counts.items():
        print(f"  {table.ljust(width)}  {count:>8,}")
    for line in getattr(generate, "last_report", []):
        print(f"  - {line}" if line else "")


if __name__ == "__main__":
    main()
