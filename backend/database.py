"""SQLite data access with a thin adapter seam, plus the read-only SQL guard.

Two things live here:

1. A small adapter (`SQLiteAdapter`, `PostgresAdapter`) so the certified queries
   in analytics.py / inventory.py are written once, against one parameter style
   (`:name`), and can later target PostgreSQL or Amazon Redshift without the
   agents changing. The adapter translates the parameter style and opens the
   connection; nothing else in the codebase touches a driver.

2. The guard that every agent-issued query passes through. Defence is
   structural, not prompt-based:
     * the connection used for agent queries is opened read-only at the driver
       level (SQLite `mode=ro` URI), so a write cannot succeed even if the
       validator were bypassed;
     * only a single statement is accepted, it must be a SELECT/WITH, and every
       identifier it references must be on the table allow-list;
     * values are always bound parameters - user text is never concatenated
       into SQL;
     * a row cap and a statement timeout bound the blast radius.
"""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from config import logger, settings

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

TABLES: tuple[str, ...] = (
    # Loaded from the operational extracts in data/*.csv
    "restaurants",
    "sales_daily",
    "labor_daily",
    "reservations_daily",
    "guest_survey_daily",
    # Simulated inventory domain (no inventory feed was provided)
    "ingredients",
    "inventory",
    "inventory_movements",
    "suppliers",
    "supplier_prices",
    "purchase_orders",
    # Pipeline governance
    "ingestion_runs",
    "data_quality_results",
)

# Agent-issued SQL may only reference these tables.
ALLOWED_TABLES: frozenset[str] = frozenset(TABLES)

# Column access policy for agent queries: {"table.column": "never" |
# "aggregate_only"}. The provided extracts are daily aggregates and contain no
# personal data, so the policy is empty; it is the enforcement point for when
# an employee- or guest-level feed is added. See _check_restricted_columns.
RESTRICTED_COLUMNS: dict[str, str] = {}

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;

