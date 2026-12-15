"""Read-only access to the data pack. Every query is parameterised; nothing here writes.

Free text that people wrote (commit messages, change-note bodies, allowlist notes, runbook prose)
is never returned to the agent layer: only typed fields are (IP12).
"""
from __future__ import annotations

import re
import sqlite3
from collections import deque
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .domain import Alert

FMT = "%Y-%m-%dT%H:%M"
SERVICE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def parse_minute(value: str) -> datetime:
    result = datetime.strptime(value, FMT)
    return result


def fmt(value: datetime) -> str:
    return value.strftime(FMT)


class DataPack:
    def __init__(self, data_dir: Path):
        root = Path(data_dir).resolve()
        db = root / "data" / "ops.sqlite"
        if not db.is_file() and (root / "ops.sqlite").is_file():   # DATA_DIR may point at data/
            db, root = root / "ops.sqlite", root.parent
        if not db.is_file():
            raise FileNotFoundError(f"data/ops.sqlite not found under DATA_DIR={root}")
        self.root = root
        self.docs = root / "docs"
        self._uri = db.as_uri() + "?mode=ro"
        self.services = [r["service"] for r in self._all("SELECT service FROM services ORDER BY service")]
        self.edges = [(r["service"], r["depends_on"]) for r in
                      self._all("SELECT service, depends_on FROM dependencies ORDER BY service, depends_on")]

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self._uri, uri=True, timeout=5)) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only = ON")
            return [dict(r) for r in con.execute(sql, params).fetchall()]

    def check_service(self, service: str) -> str:
        if service not in self.services:
            raise ValueError(f"unknown service {service!r}")
        return service

    def alert(self, alert_id: str) -> Alert:
        rows = self._all("SELECT alert_id, fired_at, service, metric, value, threshold, severity "
                         "FROM alerts WHERE alert_id = ?", (alert_id,))
        if not rows:
            raise LookupError(f"unknown alert_id {alert_id!r}")
        return Alert.model_validate(rows[0])

    def closure(self, service: str) -> list[str]:
        """The service plus everything it depends on, directly or not. Cycle-safe BFS, no duplicates."""
        self.check_service(service)
        seen, queue, order = {service}, deque([service]), [service]
        while queue:
            node = queue.popleft()
            for parent, child in self.edges:
                if parent == node and child not in seen:
                    seen.add(child)
                    order.append(child)
                    queue.append(child)
        return order

    def path(self, source: str, target: str) -> list[str]:
        """Shortest dependency path source -> ... -> target (empty if none)."""
        prev: dict[str, str | None] = {source: None}
        queue = deque([source])
        while queue:
            node = queue.popleft()
            if node == target:
                out = []
                while node is not None:
                    out.append(node)
                    node = prev[node]
                return out[::-1]
            for parent, child in self.edges:
                if parent == node and child not in prev:
                    prev[child] = node
                    queue.append(child)
        return []

    def metrics(self, services: list[str], start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Rows with start <= ts < end. Bad values are kept here and judged by policy.usable_rows."""
        if not services:
            return []
        marks = ",".join("?" * len(services))
        return self._all(
            "SELECT ts, service, error_rate_pct, p95_latency_ms, cpu_pct, mem_pct, rps FROM metrics "
            f"WHERE service IN ({marks}) AND ts >= ? AND ts < ? ORDER BY ts, service",
            (*services, fmt(start), fmt(end)))

    def changes(self, services: list[str], start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Deployments and config changes with start <= time < end. commit_message is never selected."""
        if not services:
            return []
        marks = ",".join("?" * len(services))
        deps = self._all("SELECT deploy_id, service, version, deployed_at FROM deployments "
                         f"WHERE service IN ({marks}) AND deployed_at >= ? AND deployed_at < ?",
                         (*services, fmt(start), fmt(end)))
        cfgs = self._all("SELECT change_id, service, key, old_value, new_value, changed_at FROM config_changes "
                         f"WHERE service IN ({marks}) AND changed_at >= ? AND changed_at < ?",
                         (*services, fmt(start), fmt(end)))
        out = [{"ref": d["deploy_id"], "kind": "deployment", "service": d["service"], "at": d["deployed_at"],
                "version": d["version"]} for d in deps]
        out += [{"ref": c["change_id"], "kind": "config", "service": c["service"], "at": c["changed_at"],
                 "key": c["key"], "old_value": c["old_value"], "new_value": c["new_value"]} for c in cfgs]
        return sorted(out, key=lambda c: (c["at"], c["ref"]))

    def provider_rows(self, services: list[str], start: datetime, end: datetime) -> list[dict[str, Any]]:
        """External status rows with start_at < end and end_at > start (half-open overlap), any status."""
        if not services:
            return []
        marks = ",".join("?" * len(services))
        return self._all("SELECT provider, service_affected, start_at, end_at, status FROM external_status "
                         f"WHERE service_affected IN ({marks}) AND start_at < ? AND end_at > ? ORDER BY start_at",
                         (*services, fmt(end), fmt(start)))

    def allowed_fixes(self, service: str) -> list[str]:
        return [r["fix"] for r in self._all("SELECT fix FROM allowed_fixes WHERE service = ? ORDER BY fix",
                                            (self.check_service(service),))]

    def allowlist_note(self, service: str, fix: str) -> str | None:
        """Prose note for the mock ops record only; never sent to a model."""
        rows = self._all("SELECT notes FROM allowed_fixes WHERE service = ? AND fix = ?", (service, fix))
        return rows[0]["notes"] if rows else None

    def normal_p95(self, service: str) -> float:
        text = (self.docs / "runbooks" / f"{self.check_service(service)}.md").read_text(encoding="utf-8")
        match = re.search(r"p95 latency around ([0-9.]+) ms", text, re.IGNORECASE)
        if not match:
            raise ValueError(f"runbook for {service} states no normal p95 latency")
        return float(match.group(1))

    def change_note(self, change_id: str) -> dict[str, str] | None:
        """Only the header fields of a change note; the body is never read into the agent layer."""
        if not re.fullmatch(r"CHG-\d{4}", change_id):
            raise ValueError(f"invalid change id {change_id!r}")
        path = self.docs / "change_notes" / f"{change_id}.md"
        if not path.is_file():
            return None
        header = re.search(r"\*\*Service:\*\*\s*([a-z0-9-]+).*?\*\*Setting:\*\*\s*`([^`]+)`\s*from\s*`([^`]*)`"
                           r"\s*to\s*`([^`]*)`.*?\*\*When:\*\*\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})",
                           path.read_text(encoding="utf-8"))
        if not header:
            return None
        keys = ("service", "key", "old_value", "new_value", "at")
        return {"ref": change_id, **dict(zip(keys, header.groups())), "source": f"DOC:{change_id}"}

    def baseline_metrics(self, service: str, alert_time: datetime) -> list[dict[str, Any]]:
        """Same time of day +-15 min on each of the previous 7 days."""
        rows: list[dict[str, Any]] = []
        for day in range(1, 8):
            centre = alert_time - timedelta(days=day)
            for row in self.metrics([service], centre - timedelta(minutes=15), centre + timedelta(minutes=16)):
                rows.append({**row, "day": day})
        return rows
