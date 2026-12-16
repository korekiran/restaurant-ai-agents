"""HTTP contract tests for the four endpoints."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from main import app


@pytest.fixture(scope="module")
def client() -> TestClient:
    with TestClient(app) as test_client:
        yield test_client


def test_health_reports_status_tables_and_llm_mode(client):
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert body["tables"]["sales_daily"] > 0
    assert body["app"]["llm_mode"] in {"live", "deterministic_demo"}
    assert body["latest_business_date"]
    assert body["agents"]["orchestration"] == "langgraph"


def test_health_describes_which_data_is_loaded_and_which_is_simulated(client):
    body = client.get("/api/health").json()
    sources = body["data_sources"]
    assert "pos_daily.csv" in sources["loaded_from_extracts"]["feeds"]
    assert "sales_daily" in sources["loaded_from_extracts"]["tables"]
    assert "inventory" in sources["simulated"]["tables"]
    assert body["ingestion"], "every feed should report an ingestion run"


def test_health_surfaces_open_data_quality_issues(client):
    body = client.get("/api/health").json()
    assert any(issue["target_table"] == "labor_daily"
               for issue in body["data_quality"])


def test_dashboard_reports_the_labour_coverage_gap(client):
    body = client.get("/api/dashboard?days=30").json()
    gaps = body["labor_coverage_gaps"]
    assert len(gaps) == 1
    assert gaps[0]["restaurant_name"] == "Halyard Oyster Bar"
    assert gaps[0]["business_date"] == "2026-10-25"


def test_health_never_leaks_the_api_key(client):
    body = client.get("/api/health").json()
    assert body["app"]["llm_api_key"] in {"set", "unset"}
    assert "sk-" not in str(body)


def test_dashboard_returns_kpis_trend_and_restaurants(client):
    body = client.get("/api/dashboard?days=30").json()
    assert body["kpis"]["net_sales"] > 0
    assert body["kpis"]["labor_pct"] > 0
    assert body["kpis"]["revpash"] > 0
    assert 1 <= body["kpis"]["guest_score"] <= 5
    assert body["kpis"]["no_show_rate"] > 0
    assert len(body["revenue_trend"]) == 30
    assert len(body["restaurants"]) == 3
    assert "Demonstration data" in body["data_banner"]
    # KPI cards must be able to show the definition behind each number.
    assert body["metric_definitions"]["net_sales"]["definition"]


def test_dashboard_totals_match_the_trend_series(client):
    body = client.get("/api/dashboard?days=7").json()
    total = sum(point["net_sales"] for point in body["revenue_trend"])
    assert abs(total - body["kpis"]["net_sales"]) < 1.0


def test_dashboard_range_is_bounded(client):
    body = client.get("/api/dashboard?days=9999").json()
    assert body["period"]["days"] <= 90


def test_inventory_endpoint_shape(client):
    body = client.get("/api/inventory").json()
    assert body["summary"]["inventory_value"] > 0
    assert isinstance(body["low_stock"], list)
    assert isinstance(body["reorder_proposals"], list)
    assert "never submits purchase orders" in body["notice"]
    assert body["as_of"]


def test_chat_returns_the_full_evidence_envelope(client):
    body = client.post("/api/chat", json={"message": "What were yesterday's sales?"}).json()
    assert body["agent"] == "business_analytics"
    assert body["metrics"][0]["metric_id"] == "net_sales"
    assert body["evidence"][0]["sql"].lower().startswith("select")
    assert body["freshness"]["sales_through"]
    assert body["session_id"]


def test_chat_keeps_context_across_requests(client):
    first = client.post(
        "/api/chat", json={"message": "Sales at Halyard Oyster Bar last week"}
    ).json()
    second = client.post(
        "/api/chat",
        json={"message": "What about labor costs?", "session_id": first["session_id"]},
    ).json()
    assert second["session_id"] == first["session_id"]
    assert "Halyard Oyster Bar" in second["scope"]["label"]
    assert second["routing"]["intent"] == "labor"


def test_chat_rejects_an_empty_message(client):
    assert client.post("/api/chat", json={"message": ""}).status_code == 422


def test_chat_rejects_an_oversized_message(client):
    response = client.post("/api/chat", json={"message": "x" * 5000})
    assert response.status_code == 422


def test_openapi_document_is_generated(client):
    spec = client.get("/openapi.json").json()
    for path in ("/api/chat", "/api/dashboard", "/api/inventory", "/api/health"):
        assert path in spec["paths"]


def test_module_entry_point_starts_on_the_configured_host_and_port(monkeypatch):
    """`python backend/main.py` must work, not just the uvicorn command.

    main.run() reads settings.backend_host; when that attribute was missing the
    entry point raised AttributeError before the server ever bound.
    """
    import uvicorn

    import main
    from config import settings

    captured: dict = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: captured.update(a=a, k=k))

    main.run()

    assert captured["a"] == ("main:app",)
    assert captured["k"]["host"] == settings.backend_host
    assert captured["k"]["port"] == settings.backend_port


def test_backend_host_defaults_to_loopback(monkeypatch):
    """The demo holds an API key; it must not bind a public interface by default."""
    from config import Settings

    monkeypatch.delenv("BACKEND_HOST", raising=False)
    assert Settings().backend_host == "127.0.0.1"
