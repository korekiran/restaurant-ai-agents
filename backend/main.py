"""FastAPI application.

Four endpoints, which is all the UI needs:

    POST /api/chat       one turn through the LangGraph two-agent workflow
    GET  /api/dashboard  portfolio KPIs, revenue trend, restaurant table
    GET  /api/inventory  stock position, low stock, reorder proposals, waste
    GET  /api/health     database counts, data freshness, LLM mode

Run with:  python -m uvicorn main:app --reload --port 8000   (from backend/)
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

import agents  # noqa: E402
from analytics import dashboard_payload, latest_business_date  # noqa: E402
from config import REPO_ROOT, logger, settings  # noqa: E402
from database import (  # noqa: E402
    UnsafeSQLError,
    data_freshness,
    database_exists,
    ingestion_summary,
    open_data_quality_issues,
    table_counts,
)
from inventory import inventory_payload  # noqa: E402
from schemas import ChatRequest, ChatResponse  # noqa: E402

app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    description=(
        "Two-agent analytics platform for a multi-concept restaurant group: a "
        "Business Analytics agent and an Inventory Intelligence agent over a "
        "shared SQLite warehouse. All data is synthetic."
    ),
)

# The Vite dev server proxies /api, so CORS only matters if the UI is opened
# directly on its own origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        f"http://localhost:{settings.frontend_port}",
        f"http://127.0.0.1:{settings.frontend_port}",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    if request.url.path.startswith("/api"):
        logger.info("%s %s -> %s in %.0fms", request.method, request.url.path,
                    response.status_code, (time.perf_counter() - started) * 1000)
    return response


@app.exception_handler(UnsafeSQLError)
async def unsafe_sql_handler(_request: Request, exc: UnsafeSQLError):
    logger.warning("blocked query: %s", exc)
    return JSONResponse(
        status_code=400,
        content={"error": "query_rejected", "detail": str(exc)},
    )


def _require_database() -> None:
    if not database_exists():
        raise HTTPException(
            status_code=503,
            detail="Warehouse not found. Run: python backend/load_data.py "
                   "then python backend/seed_data.py",
        )


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

@app.post("/api/chat", response_model=ChatResponse)
async def chat(request: ChatRequest) -> ChatResponse:
    """Ask either agent a question. The router decides which one answers."""
    _require_database()
    try:
        result = agents.ask(request.message, request.session_id)
    except UnsafeSQLError:
        raise
    except Exception as exc:  # pragma: no cover - surfaced to the user as 500
        logger.exception("chat failed")
        raise HTTPException(status_code=500,
                            detail=f"The agent could not complete that request: {exc}")
    return ChatResponse(**result)


@app.get("/api/dashboard")
async def dashboard(days: int = 30) -> dict:
    """Portfolio KPIs and trends for the overview page."""
    _require_database()
    days = max(1, min(90, days))
    payload = dashboard_payload(days)
    payload["freshness"] = data_freshness()
    payload["data_banner"] = settings.DATA_BANNER
    return payload


@app.get("/api/inventory")
async def inventory_view() -> dict:
    """Stock position, low stock, reorder proposals, waste and suppliers."""
    _require_database()
    payload = inventory_payload()
    payload["freshness"] = data_freshness()
    payload["data_banner"] = settings.DATA_BANNER
    return payload


@app.get("/api/health")
async def health() -> dict:
    """Database counts, data freshness and whether a live model is configured."""
    payload: dict = {
        "status": "ok" if database_exists() else "database_missing",
        "app": settings.public_dict(),
        "agents": {
            "business_analytics": agents.AGENT_LABELS["business_analytics"],
            "inventory_intelligence": agents.AGENT_LABELS["inventory_intelligence"],
            "orchestration": "langgraph",
        },
    }
    if database_exists():
        payload["tables"] = table_counts()
        payload["freshness"] = data_freshness()
        payload["latest_business_date"] = latest_business_date().isoformat()
        payload["ingestion"] = ingestion_summary()
        payload["data_quality"] = open_data_quality_issues()
        payload["data_sources"] = {
            "loaded_from_extracts": {
                "feeds": ["locations.csv", "pos_daily.csv", "labor_daily.csv",
                          "reservations.csv", "guest_survey.csv"],
                "tables": ["restaurants", "sales_daily", "labor_daily",
                           "reservations_daily", "guest_survey_daily"],
                "note": "Sales, labour, reservations and guest survey figures all "
                        "come from these extracts.",
            },
            "simulated": {
                "tables": ["ingredients", "inventory", "inventory_movements",
                           "suppliers", "supplier_prices", "purchase_orders"],
                "note": "No inventory feed was provided, so this domain is "
                        "simulated. Depletion is driven by the real daily covers "
                        "in sales_daily.",
            },
        }
    else:
        payload["hint"] = ("Run: python backend/load_data.py "
                           "then python backend/seed_data.py")
    return payload


# ---------------------------------------------------------------------------
# Optional: serve the built frontend (npm run build) from the same origin
# ---------------------------------------------------------------------------

DIST = REPO_ROOT / "frontend" / "dist"
if DIST.exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(DIST / "index.html")


def run() -> None:  # pragma: no cover - convenience entry point
    import uvicorn

    uvicorn.run("main:app", host=settings.backend_host, port=settings.backend_port,
                reload=settings.app_env == "development")


if __name__ == "__main__":  # pragma: no cover
    run()
