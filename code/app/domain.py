from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


Decision = Literal["rollback", "revert_config", "restart", "scale_up", "escalate"]
Reason = Literal[
    "DEPLOY_REGRESSION",
    "CONFIG_CHANGE",
    "MEMORY_LEAK",
    "LOAD_SATURATION",
    "EXTERNAL_PROVIDER",
    "INSUFFICIENT_EVIDENCE",
]


class Alert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    fired_at: str
    service: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    metric: str = Field(pattern=r"^(error_rate_pct|p95_latency_ms|cpu_pct|mem_pct)$")
    value: float
    threshold: float
    severity: str = Field(pattern=r"^P[1-3]$")


class IncidentResult(BaseModel):
    model_config = ConfigDict(extra="allow")

    case_id: str
    decision: Decision
    reason_code: Reason
    amount: None = None
    citations: list[str] = Field(default_factory=list)
    needs_human: bool
    trace_id: str
    root_cause_service: str | None = None
    root_cause_ref: str | None = None
    fix_target: str | None = None
    timeline: list[dict[str, Any]] = Field(default_factory=list)
    other_reasons: list[str] = Field(default_factory=list)


class RunbookFacts(BaseModel):
    service: str
    normal_p95_ms: float
    allowed_fixes: list[str]
    citation: str


class RouteReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routes: list[Literal["telemetry", "provider", "changes", "resources"]]


class ToolChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tools: list[str]


class SpecialistAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finding: str = Field(min_length=1, max_length=40)
    evidence_count: int = Field(ge=0)
    requires_followup: bool


class ReviewReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["accept", "rework"]
    focus: list[Literal["telemetry", "provider", "changes", "resources"]] = []
