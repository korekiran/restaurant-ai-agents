"""ETL: load the operational CSV extracts into the demo warehouse.

    python backend/load_data.py              # load (and rebuild) the warehouse
    python backend/load_data.py --report     # show what is loaded, then exit

Five extracts are the source of truth for everything the Business Analytics
agent reports:

    data/locations.csv       restaurant master  (3 locations)
    data/pos_daily.csv       POS            - covers, checks, net sales by daypart
    data/labor_daily.csv     labour/HR      - labour cost and hours per day
    data/reservations.csv    reservations   - booked covers and no-shows
    data/guest_survey.csv    guest survey   - responses and average score

Each feed goes through the same path a real pipeline would: read, validate the
header against an expected schema, coerce and range-check every row, reject what
fails, load what passes, then run completeness and reconciliation checks and
record the outcome in `ingestion_runs` and `data_quality_results`.

Nothing is silently repaired. A row that fails validation is rejected and
counted; a gap in a feed is recorded as a failed completeness check so the
agents can warn about it before anyone reads a number that it distorts.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import REPO_ROOT, logger, settings  # noqa: E402
from database import (  # noqa: E402
    bulk_insert,
    create_schema,
    ingestion_summary,
    open_data_quality_issues,
    table_counts,
    writable_connection,
)

DATA_DIR = REPO_ROOT / "data"

# Expected header per feed. A mismatch stops the load rather than guessing -
# this is where schema drift in a source system would surface.
EXPECTED_SCHEMA: dict[str, list[str]] = {
    "locations.csv": ["location_id", "name", "seats", "open_hours"],
    "pos_daily.csv": ["biz_date", "location_id", "daypart", "covers", "net_sales", "checks"],
    "labor_daily.csv": ["biz_date", "location_id", "labor_cost", "labor_hours"],
    "reservations.csv": ["biz_date", "location_id", "booked_covers", "no_shows"],
    "guest_survey.csv": ["biz_date", "location_id", "responses", "avg_score"],
}

VALID_DAYPARTS = {"breakfast", "brunch", "lunch", "dinner", "latenight", "late night"}


class LoadError(RuntimeError):
    """Raised when a feed cannot be loaded at all (missing file, wrong schema)."""


# ---------------------------------------------------------------------------
# Reading and validation helpers
# ---------------------------------------------------------------------------

def _checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def read_csv(filename: str) -> list[dict[str, str]]:
    path = DATA_DIR / filename
    if not path.exists():
        raise LoadError(f"Required extract not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        header = [h.strip() for h in (reader.fieldnames or [])]
        expected = EXPECTED_SCHEMA[filename]
        if header != expected:
            raise LoadError(
                f"{filename}: unexpected columns.\n  expected {expected}\n  found    {header}"
            )
        return [{k.strip(): (v or "").strip() for k, v in row.items() if k} for row in reader]


def _as_date(value: str) -> date:
    return date.fromisoformat(value)


def _as_int(value: str) -> int:
    # Accept "12" and "12.0" - source extracts are not always strict.
    return int(float(value))


def _as_float(value: str) -> float:
    return float(value)


# ---------------------------------------------------------------------------
# The loader
# ---------------------------------------------------------------------------

class Loader:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.now = datetime.now().isoformat(timespec="seconds")
        self.locations: dict[str, int] = {}     # location_id -> restaurant_id
        self.runs: dict[str, int] = {}          # filename -> run_id
        self._run_id = 0
        self._dq_id = 0

    # -- governance ------------------------------------------------------
    def start_run(self, filename: str, table: str) -> int:
        self._run_id += 1
        self.conn.execute(
            "INSERT INTO ingestion_runs (run_id, source_system, target_table, "
            "started_at, status, source_checksum) VALUES (?,?,?,?,?,?)",
            (self._run_id, filename, table, self.now, "RUNNING",
             _checksum(DATA_DIR / filename)),
        )
        self.runs[filename] = self._run_id
        return self._run_id

    def finish_run(self, run_id: int, *, status: str, read: int, loaded: int,
                   rejected: int, start: str | None, end: str | None,
                   message: str = "") -> None:
        self.conn.execute(
            "UPDATE ingestion_runs SET finished_at=?, status=?, rows_read=?, "
            "rows_loaded=?, rows_rejected=?, watermark_start=?, watermark_end=?, "
            "message=? WHERE run_id=?",
            (datetime.now().isoformat(timespec="seconds"), status, read, loaded,
             rejected, start, end, message, run_id),
        )

    def record_check(self, filename: str, table: str, name: str, check_type: str,
                     status: str, observed: float | None = None,
                     expected: float | None = None, details: str = "") -> None:
        self._dq_id += 1
        self.conn.execute(
            "INSERT INTO data_quality_results (result_id, run_id, source_system, "
            "target_table, check_name, check_type, status, observed, expected, "
            "details, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (self._dq_id, self.runs.get(filename), filename, table, name,
             check_type, status, observed, expected, details,
             datetime.now().isoformat(timespec="seconds")),
        )
        if status != "PASS":
            logger.warning("data quality %s: %s / %s - %s", status, filename, name, details)

    # -- feeds -----------------------------------------------------------
    def load_locations(self) -> None:
        filename, table = "locations.csv", "restaurants"
        rows = read_csv(filename)
        run_id = self.start_run(filename, table)
        self.record_check(filename, table, "header matches expected schema",
                          "schema", "PASS", details=str(EXPECTED_SCHEMA[filename]))

        loaded, rejected = [], 0
        for index, row in enumerate(rows, start=1):
            try:
                location_id = row["location_id"]
                seats, hours = _as_int(row["seats"]), _as_float(row["open_hours"])
                if not location_id or not row["name"]:
                    raise ValueError("missing location_id or name")
                if seats <= 0 or not (0 < hours <= 24):
                    raise ValueError(f"implausible seats/open_hours: {seats}/{hours}")
            except (KeyError, ValueError) as exc:
                rejected += 1
                logger.warning("%s row %s rejected: %s", filename, index, exc)
                continue
            restaurant_id = len(loaded) + 1
            self.locations[location_id] = restaurant_id
            loaded.append((restaurant_id, location_id, row["name"], seats, hours, filename))

        bulk_insert(self.conn, table,
                    ["restaurant_id", "location_id", "restaurant_name", "seat_count",
                     "open_hours", "source_system"], loaded)
        self.finish_run(run_id, status="SUCCESS" if loaded else "FAILED",
                        read=len(rows), loaded=len(loaded), rejected=rejected,
                        start=None, end=None)
        self.record_check(filename, table, "at least one location loaded",
                          "validity", "PASS" if loaded else "FAIL",
                          observed=len(loaded), expected=1)

    def load_fact(
        self,
        filename: str,
        table: str,
        columns: list[str],
        parse: Callable[[dict[str, str]], tuple],
        *,
        rows_per_day_per_location: int = 1,
    ) -> None:
        """Generic daily-fact loader: validate, reject, load, then check."""
        rows = read_csv(filename)
        run_id = self.start_run(filename, table)
        self.record_check(filename, table, "header matches expected schema",
                          "schema", "PASS", details=str(EXPECTED_SCHEMA[filename]))

        loaded: list[tuple] = []
        rejected = 0
        seen: set[tuple] = set()
        dates: list[date] = []
        unknown_locations: set[str] = set()

        for index, row in enumerate(rows, start=1):
            location_id = row.get("location_id", "")
            if location_id not in self.locations:
                unknown_locations.add(location_id)
                rejected += 1
                continue
            try:
                business_date = _as_date(row["biz_date"])
                values = parse(row)
            except (KeyError, ValueError) as exc:
                rejected += 1
                logger.warning("%s row %s rejected: %s", filename, index, exc)
                continue

            key = (row["biz_date"], location_id, values[0] if table == "sales_daily" else "")
            if key in seen:
                rejected += 1
                logger.warning("%s row %s rejected: duplicate grain %s", filename, index, key)
                continue
            seen.add(key)
            dates.append(business_date)
            loaded.append((len(loaded) + 1, row["biz_date"],
                           self.locations[location_id], *values, filename, self.now))

        bulk_insert(self.conn, table, ["" + columns[0], "business_date", "restaurant_id",
                                       *columns[1:], "source_system", "loaded_at"], loaded)

        start = min(dates).isoformat() if dates else None
        end = max(dates).isoformat() if dates else None
        self.finish_run(run_id, status="SUCCESS" if loaded else "FAILED",
                        read=len(rows), loaded=len(loaded), rejected=rejected,
                        start=start, end=end)

        # ---- checks
        self.record_check(filename, table, "rows rejected during validation",
                          "validity", "PASS" if rejected == 0 else "WARN",
                          observed=rejected, expected=0,
                          details="" if rejected == 0 else f"{rejected} row(s) rejected")
        if unknown_locations:
            self.record_check(
                filename, table, "every row maps to a known location",
                "referential", "FAIL", observed=len(unknown_locations), expected=0,
                details=f"unknown location_id(s): {sorted(unknown_locations)}",
            )

        # Completeness: every location should report on every date in the window.
        if dates:
            distinct_days = len({d for d in dates})
            expected_rows = distinct_days * len(self.locations) * rows_per_day_per_location
            missing = self._missing_grain(table, rows_per_day_per_location)
            self.record_check(
                filename, table, "one row per location per business date",
                "completeness", "PASS" if not missing else "FAIL",
                observed=len(loaded), expected=expected_rows,
                details="" if not missing else
                "missing: " + "; ".join(f"{d} {loc}" for d, loc in missing[:10]),
            )

    def _missing_grain(self, table: str, per_day: int) -> list[tuple[str, str]]:
        """Which (business_date, location) pairs the feed never delivered."""
        sql = f"""
            SELECT d.business_date, r.location_id
            FROM (SELECT DISTINCT business_date FROM {table}) d
            CROSS JOIN restaurants r
            LEFT JOIN {table} f
              ON f.business_date = d.business_date AND f.restaurant_id = r.restaurant_id
            GROUP BY d.business_date, r.location_id
            HAVING COUNT(f.{table}_id) < {per_day}
            ORDER BY d.business_date, r.location_id
        """
        return [(row[0], row[1]) for row in self.conn.execute(sql).fetchall()]

    def reconcile(self) -> None:
        """Prove the warehouse totals equal the source files, to the cent."""
        checks = [
            ("pos_daily.csv", "sales_daily", "net_sales", float),
            ("pos_daily.csv", "sales_daily", "covers", int),
            ("pos_daily.csv", "sales_daily", "checks", int),
            ("labor_daily.csv", "labor_daily", "labor_cost", float),
            ("labor_daily.csv", "labor_daily", "labor_hours", float),
            ("reservations.csv", "reservations_daily", "booked_covers", int),
            ("guest_survey.csv", "guest_survey_daily", "responses", int),
        ]
        for filename, table, column, kind in checks:
            source_column = column
            source_total = sum(
                kind(float(row[source_column]))
                for row in read_csv(filename)
                if row.get("location_id") in self.locations
            )
            warehouse_total = self.conn.execute(
                f"SELECT COALESCE(SUM({column}), 0) FROM {table}"
            ).fetchone()[0]
            matches = abs(float(warehouse_total) - float(source_total)) < 0.01
            self.record_check(
                filename, table, f"{column} reconciles to source file",
                "reconciliation", "PASS" if matches else "FAIL",
                observed=round(float(warehouse_total), 2),
                expected=round(float(source_total), 2),
                details="" if matches else "warehouse total does not match the extract",
            )

    def cross_feed_checks(self) -> None:
        """Sanity checks that span feeds - the kind a reviewer would ask about."""
        # Labour coverage against the POS calendar: this is where the missing
        # Halyard record on the last day shows up.
        missing = self.conn.execute(
            """
            SELECT s.business_date, r.location_id
            FROM (SELECT DISTINCT business_date FROM sales_daily) s
            CROSS JOIN restaurants r
            LEFT JOIN labor_daily l
              ON l.business_date = s.business_date AND l.restaurant_id = r.restaurant_id
            WHERE l.labor_daily_id IS NULL
            ORDER BY s.business_date, r.location_id
            """
        ).fetchall()
        self.record_check(
            "labor_daily.csv", "labor_daily",
            "labour feed covers every trading day in the POS feed",
            "completeness", "PASS" if not missing else "FAIL",
            observed=len(missing), expected=0,
            details="" if not missing else
            "no labour record for: " + "; ".join(f"{d} {loc}" for d, loc in missing[:10]),
        )

        # No-shows cannot exceed covers booked.
        bad = self.conn.execute(
            "SELECT COUNT(*) FROM reservations_daily WHERE no_shows > booked_covers"
        ).fetchone()[0]
        self.record_check("reservations.csv", "reservations_daily",
                          "no-shows do not exceed booked covers", "validity",
                          "PASS" if bad == 0 else "FAIL", observed=bad, expected=0)

        # Survey scores must sit on the 1-5 scale.
        bad = self.conn.execute(
            "SELECT COUNT(*) FROM guest_survey_daily WHERE avg_score < 1 OR avg_score > 5"
        ).fetchone()[0]
        self.record_check("guest_survey.csv", "guest_survey_daily",
                          "average score is within the 1-5 scale", "validity",
                          "PASS" if bad == 0 else "FAIL", observed=bad, expected=0)

        # A day with covers but no sales (or the reverse) would break per-cover maths.
        bad = self.conn.execute(
            "SELECT COUNT(*) FROM sales_daily "
            "WHERE (covers = 0 AND net_sales > 0) OR (covers > 0 AND net_sales <= 0)"
        ).fetchone()[0]
        self.record_check("pos_daily.csv", "sales_daily",
                          "covers and net sales are consistent", "validity",
                          "PASS" if bad == 0 else "FAIL", observed=bad, expected=0)


# ---------------------------------------------------------------------------
# Feed definitions
# ---------------------------------------------------------------------------

def parse_pos(row: dict[str, str]) -> tuple:
    daypart = row["daypart"].strip().lower()
    if daypart not in VALID_DAYPARTS:
        raise ValueError(f"unknown daypart {daypart!r}")
    covers, checks = _as_int(row["covers"]), _as_int(row["checks"])
    net_sales = _as_float(row["net_sales"])
    if covers < 0 or checks < 0 or net_sales < 0:
        raise ValueError("negative covers/checks/net_sales")
    if checks > covers and covers > 0:
        raise ValueError(f"more checks ({checks}) than covers ({covers})")
    return (daypart, covers, checks, round(net_sales, 2))


def parse_labor(row: dict[str, str]) -> tuple:
    cost, hours = _as_float(row["labor_cost"]), _as_float(row["labor_hours"])
    if cost < 0 or hours < 0:
        raise ValueError("negative labour cost/hours")
    if hours > 0 and not (5 <= cost / hours <= 150):
        raise ValueError(f"implied hourly rate out of range: {cost / hours:.2f}")
    return (round(cost, 2), round(hours, 2))


def parse_reservations(row: dict[str, str]) -> tuple:
    booked, no_shows = _as_int(row["booked_covers"]), _as_int(row["no_shows"])
    if booked < 0 or no_shows < 0:
        raise ValueError("negative booked covers / no-shows")
    return (booked, no_shows)


def parse_survey(row: dict[str, str]) -> tuple:
    responses, score = _as_int(row["responses"]), _as_float(row["avg_score"])
    if responses < 0:
        raise ValueError("negative responses")
    if not (1.0 <= score <= 5.0):
        raise ValueError(f"score {score} outside the 1-5 scale")
    return (responses, round(score, 2))


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def load_all(conn) -> Loader:
    loader = Loader(conn)
    loader.load_locations()
    loader.load_fact("pos_daily.csv", "sales_daily",
                     ["sales_daily_id", "daypart", "covers", "checks", "net_sales"],
                     parse_pos, rows_per_day_per_location=2)
    loader.load_fact("labor_daily.csv", "labor_daily",
                     ["labor_daily_id", "labor_cost", "labor_hours"], parse_labor)
    loader.load_fact("reservations.csv", "reservations_daily",
                     ["reservations_daily_id", "booked_covers", "no_shows"],
                     parse_reservations)
    loader.load_fact("guest_survey.csv", "guest_survey_daily",
                     ["guest_survey_daily_id", "responses", "avg_score"], parse_survey)
    loader.reconcile()
    loader.cross_feed_checks()
    conn.commit()
    return loader


def print_report(counts: dict[str, int]) -> None:
    print("\n" + settings.DATA_BANNER)
    print(f"Database: {settings.db_file}\n")

    print("Loaded feeds")
    print("-" * 92)
    for run in ingestion_summary():
        window = (f"{run['watermark_start']} .. {run['watermark_end']}"
                  if run["watermark_start"] else "n/a")
        print(f"  {run['source_system']:<20} -> {run['target_table']:<20} "
              f"{run['rows_loaded']:>5} loaded  {run['rows_rejected']:>3} rejected  {window}")

    print("\nTable counts")
    print("-" * 92)
    width = max(len(t) for t in counts)
    for table, count in counts.items():
        print(f"  {table.ljust(width)}  {count:>8,}")

    issues = open_data_quality_issues()
    print("\nData quality")
    print("-" * 92)
    if not issues:
        print("  all checks passed")
    for issue in issues:
        print(f"  [{issue['status']}] {issue['target_table']}: {issue['check_name']}")
        if issue["details"]:
            print(f"         {issue['details']}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Load the operational CSV extracts into the demo warehouse."
    )
    parser.add_argument("--report", action="store_true",
                        help="show what is currently loaded and exit")
    args = parser.parse_args()

    if args.report:
        print_report(table_counts())
        return

    db_path = settings.db_file
    if db_path.exists():
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        extra = Path(str(db_path) + suffix)
        if extra.exists():
            extra.unlink()

    logger.info("Loading operational extracts from %s", DATA_DIR)
    conn = writable_connection()
    try:
        create_schema(conn)
        load_all(conn)
    finally:
        conn.close()

    print_report(table_counts())
    print("\nNext: python backend/seed_data.py   (simulates the inventory domain "
          "from these covers)")


if __name__ == "__main__":
    main()