-- ===========================================================================
-- Loaded from the provided operational extracts (data/*.csv)
-- ===========================================================================

CREATE TABLE IF NOT EXISTS restaurants (
    restaurant_id   INTEGER PRIMARY KEY,
    location_id     TEXT    NOT NULL UNIQUE,   -- source system key (LRK/HAL/EMB)
    restaurant_name TEXT    NOT NULL UNIQUE,
    seat_count      INTEGER NOT NULL,
    open_hours      REAL    NOT NULL,          -- service hours per day
    source_system   TEXT    NOT NULL DEFAULT 'locations.csv'
);

-- One row per business date, location and daypart. Grain of pos_daily.csv.
CREATE TABLE IF NOT EXISTS sales_daily (
    sales_daily_id INTEGER PRIMARY KEY,
    business_date  TEXT    NOT NULL,           -- YYYY-MM-DD
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(restaurant_id),
    daypart        TEXT    NOT NULL,           -- lunch / dinner
    covers         INTEGER NOT NULL,
    checks         INTEGER NOT NULL,
    net_sales      REAL    NOT NULL,           -- excludes tax and tips
    source_system  TEXT    NOT NULL DEFAULT 'pos_daily.csv',
    loaded_at      TEXT    NOT NULL,
    UNIQUE (business_date, restaurant_id, daypart)
);

-- One row per business date and location. Grain of labor_daily.csv.
-- Note: this feed is not complete; see data_quality_results.
CREATE TABLE IF NOT EXISTS labor_daily (
    labor_daily_id INTEGER PRIMARY KEY,
    business_date  TEXT    NOT NULL,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(restaurant_id),
    labor_cost     REAL    NOT NULL,
    labor_hours    REAL    NOT NULL,
    source_system  TEXT    NOT NULL DEFAULT 'labor_daily.csv',
    loaded_at      TEXT    NOT NULL,
    UNIQUE (business_date, restaurant_id)
);

CREATE TABLE IF NOT EXISTS reservations_daily (
    reservations_daily_id INTEGER PRIMARY KEY,
    business_date  TEXT    NOT NULL,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(restaurant_id),
    booked_covers  INTEGER NOT NULL,
    no_shows       INTEGER NOT NULL,
    source_system  TEXT    NOT NULL DEFAULT 'reservations.csv',
    loaded_at      TEXT    NOT NULL,
    UNIQUE (business_date, restaurant_id)
);

CREATE TABLE IF NOT EXISTS guest_survey_daily (
    guest_survey_daily_id INTEGER PRIMARY KEY,
    business_date  TEXT    NOT NULL,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(restaurant_id),
    responses      INTEGER NOT NULL,
    avg_score      REAL    NOT NULL,           -- 1-5
    source_system  TEXT    NOT NULL DEFAULT 'guest_survey.csv',
    loaded_at      TEXT    NOT NULL,
    UNIQUE (business_date, restaurant_id)
);

-- ===========================================================================
-- Inventory domain - SIMULATED. The provided extracts contain no inventory
-- feed, so this is generated, with daily depletion driven by the real covers
-- in sales_daily so the two domains agree.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS ingredients (
    ingredient_id        INTEGER PRIMARY KEY,
    ingredient_name      TEXT    NOT NULL UNIQUE,
    category             TEXT    NOT NULL,
    stock_uom            TEXT    NOT NULL,      -- kg / L / ea
    unit_cost            REAL    NOT NULL,
    shelf_life_days      INTEGER NOT NULL,
    storage_type         TEXT    NOT NULL,
    safety_stock_days    REAL    NOT NULL DEFAULT 2.0,
    is_active            INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS inventory (
    inventory_id        INTEGER PRIMARY KEY,
    restaurant_id       INTEGER NOT NULL REFERENCES restaurants(restaurant_id),
    ingredient_id       INTEGER NOT NULL REFERENCES ingredients(ingredient_id),
    as_of_date          TEXT    NOT NULL,
    on_hand_qty         REAL    NOT NULL,
    reserved_qty        REAL    NOT NULL DEFAULT 0,
    on_order_qty        REAL    NOT NULL DEFAULT 0,
    available_qty       REAL    NOT NULL,
    stock_uom           TEXT    NOT NULL,
    unit_cost           REAL    NOT NULL,
    stock_value         REAL    NOT NULL,
    par_level           REAL    NOT NULL,
    reorder_point       REAL    NOT NULL,
    earliest_expiry_date TEXT,
    last_counted_date   TEXT,
    primary_supplier_id INTEGER REFERENCES suppliers(supplier_id),
    UNIQUE (restaurant_id, ingredient_id)
);

CREATE TABLE IF NOT EXISTS inventory_movements (
    movement_id    INTEGER PRIMARY KEY,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(restaurant_id),
    ingredient_id  INTEGER NOT NULL REFERENCES ingredients(ingredient_id),
    business_date  TEXT    NOT NULL,
    movement_type  TEXT    NOT NULL,            -- RECEIPT / USAGE / WASTE / ADJUSTMENT
    quantity       REAL    NOT NULL,            -- signed, in stock_uom
    stock_uom      TEXT    NOT NULL,
    unit_cost      REAL    NOT NULL,
    value_usd      REAL    NOT NULL,            -- signed
    reason_code    TEXT,
    reference      TEXT
);

CREATE TABLE IF NOT EXISTS suppliers (
    supplier_id      INTEGER PRIMARY KEY,
    supplier_name    TEXT    NOT NULL UNIQUE,
    supplier_code    TEXT    NOT NULL UNIQUE,
    category         TEXT    NOT NULL,
    contact_email    TEXT,
    lead_time_days   REAL    NOT NULL,
    min_order_value  REAL    NOT NULL DEFAULT 0,
    on_time_target_pct REAL  NOT NULL DEFAULT 95.0,
    is_active        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS supplier_prices (
    price_id                 INTEGER PRIMARY KEY,
    supplier_id              INTEGER NOT NULL REFERENCES suppliers(supplier_id),
    ingredient_id            INTEGER NOT NULL REFERENCES ingredients(ingredient_id),
    purchase_uom             TEXT    NOT NULL,
    pack_size                REAL    NOT NULL,
    pack_description         TEXT    NOT NULL,
    price_per_purchase_uom   REAL    NOT NULL,
    price_per_stock_uom      REAL    NOT NULL,
    min_order_qty            REAL    NOT NULL DEFAULT 1,
    is_preferred             INTEGER NOT NULL DEFAULT 0,
    UNIQUE (supplier_id, ingredient_id)
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    purchase_order_id INTEGER PRIMARY KEY,
    po_number         TEXT    NOT NULL UNIQUE,
    restaurant_id     INTEGER NOT NULL REFERENCES restaurants(restaurant_id),
    supplier_id       INTEGER NOT NULL REFERENCES suppliers(supplier_id),
    ordered_date      TEXT    NOT NULL,
    promised_date     TEXT    NOT NULL,
    received_date     TEXT,
    status            TEXT    NOT NULL,
    total_cost        REAL    NOT NULL DEFAULT 0,
    days_late         INTEGER NOT NULL DEFAULT 0,
    created_by        TEXT    NOT NULL DEFAULT 'simulation'
);

-- ===========================================================================
-- Pipeline governance: what was loaded, from where, and whether it was sound.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS ingestion_runs (
    run_id         INTEGER PRIMARY KEY,
    source_system  TEXT    NOT NULL,            -- the CSV file / feed name
    target_table   TEXT    NOT NULL,
    started_at     TEXT    NOT NULL,
    finished_at    TEXT,
    status         TEXT    NOT NULL,            -- SUCCESS / FAILED
    rows_read      INTEGER NOT NULL DEFAULT 0,
    rows_loaded    INTEGER NOT NULL DEFAULT 0,
    rows_rejected  INTEGER NOT NULL DEFAULT 0,
    watermark_start TEXT,
    watermark_end  TEXT,
    source_checksum TEXT,
    message        TEXT
);

CREATE TABLE IF NOT EXISTS data_quality_results (
    result_id      INTEGER PRIMARY KEY,
    run_id         INTEGER REFERENCES ingestion_runs(run_id),
    source_system  TEXT    NOT NULL,
    target_table   TEXT    NOT NULL,
    check_name     TEXT    NOT NULL,
    check_type     TEXT    NOT NULL,            -- schema/completeness/validity/reconciliation
    status         TEXT    NOT NULL,            -- PASS / WARN / FAIL
    observed       REAL,
    expected       REAL,
    details        TEXT,
    checked_at     TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_sales_daily_rest_date ON sales_daily(restaurant_id, business_date);
CREATE INDEX IF NOT EXISTS ix_sales_daily_date ON sales_daily(business_date);
CREATE INDEX IF NOT EXISTS ix_labor_daily_rest_date ON labor_daily(restaurant_id, business_date);
CREATE INDEX IF NOT EXISTS ix_resv_daily_rest ON reservations_daily(restaurant_id, business_date);
CREATE INDEX IF NOT EXISTS ix_survey_daily_rest ON guest_survey_daily(restaurant_id, business_date);
CREATE INDEX IF NOT EXISTS ix_move_rest_date ON inventory_movements(restaurant_id, business_date);
CREATE INDEX IF NOT EXISTS ix_move_ing_date ON inventory_movements(ingredient_id, business_date);
CREATE INDEX IF NOT EXISTS ix_inv_rest_ing ON inventory(restaurant_id, ingredient_id);
CREATE INDEX IF NOT EXISTS ix_po_supplier ON purchase_orders(supplier_id, ordered_date);
CREATE INDEX IF NOT EXISTS ix_dq_table ON data_quality_results(target_table, status);
"""


# ---------------------------------------------------------------------------
# Adapter seam  (SQLite today, PostgreSQL / Redshift tomorrow)
# ---------------------------------------------------------------------------

_NAMED_PARAM = re.compile(r":([a-zA-Z_][a-zA-Z0-9_]*)")


class SQLAdapter:
    """Minimal warehouse adapter.

    Certified SQL is authored once using `:name` placeholders. Each adapter
    renders that into its driver's parameter style and supplies connections.
    """

    name = "base"

    def limit_clause(self, n: int) -> str:
        """SQL fragment used to cap returned rows."""
        return f"LIMIT {int(n)}"

    def render(self, sql: str, params: dict[str, Any]) -> tuple[str, Any]:
        raise NotImplementedError

    def connect(self, readonly: bool = True):
        raise NotImplementedError


class SQLiteAdapter(SQLAdapter):
    name = "sqlite"

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    def render(self, sql: str, params: dict[str, Any]) -> tuple[str, Any]:
        # sqlite3 understands :name natively.
        return sql, dict(params)

    def connect(self, readonly: bool = True) -> sqlite3.Connection:
        if readonly:
            if not self.db_path.exists():
                raise FileNotFoundError(
                    f"Database not found at {self.db_path}. "
                    "Run: python backend/seed_data.py"
                )
            uri = f"file:{self.db_path.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=10)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn


class PostgresAdapter(SQLAdapter):
    """PostgreSQL / Amazon Redshift adapter.

    Not exercised by the local demo (the demo runs entirely on SQLite), but it
    is the reason the certified queries use `:name` placeholders: porting means
    pointing this adapter at the cluster, not rewriting the agents. Redshift
    speaks the PostgreSQL wire protocol, so the same class serves both.
    """

    name = "postgresql"

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def render(self, sql: str, params: dict[str, Any]) -> tuple[str, Any]:
        # :name -> %(name)s  (psycopg named parameter style)
        return _NAMED_PARAM.sub(lambda m: f"%({m.group(1)})s", sql), dict(params)

    def connect(self, readonly: bool = True):  # pragma: no cover - needs a server
        try:
            import psycopg  # type: ignore
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "PostgresAdapter requires the optional 'psycopg' driver."
            ) from exc
        conn = psycopg.connect(self.dsn)
        if readonly:
            conn.read_only = True
        return conn


def get_adapter() -> SQLAdapter:
    """The active adapter. SQLite for this demo (see README for the port path)."""
    return SQLiteAdapter(settings.db_file)


# ---------------------------------------------------------------------------
# Read-only SQL guard
# ---------------------------------------------------------------------------

class UnsafeSQLError(ValueError):
    """Raised when a query fails the read-only / allow-list checks."""


_COMMENT_RE = re.compile(r"(--[^\n]*)|(/\*.*?\*/)", re.S)
_FORBIDDEN = (
    "insert", "update", "delete", "drop", "alter", "create", "replace",
    "truncate", "attach", "detach", "pragma", "vacuum", "reindex", "grant",
    "revoke", "trigger", "commit", "rollback", "begin", "savepoint", "load_extension",
)
# FROM / JOIN targets, used to enforce the table allow-list.
_TABLE_REF_RE = re.compile(r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.I)
_CTE_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s+as\s*\(", re.I)


def strip_comments(sql: str) -> str:
    return _COMMENT_RE.sub(" ", sql)


def validate_readonly_sql(sql: str) -> str:
    """Structurally validate an agent-issued query. Raises `UnsafeSQLError`.

    Checked: single statement, SELECT/WITH only, no DDL/DML keywords, every
    FROM/JOIN target on the allow-list (CTE names excepted), no restricted
    column referenced.
    """
    if not sql or not sql.strip():
        raise UnsafeSQLError("Empty query.")

    cleaned = strip_comments(sql).strip().rstrip(";").strip()

    if ";" in cleaned:
        raise UnsafeSQLError("Multiple statements are not allowed.")

    lowered = " " + re.sub(r"\s+", " ", cleaned.lower()) + " "
    if not (lowered.lstrip().startswith("select") or lowered.lstrip().startswith("with")):
        raise UnsafeSQLError("Only SELECT/WITH queries are allowed.")

    for word in _FORBIDDEN:
        if re.search(rf"\b{word}\b", lowered):
            raise UnsafeSQLError(f"Disallowed SQL keyword: {word.upper()}")

    cte_names = {m.lower() for m in _CTE_RE.findall(cleaned)}
    referenced = {t.lower() for t in _TABLE_REF_RE.findall(cleaned)}
    unknown = referenced - ALLOWED_TABLES - cte_names
    if unknown:
        raise UnsafeSQLError(
            "Query references tables outside the allow-list: " + ", ".join(sorted(unknown))
        )

    _check_restricted_columns(lowered)
    return cleaned


_AGGREGATES = ("sum", "avg", "min", "max", "count", "total")


def _inside_aggregate(sql: str, position: int) -> bool:
    """True when `position` sits inside the parentheses of an aggregate call.

    Walks left from the column reference tracking parenthesis depth, so
    `SUM(worked_hours * hourly_rate)` passes while a bare `hourly_rate` or
    `ROUND(hourly_rate, 2)` does not.
    """
    depth = 0
    index = position - 1
    while index >= 0:
        char = sql[index]
        if char == ")":
            depth += 1
        elif char == "(":
            if depth == 0:
                head = sql[:index].rstrip()
                if any(head.endswith(name) for name in _AGGREGATES):
                    return True
                # Not an aggregate - keep walking outwards.
                position = index
            else:
                depth -= 1
        index -= 1
    return False


def _check_restricted_columns(lowered_sql: str) -> None:
    """Enforce the column policy in RESTRICTED_COLUMNS.

    Two policies are supported. "never" means the column may not appear in an
    agent query at all; "aggregate_only" means it may appear only inside
    SUM/AVG/MIN/MAX/COUNT, which keeps "what did labour cost?" answerable while
    "what does this person earn?" is not.

    The provided extracts are daily aggregates and carry no personal data, so
    the policy is currently empty - this is the enforcement point for when a
    finer-grained feed is added.
    """
    for column, policy in RESTRICTED_COLUMNS.items():
        bare = column.split(".")[-1]
        pattern = r"\b" + re.escape(bare) + r"\b"
        for match in re.finditer(pattern, lowered_sql):
            if policy == "aggregate_only" and _inside_aggregate(lowered_sql, match.start()):
                continue
            detail = ("may only be used inside an aggregate (SUM/AVG/COUNT)"
                      if policy == "aggregate_only" else "is not available to agents")
            raise UnsafeSQLError(
                f"Query references restricted column {column}, which {detail}."
            )


# ---------------------------------------------------------------------------
# Query execution
# ---------------------------------------------------------------------------

@dataclass
class QueryResult:
    """Rows plus the evidence needed to defend the number they produced."""

    rows: list[dict[str, Any]]
    sql: str
    params: dict[str, Any]
    row_count: int
    duration_ms: float
    source_tables: list[str] = field(default_factory=list)
    truncated: bool = False

    @property
    def first(self) -> dict[str, Any]:
        return self.rows[0] if self.rows else {}

    def scalar(self, key: str, default: Any = None) -> Any:
        value = self.first.get(key, default)
        return default if value is None else value

    def evidence(self) -> dict[str, Any]:
        return {
            "sql": self.sql,
            "parameters": self.params,
            "row_count": self.row_count,
            "duration_ms": round(self.duration_ms, 2),
            "source_tables": self.source_tables,
            "truncated": self.truncated,
        }


MAX_ROWS = 5000
STATEMENT_TIMEOUT_SECONDS = 20


def _enforce_limit(sql: str, max_rows: int) -> str:
    if re.search(r"\blimit\s+\d+\s*$", sql, re.I):
        return sql
    return f"{sql}\nLIMIT {max_rows}"


def run_query(
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    max_rows: int = MAX_ROWS,
    adapter: SQLAdapter | None = None,
) -> QueryResult:
    """Validate, bind and execute a read-only query. The only way agents query."""
    params = dict(params or {})
    adapter = adapter or get_adapter()

    safe_sql = validate_readonly_sql(sql)
    source_tables = sorted({t.lower() for t in _TABLE_REF_RE.findall(safe_sql)} & ALLOWED_TABLES)
    limited = _enforce_limit(safe_sql, max_rows + 1)
    rendered, bound = adapter.render(limited, params)

    started = time.perf_counter()
    conn = adapter.connect(readonly=True)
    try:
        if isinstance(conn, sqlite3.Connection):
            # Belt and braces: the connection is already mode=ro.
            conn.execute("PRAGMA query_only = ON")
            deadline = time.monotonic() + STATEMENT_TIMEOUT_SECONDS
            conn.set_progress_handler(
                lambda: 1 if time.monotonic() > deadline else 0, 10_000
            )
        cursor = conn.execute(rendered, bound)
        fetched = cursor.fetchall()
        rows = [dict(r) for r in fetched]
    except sqlite3.OperationalError as exc:
        raise UnsafeSQLError(f"Query could not be executed: {exc}") from exc
    finally:
        try:
            conn.close()
        except Exception:  # pragma: no cover - defensive
            pass

    duration_ms = (time.perf_counter() - started) * 1000.0
    truncated = len(rows) > max_rows
    if truncated:
        rows = rows[:max_rows]

    logger.debug("query ok rows=%s ms=%.1f tables=%s", len(rows), duration_ms, source_tables)
    return QueryResult(
        rows=rows,
        sql=safe_sql,
        params=params,
        row_count=len(rows),
        duration_ms=duration_ms,
        source_tables=source_tables,
        truncated=truncated,
    )


# ---------------------------------------------------------------------------
# Write path (seeding only - never reachable from the API)
# ---------------------------------------------------------------------------

def writable_connection() -> sqlite3.Connection:
    """Read/write connection used solely by `seed_data.py`."""
    return SQLiteAdapter(settings.db_file).connect(readonly=False)


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.commit()


def bulk_insert(conn: sqlite3.Connection, table: str, columns: Sequence[str],
                rows: Iterable[Sequence[Any]]) -> int:
    placeholders = ",".join("?" for _ in columns)
    sql = f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders})"
    batch = list(rows)
    conn.executemany(sql, batch)
    return len(batch)


