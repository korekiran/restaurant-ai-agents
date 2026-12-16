"""Shared test fixtures.

Tests run against the same warehouse the demo uses: the five provided CSV
extracts loaded by `load_data.py`, plus the seeded inventory simulation. If it
is missing it is built once; the seed is fixed, so expected values are stable.

Expected numbers are recomputed here from the CSV files or with independent raw
SQL, never by calling the application's own functions - so a bug in
analytics.py cannot make its own test pass.
"""
from __future__ import annotations

import csv
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND = REPO_ROOT / "backend"
DATA_DIR = REPO_ROOT / "data"
sys.path.insert(0, str(BACKEND))

from config import settings  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def database() -> Path:
    if not settings.db_file.exists():
        import load_data
        import seed_data
        from database import create_schema, writable_connection

        conn = writable_connection()
        try:
            create_schema(conn)
            load_data.load_all(conn)
        finally:
            conn.close()
        seed_data.generate(force=True)
    return settings.db_file


@pytest.fixture(scope="session")
def conn(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    yield connection
    connection.close()


@pytest.fixture(scope="session")
def latest_day(conn: sqlite3.Connection) -> str:
    return conn.execute("SELECT MAX(business_date) AS d FROM sales_daily").fetchone()["d"]


@pytest.fixture(scope="session")
def csv_rows() -> dict[str, list[dict[str, str]]]:
    """The source extracts, read straight from disk - the independent truth."""
    out: dict[str, list[dict[str, str]]] = {}
    for name in ("locations.csv", "pos_daily.csv", "labor_daily.csv",
                 "reservations.csv", "guest_survey.csv"):
        with (DATA_DIR / name).open(newline="", encoding="utf-8-sig") as handle:
            out[name] = [dict(row) for row in csv.DictReader(handle)]
    return out


@pytest.fixture(autouse=True)
def clean_sessions():
    """Each test starts with no conversation history."""
    import agents

    agents.reset_sessions()
    yield
    agents.reset_sessions()


@pytest.fixture(autouse=True)
def deterministic_narration(monkeypatch):
    """Pin the suite to the deterministic narrator.

    The numbers are identical either way - they come from SQL, not the model -
    so the suite asserts on them without spending a paid API call per test or
    depending on a network round trip. The live path is exercised by
    `test_live_llm.py`, which is skipped unless a model is configured.
    """
    import agents

    monkeypatch.setattr(agents, "_get_client", lambda: None)


def scalar(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> float | None:
    row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def approx(value, expected, tolerance=0.01):
    """Compare with an absolute tolerance that survives 2-dp rounding."""
    if expected in (None, 0):
        return value in (None, 0) or abs(float(value or 0)) < tolerance
    return abs(float(value) - float(expected)) <= max(tolerance, abs(expected) * 0.0005)
