"""Shared response contract for both agents, plus the API request/response models.

Both agents return the same `Insight` envelope. That is what makes the answers
auditable: every number carries its certified definition, the SQL that produced
it, the period and restaurant scope it covers, and the as-of date of the data.
A value that cannot produce that evidence does not get rendered.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

ValueKind = Literal["observed", "calculated", "forecast", "recommendation"]


@dataclass
class Metric:
    """One certified number with everything needed to defend it."""

    metric_id: str
    name: str
    definition: str
    value: float | int | None
    unit: str
    display: str
    kind: ValueKind = "observed"
    comparison_value: float | None = None
    comparison_label: str | None = None
    delta_pct: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Evidence:
    """The inspectable query behind a number."""

    sql: str
    parameters: dict[str, Any]
    row_count: int
    duration_ms: float
    source_tables: list[str] = field(default_factory=list)
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Chart:
    chart_type: Literal["line", "bar", "grouped_bar", "area", "pie", "table"]
    title: str
    x_key: str
    y_keys: list[str]
    data: list[dict[str, Any]]
    unit: str = ""
    series_labels: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Table:
    title: str
    columns: list[str]
    rows: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Insight:
    """What an agent tool returns before narration."""

    headline: str
    metrics: list[Metric] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    charts: list[Chart] = field(default_factory=list)
    tables: list[Table] = field(default_factory=list)
    period: dict[str, Any] = field(default_factory=dict)
    scope: dict[str, Any] = field(default_factory=dict)
    assumptions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    requires_human_approval: bool = False

    def metric(self, metric_id: str) -> Metric | None:
        return next((m for m in self.metrics if m.metric_id == metric_id), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "headline": self.headline,
            "metrics": [m.to_dict() for m in self.metrics],
            "evidence": [e.to_dict() for e in self.evidence],
            "charts": [c.to_dict() for c in self.charts],
            "tables": [t.to_dict() for t in self.tables],
            "period": self.period,
            "scope": self.scope,
            "assumptions": self.assumptions,
            "warnings": self.warnings,
            "requires_human_approval": self.requires_human_approval,
        }


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    session_id: str | None = None


class ChatResponse(BaseModel):
    session_id: str
    question: str
    agent: str
    agent_label: str
    answer: str
    narration_mode: Literal["llm", "deterministic_demo"]
    metrics: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    charts: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    period: dict[str, Any] = {}
    scope: dict[str, Any] = {}
    assumptions: list[str] = []
    warnings: list[str] = []
    requires_human_approval: bool = False
    routing: dict[str, Any] = {}
    freshness: dict[str, Any] = {}
    data_banner: str = ""
    latency_ms: float = 0.0


__all__ = [
    "Chart", "ChatRequest", "ChatResponse", "Evidence", "Insight", "Metric",
    "Table", "ValueKind",
]