def database_exists() -> bool:
    return settings.db_file.exists()


def table_counts() -> dict[str, int]:
    """Row counts per table - used by /api/health and the seed report."""
    counts: dict[str, int] = {}
    adapter = get_adapter()
    conn = adapter.connect(readonly=True)
    try:
        for table in TABLES:
            try:
                counts[table] = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
            except sqlite3.Error:
                counts[table] = -1
    finally:
        conn.close()
    return counts


def data_freshness() -> dict[str, Any]:
    """Per-feed as-of dates and load status, so answers can show their lineage."""
    row = run_query(
        """
        SELECT
            (SELECT MAX(business_date) FROM sales_daily)         AS sales_through,
            (SELECT MAX(business_date) FROM labor_daily)         AS labor_through,
            (SELECT MAX(business_date) FROM reservations_daily)  AS reservations_through,
            (SELECT MAX(business_date) FROM guest_survey_daily)  AS survey_through,
            (SELECT MAX(business_date) FROM inventory_movements) AS inventory_through,
            (SELECT MAX(as_of_date)    FROM inventory)           AS stock_as_of,
            (SELECT COUNT(*)           FROM sales_daily)         AS sales_rows,
            (SELECT MAX(finished_at)   FROM ingestion_runs)      AS last_load_at
        """
    ).first
    return {
        "sales_through": row.get("sales_through"),
        "labor_through": row.get("labor_through"),
        "reservations_through": row.get("reservations_through"),
        "survey_through": row.get("survey_through"),
        "inventory_through": row.get("inventory_through"),
        "stock_as_of": row.get("stock_as_of"),
        "sales_rows": row.get("sales_rows"),
        "last_load_at": row.get("last_load_at"),
        "source": "operational CSV extracts loaded into the demo warehouse",
        "open_data_quality_issues": len(open_data_quality_issues()),
        "banner": settings.DATA_BANNER,
    }


