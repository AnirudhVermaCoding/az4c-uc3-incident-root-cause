from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .domain import Alert, RunbookFacts


TABLE_COLUMNS = {
    "alerts": "alert_id, fired_at, service, metric, value, threshold, severity",
    "dependencies": "service, depends_on",
    "deployments": "deploy_id, service, version, deployed_at, author",
    "config_changes": "change_id, service, key, old_value, new_value, changed_at, changed_by",
    "external_status": "provider, service_affected, start_at, end_at, status",
    "allowed_fixes": "service, fix",
}
ELIGIBLE_PROVIDER_STATUSES = {"degraded", "partial outage", "outage"}


class EvidenceStore:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir.resolve()
        db_path = self.data_dir / "data" / "ops.sqlite"
        if not db_path.is_file():
            db_path = self.data_dir / "ops.sqlite"
        if not db_path.is_file():
            raise FileNotFoundError(f"Ops database not found under {self.data_dir}")
        self._uri = db_path.as_uri() + "?mode=ro"
        self.docs_dir = self.data_dir / "docs"
        if not self.docs_dir.is_dir():
            self.docs_dir = self.data_dir.parent / "docs"

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._uri, uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        return connection

    def _one(self, sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        with closing(self._connect()) as connection:
            row = connection.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            return [dict(row) for row in connection.execute(sql, params).fetchall()]

    def alert(self, alert_id: str) -> Alert:
        row = self._one(
            f"SELECT {TABLE_COLUMNS['alerts']} FROM alerts WHERE alert_id = ?",
            (alert_id,),
        )
        if row is None:
            raise ValueError(f"Unknown alert_id: {alert_id}")
        return Alert.model_validate(row)

    def dependency_closure(self, service: str) -> list[str]:
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", service):
            raise ValueError(f"Invalid service identifier: {service!r}")
        seen: set[str] = set()
        pending = [service]
        with closing(self._connect()) as connection:
            while pending:
                parent = pending.pop()
                for row in connection.execute(
                    "SELECT depends_on FROM dependencies WHERE service = ?", (parent,)
                ):
                    child = row["depends_on"]
                    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", child):
                        raise ValueError("Invalid dependency service identifier")
                    if child not in seen:
                        seen.add(child)
                        pending.append(child)
        return [service, *sorted(seen)]

    def metrics(
        self, services: list[str], start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        if not services:
            return []
        marks = ",".join("?" for _ in services)
        return self._all(
            "SELECT ts, service, error_rate_pct, p95_latency_ms, cpu_pct, mem_pct, rps "
            f"FROM metrics WHERE service IN ({marks}) AND ts >= ? AND ts < ? ORDER BY ts, service",
            (*services, start.strftime("%Y-%m-%dT%H:%M"), end.strftime("%Y-%m-%dT%H:%M")),
        )

    def recent_changes(
        self, services: list[str], start: datetime, end: datetime
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not services:
            return [], []
        marks = ",".join("?" for _ in services)
        deployments = self._all(
            f"SELECT {TABLE_COLUMNS['deployments']} FROM deployments "
            f"WHERE service IN ({marks}) AND deployed_at >= ? AND deployed_at < ? ORDER BY deployed_at",
            (*services, start.strftime("%Y-%m-%dT%H:%M"), end.strftime("%Y-%m-%dT%H:%M")),
        )
        configs = self._all(
            f"SELECT {TABLE_COLUMNS['config_changes']} FROM config_changes "
            f"WHERE service IN ({marks}) AND changed_at >= ? AND changed_at < ? ORDER BY changed_at",
            (*services, start.strftime("%Y-%m-%dT%H:%M"), end.strftime("%Y-%m-%dT%H:%M")),
        )
        return deployments, configs

    def provider_overlaps(
        self, services: list[str], start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        if not services:
            return []
        marks = ",".join("?" for _ in services)
        rows = self._all(
            f"SELECT {TABLE_COLUMNS['external_status']} FROM external_status "
            f"WHERE service_affected IN ({marks}) AND start_at < ? AND end_at > ? "
            "ORDER BY start_at",
            (*services, end.strftime("%Y-%m-%dT%H:%M"), start.strftime("%Y-%m-%dT%H:%M")),
        )
        return [
            row for row in rows
            if row["status"].strip().lower() in ELIGIBLE_PROVIDER_STATUSES
        ]

    def allowed_fixes(self, service: str) -> list[dict[str, Any]]:
        return self._all(
            f"SELECT {TABLE_COLUMNS['allowed_fixes']} FROM allowed_fixes WHERE service = ? ORDER BY fix",
            (service,),
        )

    def runbook_facts(self, service: str) -> RunbookFacts:
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", service):
            raise ValueError("Invalid service identifier for runbook lookup")
        path = self.docs_dir / "runbooks" / f"{service}.md"
        if not path.is_file():
            raise FileNotFoundError(f"Runbook not found for service {service}")
        text = path.read_text(encoding="utf-8")
        match = re.search(r"p95 latency around ([0-9.]+) ms", text, re.IGNORECASE)
        if not match:
            raise ValueError(f"Runbook has no typed normal p95 value: {service}")
        fixes = [item["fix"] for item in self.allowed_fixes(service)]
        return RunbookFacts(
            service=service,
            normal_p95_ms=float(match.group(1)),
            allowed_fixes=fixes,
            citation=f"RUNBOOK:{service}",
        )

    def change_document_facts(self, change_id: str) -> dict[str, str] | None:
        if not re.fullmatch(r"CHG-\d{4}", change_id):
            raise ValueError("Invalid change identifier for document lookup")
        path = self.docs_dir / "change_notes" / f"{change_id}.md"
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
        heading = re.search(
            r"\*\*Service:\*\*\s*([^·]+)·\s*\*\*Setting:\*\*\s*`([^`]+)`\s*"
            r"from\s*`([^`]+)`\s*to\s*`([^`]+)`",
            text,
        )
        if not heading:
            return None
        return {
            "service": heading.group(1).strip(),
            "key": heading.group(2).strip(),
            "old_value": heading.group(3).strip(),
            "new_value": heading.group(4).strip(),
        }


def parse_time(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid event timestamp: {value!r}") from exc
    if result.tzinfo is not None:
        raise ValueError("Dataset timestamps must be timezone-naive local times")
    return result


def prior_hour(alert: Alert) -> tuple[datetime, datetime]:
    end = parse_time(alert.fired_at)
    return end - timedelta(minutes=60), end
