from __future__ import annotations

from typing import Any


class ExplicitOfflineModel:
    """Test-only model double; production code never selects this implicitly."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def complete(
        self, operation: str, system: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        self.calls.append((operation, payload))
        if operation == "orchestrator.route":
            return {"routes": payload["available_specialists"]}
        if operation.startswith("specialist.") and operation.endswith(".select_tools"):
            return {"tools": payload["available_tools"]}
        if operation in {"orchestrator.review", "orchestrator.fresh_review"}:
            return {"action": "accept", "focus": []}
        raise AssertionError(f"Unexpected offline model operation: {operation}")
