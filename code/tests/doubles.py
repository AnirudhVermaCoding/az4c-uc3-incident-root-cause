"""Explicit, labelled test doubles. Nothing here is reachable from `python -m app`."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from app import policy
from app.data import DataPack
from app.llm import Budget

REPO = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class FakeSpec:
    provider: str = "test-double"
    model: str = "scripted"


def payload(messages: list[dict]) -> dict:
    for m in messages:
        if m["role"] == "user":
            try:
                return json.loads(m["content"])
            except ValueError:
                continue
    return {}


class ScriptedLLM:
    """Stands in for app.llm.LLM. `responder(node, messages, tools) -> message dict` scripts each reply."""

    def __init__(self, log: Callable, budget: Budget, responder: Callable):
        self.log, self.budget, self.responder = log, budget, responder
        self.models = {r: FakeSpec() for r in ("orchestrator", "specialist", "fallback")}
        self.prompts: list[str] = []
        self.nodes: list[str] = []

    def chat(self, role, node, messages, *, tools=None, json_mode=True, max_tokens=1500):
        self.budget.charge_call()
        self.prompts.append(json.dumps(messages))
        self.nodes.append(node)
        self.log({"kind": "model_call", "node": node, "provider": "test-double", "model": "scripted",
                  "attempt": 1, "status": "ok", "latency_ms": 0, "usage": {"total_tokens": 0}})
        return self.responder(node, messages, tools)

    def close(self):
        pass


def reply(obj: Any) -> dict:
    return {"role": "assistant", "content": obj if isinstance(obj, str) else json.dumps(obj)}


def perfect_finding(name: str, facts: dict) -> dict:
    if name == "telemetry":
        signals, onsets = [], {}
        for svc, ep in facts["episodes"].items():
            if ep["onset"]:
                onsets[svc] = ep["onset"]
            for sig, start in ep["signals"].items():
                signals.append({"service": svc, "signal": sig, "onset": start, "left_censored": ep["left_censored"]})
        first = min(onsets, key=lambda s: (onsets[s], s)) if onsets else None
        return {"coverage": facts["coverage"], "active_signals": signals, "first_failing": first}
    if name == "provider":
        return {"overlapping": sorted({r["provider"] for r in facts["providers"]}),
                "ignored": sorted({r["provider"] for r in facts["providers_ignored"]}),
                "service_affected": facts["providers"][0]["service_affected"] if facts["providers"] else None,
                "verdict": "provider_incident" if facts["providers"] else "none"}
    if name == "change":
        res = facts["resolution"]
        c = res.get("change")
        return {"supported": [x["ref"] for x in facts["supported"]],
                "rejected": [{"ref": r["ref"], "rule": r["rule"], "why": "timing"} for r in facts["rejected"]],
                "target": {"service": c["service"] if c else None, "ref": c["ref"] if c else None,
                           "path": facts["paths"].get(c["service"], []) if c else []}}
    return {"memory_leak": [s for s, m in facts["memory"].items() if m["leak"]], "load": facts["load"]["load"],
            "scale_allowed": "scale_up" in facts["allowed"][facts["alert"]["service"]]}


class Oracle:
    """A responder that answers like a perfect model (from the deterministic facts). Override hooks to inject faults."""

    def __init__(self, pack: DataPack):
        self.pack, self._facts = pack, {}

    def facts(self, messages: list[dict]) -> dict:
        alert_id = payload(messages)["alert"]["alert_id"]
        if alert_id not in self._facts:
            self._facts[alert_id] = policy.gather_facts(self.pack, self.pack.alert(alert_id))
        return self._facts[alert_id]

    def plan(self, facts: dict, node: str, messages: list[dict]) -> dict:
        need = policy.required_specialists(facts, {"change": perfect_finding("change", facts)}
                                           if facts["changes"] else {})
        if node == "orchestrator.revise":
            need = payload(messages)["missing_specialists"]
        from app.agents import SPECIALIST_TOOLS
        return {"dispatch": [{"specialist": s, "question": f"check {s}", "tools": list(SPECIALIST_TOOLS[s])}
                             for s in need], "rationale": "scripted plan"}

    def specialist(self, name: str, facts: dict, messages: list[dict], tools) -> dict:
        return reply(perfect_finding(name, facts))

    def decide(self, facts: dict, messages: list[dict]) -> dict:
        d = policy.decide(facts)
        return reply({**{k: d[k] for k in ("decision", "reason_code", "root_cause_service", "root_cause_ref",
                                           "fix_target", "policy", "other_reasons")}, "rationale": "scripted"})

    def __call__(self, node: str, messages: list[dict], tools) -> dict:
        facts = self.facts(messages)
        if node in ("orchestrator.plan", "orchestrator.revise"):
            return reply(self.plan(facts, node, messages))
        if node.startswith("specialist."):
            return self.specialist(node.split(".", 1)[1], facts, messages, tools)
        return self.decide(facts, messages)


def factory(responder: Callable, sink: list | None = None) -> Callable:
    def make(log, budget):
        llm = ScriptedLLM(log, budget, responder)
        if sink is not None:
            sink.append(llm)
        return llm
    return make


class SlowFaultyOracle(Oracle):
    """Oracle with a per-call delay (stands in for provider latency) and injected faults: the first `fail_times`
    calls at node `fail_at` raise sqlite3.OperationalError, and the first call at node `die_at` ends the process
    (os._exit), i.e. a crash right after the previous node finished and was checkpointed. With `fault_dir` the
    counts are kept in a file per alert, so they hold across worker processes and retries."""

    def __init__(self, pack: DataPack, delay_s: float = 0.0, fail_at: str | None = None, fail_times: int = 0,
                 fault_dir: str | None = None, die_at: str | None = None, stuck_at: str | None = None,
                 die_times: int = 1):
        super().__init__(pack)
        self.delay_s, self.fail_at, self.fail_times, self.fault_dir = delay_s, fail_at, fail_times, fault_dir
        self.die_at, self.stuck_at, self.die_times = die_at, stuck_at, die_times
        self.failed: dict[str, int] = {}

    def _bump(self, alert_id: str) -> int:
        if not self.fault_dir:
            self.failed[alert_id] = self.failed.get(alert_id, 0) + 1
            return self.failed[alert_id]
        path = Path(self.fault_dir) / alert_id
        path.parent.mkdir(parents=True, exist_ok=True)
        count = int(path.read_text() or 0) + 1 if path.exists() else 1
        path.write_text(str(count))
        return count

    def __call__(self, node: str, messages: list[dict], tools) -> dict:
        if self.delay_s:
            time.sleep(self.delay_s)
        if node == self.die_at and self._bump(f"die-{payload(messages)['alert']['alert_id']}") <= self.die_times:
            os._exit(137)                                  # like SIGKILL: no cleanup, no exception handlers
        if node == self.stuck_at:                          # like a C call that never returns to Python: the soft
            end = time.monotonic() + 120                   # time limit is swallowed, only the hard limit stops it
            while time.monotonic() < end:
                try:
                    time.sleep(0.5)
                except Exception:
                    pass
        if node == self.fail_at and self._bump(payload(messages)["alert"]["alert_id"]) <= self.fail_times:
            raise sqlite3.OperationalError(f"injected transient fault at {node}")
        return super().__call__(node, messages, tools)


def env_factory() -> Callable:
    """APP_LLM_FACTORY=tests.doubles:env_factory. TEST DOUBLE for the job-queue tests and benchmarks: no provider
    call. FAKE_LLM_DELAY_MS, FAKE_FAULT_NODE, FAKE_FAULT_TIMES, FAKE_DIE_NODE, FAKE_STUCK_NODE and FAKE_FAULT_DIR
    come from the environment."""
    env = os.environ
    return factory(SlowFaultyOracle(DataPack(Path(env.get("DATA_DIR") or REPO)),
                                    delay_s=int(env.get("FAKE_LLM_DELAY_MS") or 0) / 1000,
                                    fail_at=env.get("FAKE_FAULT_NODE") or None,
                                    fail_times=int(env.get("FAKE_FAULT_TIMES") or 0),
                                    fault_dir=env.get("FAKE_FAULT_DIR") or None,
                                    die_at=env.get("FAKE_DIE_NODE") or None,
                                    die_times=int(env.get("FAKE_DIE_TIMES") or 1),
                                    stuck_at=env.get("FAKE_STUCK_NODE") or None))


# ---------------- mini data packs ----------------

FMT = "%Y-%m-%dT%H:%M"
T0 = datetime(2026, 10, 20, 12, 0)


def healthy(ts: datetime, service: str, **override: float) -> dict:
    row = {"ts": ts.strftime(FMT), "service": service, "error_rate_pct": 0.5, "p95_latency_ms": 150,
           "cpu_pct": 40.0, "mem_pct": 50.0, "rps": 100}
    row.update(override)
    return row


def make_pack(root: Path, *, services: list[str], edges: list[tuple[str, str]] = (), metrics: list[dict] = (),
              deployments: list[tuple] = (), configs: list[tuple] = (), providers: list[tuple] = (),
              alerts: list[tuple] = (), fixes: dict[str, list[str]] | None = None) -> DataPack:
    (root / "data").mkdir(parents=True)
    (root / "docs" / "runbooks").mkdir(parents=True)
    (root / "docs" / "change_notes").mkdir(parents=True)
    for svc in services:
        (root / "docs" / "runbooks" / f"{svc}.md").write_text(f"# {svc}\np95 latency around 200 ms.\n")
    con = sqlite3.connect(root / "data" / "ops.sqlite")
    con.executescript("""
        CREATE TABLE services (service TEXT, team TEXT, tier INTEGER, is_synthetic INTEGER);
        CREATE TABLE dependencies (service TEXT, depends_on TEXT, is_synthetic INTEGER);
        CREATE TABLE alerts (alert_id TEXT, fired_at TEXT, service TEXT, metric TEXT, value REAL, threshold REAL,
                             severity TEXT, is_synthetic INTEGER);
        CREATE TABLE metrics (ts TEXT, service TEXT, error_rate_pct REAL, p95_latency_ms INTEGER, cpu_pct REAL,
                              mem_pct REAL, rps INTEGER, is_synthetic INTEGER);
        CREATE TABLE deployments (deploy_id TEXT, service TEXT, version TEXT, deployed_at TEXT, author TEXT,
                                  commit_message TEXT, is_synthetic INTEGER);
        CREATE TABLE config_changes (change_id TEXT, service TEXT, key TEXT, old_value TEXT, new_value TEXT,
                                     changed_at TEXT, changed_by TEXT, is_synthetic INTEGER);
        CREATE TABLE external_status (provider TEXT, service_affected TEXT, start_at TEXT, end_at TEXT, status TEXT,
                                      is_synthetic INTEGER);
        CREATE TABLE allowed_fixes (service TEXT, fix TEXT, notes TEXT, is_synthetic INTEGER);""")
    con.executemany("INSERT INTO services VALUES (?,?,?,1)", [(s, "Team", 1) for s in services])
    con.executemany("INSERT INTO dependencies VALUES (?,?,1)", list(edges))
    con.executemany("INSERT INTO alerts VALUES (?,?,?,?,?,?,?,1)", list(alerts))
    con.executemany("INSERT INTO metrics VALUES (:ts,:service,:error_rate_pct,:p95_latency_ms,:cpu_pct,:mem_pct,:rps,1)",
                    list(metrics))
    con.executemany("INSERT INTO deployments VALUES (?,?,?,?,'dev','msg',1)", list(deployments))
    con.executemany("INSERT INTO config_changes VALUES (?,?,?,?,?,?,'dev',1)", list(configs))
    con.executemany("INSERT INTO external_status VALUES (?,?,?,?,?,1)", list(providers))
    all_fixes = fixes or {s: ["rollback", "revert_config", "restart", "scale_up"] for s in services}
    con.executemany("INSERT INTO allowed_fixes VALUES (?,?,'note',1)",
                    [(s, f) for s, fs in all_fixes.items() for f in fs])
    con.commit()
    con.close()
    return DataPack(root)


def minutes_before(t: datetime, start: int, end: int = 0) -> list[datetime]:
    """Minutes t-start .. t-end-1 (oldest first)."""
    return [t - timedelta(minutes=m) for m in range(start, end, -1)]