def open_data_quality_issues() -> list[dict[str, Any]]:
    """Checks that did not pass on the most recent load of each feed.

    Surfaced next to any answer the gap could distort, so a known hole in a
    feed is visible before the number is read rather than after.
    """
    return run_query(
        """
        SELECT source_system, target_table, check_name, check_type,
               status, observed, expected, details, checked_at
        FROM data_quality_results
        WHERE status IN ('WARN', 'FAIL')
        ORDER BY CASE status WHEN 'FAIL' THEN 0 ELSE 1 END, target_table
        """
    ).rows


def ingestion_summary() -> list[dict[str, Any]]:
    """One row per feed: what was loaded, when, and over which dates."""
    return run_query(
        """
        SELECT source_system, target_table, status, rows_read, rows_loaded,
               rows_rejected, watermark_start, watermark_end, finished_at
        FROM ingestion_runs
        ORDER BY source_system
        """
    ).rows


__all__ = [
    "ALLOWED_TABLES",
    "QueryResult",
    "RESTRICTED_COLUMNS",
    "SCHEMA_SQL",
    "SQLAdapter",
    "SQLiteAdapter",
    "PostgresAdapter",
    "TABLES",
    "UnsafeSQLError",
    "bulk_insert",
    "create_schema",
    "data_freshness",
    "database_exists",
    "ingestion_summary",
    "open_data_quality_issues",
    "get_adapter",
    "run_query",
    "table_counts",
    "validate_readonly_sql",
    "writable_connection",
]
