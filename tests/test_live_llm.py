"""Live-model narration. Skipped unless a model is configured in .env.

The rest of the suite pins narration to the deterministic path, so this is the
one place the real provider is exercised. It asserts the contract that matters:
the model may write the words, but every number in them must already exist in
the query results.
"""
from __future__ import annotations

import pytest

import agents
from config import settings

pytestmark = pytest.mark.skipif(
    not settings.llm_enabled,
    reason="no LLM credentials configured (LLM_PROVIDER/LLM_API_KEY/LLM_MODEL)",
)


@pytest.fixture(autouse=True)
def live_client(monkeypatch):
    """Undo the suite-wide deterministic pin for these tests only."""
    monkeypatch.setattr(agents, "_CLIENT", None)
    monkeypatch.setattr(agents, "_CLIENT_FAILED", False)
    monkeypatch.undo()


def test_live_narration_is_grounded_in_the_query_results():
    reply = agents.ask("What were yesterday's total sales?")
    assert reply["narration_mode"] in {"llm", "deterministic_demo"}
    if reply["narration_mode"] == "deterministic_demo":
        pytest.skip(f"model unavailable: {reply['warnings']}")

    insight_numbers = {m["value"] for m in reply["metrics"] if m["value"] is not None}
    assert insight_numbers
    # The guardrail already ran; a clean pass means no invented figures.
    assert not reply["warnings"] or all(
        "not in the query results" not in w for w in reply["warnings"]
    )
    net_sales = next(m for m in reply["metrics"] if m["metric_id"] == "net_sales")
    assert f"{net_sales['value']:,.0f}".split(",")[0] in reply["answer"].replace(",", "")[:40] \
        or net_sales["display"].replace("$", "") in reply["answer"].replace("$", "")


def test_live_narration_does_not_change_the_numbers():
    """Whatever the model writes, the metrics are the SQL results."""
    live = agents.ask("What were yesterday's total sales?")
    agents.reset_sessions()
    agents._CLIENT, agents._CLIENT_FAILED = None, True   # force deterministic
    deterministic = agents.ask("What were yesterday's total sales?")
    agents._CLIENT_FAILED = False

    live_metrics = {m["metric_id"]: m["value"] for m in live["metrics"]}
    det_metrics = {m["metric_id"]: m["value"] for m in deterministic["metrics"]}
    assert live_metrics == det_metrics
