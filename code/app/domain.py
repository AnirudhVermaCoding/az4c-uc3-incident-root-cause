"""Typed records shared by the data layer, policy, agents and runtime."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Decision = Literal["rollback", "revert_config", "restart", "scale_up", "escalate"]
Reason = Literal["DEPLOY_REGRESSION", "CONFIG_CHANGE", "MEMORY_LEAK", "LOAD_SATURATION",
                 "EXTERNAL_PROVIDER", "INSUFFICIENT_EVIDENCE"]
# the reason code each fix goes with (IP4-IP8); escalate goes with EXTERNAL_PROVIDER or INSUFFICIENT_EVIDENCE
FIX_REASON = {"rollback": "DEPLOY_REGRESSION", "revert_config": "CONFIG_CHANGE", "restart": "MEMORY_LEAK",
              "scale_up": "LOAD_SATURATION"}
Specialist = Literal["telemetry", "provider", "change", "resource"]
SERVICE_RE = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
MINUTE_RE = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$"


class Alert(BaseModel):
    model_config = ConfigDict(extra="forbid")
    alert_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    fired_at: str = Field(pattern=MINUTE_RE)
    service: str = Field(pattern=SERVICE_RE)
    metric: Literal["error_rate_pct", "p95_latency_ms", "cpu_pct", "mem_pct"]
    value: float
    threshold: float
    severity: str = Field(pattern=r"^P[1-3]$")


class Case(BaseModel):
    model_config = ConfigDict(extra="ignore")
    case_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,80}$")
    input: dict[str, str]

    @property
    def alert_id(self) -> str:
        value = self.input.get("alert_id")
        if not value:
            raise ValueError("case input has no alert_id")
        return value


class IncidentResult(BaseModel):
    """Result contract: the official schema plus cross-field invariants."""
    model_config = ConfigDict(extra="allow")
    case_id: str
    decision: Decision
    reason_code: Reason
    amount: None = None
    citations: list[str]
    needs_human: bool
    trace_id: str
    root_cause_service: str | None = None
    root_cause_ref: str | None = None
    fix_target: str | None = None
    timeline: list[dict[str, Any]] = Field(default_factory=list)
    other_reasons: list[str] = Field(default_factory=list)


# ---- agent outputs (what each LLM agent must return) ----

class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DispatchItem(Strict):
    specialist: Specialist
    question: str = Field(max_length=300)
    tools: list[str] = Field(default_factory=list, max_length=6)


class Plan(Strict):
    dispatch: list[DispatchItem] = Field(max_length=4)
    rationale: str = Field(max_length=600)


class ActiveSignal(Strict):
    service: str
    signal: Literal["error_rate_pct", "p95_latency_ms"]
    onset: str = Field(pattern=MINUTE_RE)
    left_censored: bool


class TelemetryFinding(Strict):
    coverage: int = Field(ge=0, le=60)
    active_signals: list[ActiveSignal]
    first_failing: str | None = None


class ProviderFinding(Strict):
    overlapping: list[str]
    ignored: list[str] = Field(default_factory=list)
    service_affected: str | None = None
    verdict: Literal["provider_incident", "none"]


class Rejected(Strict):
    ref: str
    rule: str = Field(max_length=10)
    why: str = Field(max_length=200)


class Target(Strict):
    service: str | None = None
    ref: str | None = None
    path: list[str] = Field(default_factory=list)
    kind: Literal["deployment", "config"] | None = None   # filled from the candidate change once verified


class ChangeFinding(Strict):
    supported: list[str]
    rejected: list[Rejected] = Field(default_factory=list)
    target: Target | None = None          # null when no supported change explains the alert


class ResourceFinding(Strict):
    memory_leak: list[str] = Field(default_factory=list, description="services with a leak")
    load: bool
    scale_allowed: bool


class DecisionProposal(Strict):
    decision: Decision
    reason_code: Reason
    root_cause_service: str | None
    root_cause_ref: str | None
    fix_target: str | None
    policy: list[str] = Field(max_length=8)
    other_reasons: list[str] = Field(default_factory=list)
    rationale: str = Field(max_length=600)

    @model_validator(mode="after")
    def _fields_agree(self) -> DecisionProposal:
        """The decision, reason code and fix target must describe one action (IP10-IP11)."""
        d, problems = self.decision, []
        if d in FIX_REASON and self.reason_code != FIX_REASON[d]:
            problems.append(f"decision {d} goes with reason_code {FIX_REASON[d]}, not {self.reason_code}")
        if d == "escalate" and self.reason_code not in ("EXTERNAL_PROVIDER", "INSUFFICIENT_EVIDENCE"):
            problems.append(f"decision escalate goes with EXTERNAL_PROVIDER or INSUFFICIENT_EVIDENCE, "
                            f"not {self.reason_code}")
        if d == "escalate" and self.fix_target is not None:
            problems.append("an escalation has fix_target null")
        if d in ("rollback", "revert_config") and (not self.fix_target or self.fix_target != self.root_cause_ref):
            problems.append(f"{d} needs fix_target = root_cause_ref = the change id")
        if d in ("restart", "scale_up") and (not self.fix_target or self.fix_target != self.root_cause_service):
            problems.append(f"{d} needs fix_target = root_cause_service")
        if problems:
            raise ValueError("; ".join(problems))
        return self


FINDING_MODELS: dict[str, type[Strict]] = {
    "telemetry": TelemetryFinding, "provider": ProviderFinding,
    "change": ChangeFinding, "resource": ResourceFinding,
}
