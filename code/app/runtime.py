"""Run lifecycle: diagnose -> validate -> (await approval) -> finalize through an outbox.

Finalize order: one DB transaction stores status, result and outbox events; an idempotent replay appends
them to mock_system/*.jsonl (de-duplicated by event_id); then the result JSON is written atomically.
Startup only replays undelivered outbox rows.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from . import policy
from .agents import IncidentDesk
from .data import DataPack
from .domain import Case, IncidentResult
from .llm import LLM, Budget

CODE_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = CODE_DIR.parent
REMEDIATIONS = {"rollback", "revert_config", "restart", "scale_up"}
REASON_FOR = {"rollback": {"DEPLOY_REGRESSION"}, "revert_config": {"CONFIG_CHANGE"}, "restart": {"MEMORY_LEAK"},
              "scale_up": {"LOAD_SATURATION"}, "escalate": {"EXTERNAL_PROVIDER", "INSUFFICIENT_EVIDENCE"}}


class InputError(ValueError):
    """Bad case, unknown alert/run, or a refused approval: CLI exit code 2."""


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def sha(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Tracer:
    """Appends one JSON line per event to out/traces/<trace_id>.jsonl. Never prompts, keys or reasoning."""

    def __init__(self, path: Path, run_id: str):
        self.path, self.run_id = path, run_id
        path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, event: dict[str, Any]) -> None:
        line = {"ts": now(), "trace_id": self.run_id, "run_id": self.run_id, **event}
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(line, default=str) + "\n")


def validate_result(result: dict[str, Any], schema: dict[str, Any]) -> None:
    """Official Draft 2020-12 schema plus the cross-field invariants of the policy."""
    errors = sorted(Draft202012Validator(schema).iter_errors(result), key=lambda e: list(e.path))
    if errors:
        raise ValueError(f"result fails schema: {errors[0].message}")
    r = IncidentResult.model_validate(result)
    problems = []
    if r.reason_code not in REASON_FOR[r.decision]:
        problems.append(f"{r.decision} cannot carry {r.reason_code} (IP10)")
    if r.needs_human != (r.decision in policy.NEEDS_HUMAN):
        problems.append("needs_human must be true exactly for rollback, revert_config and restart (IP11)")
    if r.decision == "escalate" and r.fix_target is not None:
        problems.append("an escalation has no fix_target")
    if r.decision in ("rollback", "revert_config") and (not r.root_cause_ref or r.fix_target != r.root_cause_ref):
        problems.append("rollback/revert_config must target the recorded change id")
    if r.decision in ("restart", "scale_up") and (not r.root_cause_service or r.fix_target != r.root_cause_service):
        problems.append("restart/scale_up must target the root-cause service")
    if r.reason_code == "INSUFFICIENT_EVIDENCE" and r.root_cause_ref is not None:
        problems.append("INSUFFICIENT_EVIDENCE has no root_cause_ref")
    if r.root_cause_ref and r.root_cause_ref not in r.citations:
        problems.append("root_cause_ref must be cited")
    if [e["at"] for e in r.timeline] != sorted(e["at"] for e in r.timeline):
        problems.append("timeline is not in time order")
    if problems:
        raise ValueError("result invariants: " + "; ".join(problems))


class Runtime:
    def __init__(self, data_dir: Path, out_dir: Path = CODE_DIR / "out", mock_dir: Path = REPO_DIR / "mock_system",
                 llm_factory: Callable[[Callable, Budget], Any] | None = None,
                 echo: Callable[[str], None] | None = None):
        self.pack = DataPack(data_dir)
        self.out_dir, self.mock_dir = out_dir, mock_dir
        schema_path = self.pack.root / "schema" / "result.schema.json"
        if not schema_path.is_file():
            schema_path = REPO_DIR / "schema" / "result.schema.json"
        self.schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.llm_factory = llm_factory or (lambda log, budget: LLM(log, budget))
        self.echo = echo or (lambda text: print(text, file=sys.stderr))
        out_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = out_dir / "workflow.sqlite"
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, case_id TEXT, status TEXT NOT NULL,
                    out_path TEXT, case_json TEXT, proposal TEXT, proposal_hash TEXT, fingerprint TEXT,
                    result TEXT, approval TEXT, created_at TEXT, updated_at TEXT);
                CREATE TABLE IF NOT EXISTS outbox (event_id TEXT PRIMARY KEY, run_id TEXT, file TEXT,
                    line TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0);""")
        self.replay_outbox()
        self.last_budget: Budget | None = None

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return closing(db)  # type: ignore[return-value]

    # ---------------- diagnosis ----------------
    def diagnose(self, case: dict[str, Any], run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            parsed = Case.model_validate(case)
            alert = self.pack.alert(parsed.alert_id)
        except (ValueError, LookupError) as exc:
            raise InputError(str(exc)) from exc
        log = Tracer(self.out_dir / "traces" / f"{run_id}.jsonl", run_id)
        budget = Budget()
        self.last_budget = budget
        llm = self.llm_factory(log, budget)            # raises ConfigError before any work if unconfigured
        log({"kind": "run_start", "case_id": parsed.case_id, "alert_id": alert.alert_id,
             "models": {k: f"{v.provider}:{v.model}" for k, v in getattr(llm, "models", {}).items()}})
        try:
            facts = policy.gather_facts(self.pack, alert)
            state = IncidentDesk(self.pack, alert, facts, llm, log).run()
        finally:
            close = getattr(llm, "close", None)
            if close:
                close()
        decision = state["proposal"]
        result = policy.build_result(parsed.case_id, run_id, facts, decision)
        validate_result(result, self.schema)
        team = sorted(state.get("findings", {}))
        info = {"facts": facts, "plan": state.get("plan"), "team": team, "dispatched": state.get("dispatched", []),
                "unverified": state.get("unverified", {}), "findings": state.get("findings", {}),
                "budget": {"model_calls": budget.calls, "tool_calls": budget.tool_calls, "tokens": budget.tokens,
                           "rate_limited": budget.rate_limited}}
        log({"kind": "run_end", "result": {k: result[k] for k in
                                           ("decision", "reason_code", "root_cause_service", "root_cause_ref",
                                            "fix_target", "needs_human")}, **info["budget"]})
        self._summary(alert.alert_id, info, result)
        return result, info

    def _summary(self, alert_id: str, info: dict, result: dict) -> None:
        plan = info.get("plan") or {}
        lines = [f"[plan] {alert_id}: dispatch " + ", ".join(i["specialist"] for i in plan.get("dispatch", []))
                 + f" | ran: {', '.join(info['dispatched']) or 'none (IP2 stop)'}"]
        for name, problems in info["unverified"].items():
            lines.append(f"[evidence] {name}: UNVERIFIED - {problems[0]}")
        for name, finding in info["findings"].items():
            lines.append(f"[evidence] {name}: {json.dumps(finding, separators=(',', ':'))[:220]}")
        lines.append(f"[decision] {result['decision']} {result['reason_code']} root={result['root_cause_service']}/"
                     f"{result['root_cause_ref']} target={result['fix_target']} needs_human={result['needs_human']}"
                     f" | model calls {info['budget']['model_calls']}, tokens {info['budget']['tokens']}, "
                     f"429s {info['budget']['rate_limited']}")
        self.echo("\n".join(lines))

    # ---------------- run ----------------
    def run(self, case: dict[str, Any], out_path: Path, mode: str = "plain") -> dict[str, Any]:
        """mode: plain (save now), auto (auto-approve), await (pause needs_human runs for approval)."""
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        out_path = Path(out_path).resolve()
        with self._db() as db:
            db.execute("INSERT INTO runs (run_id, case_id, status, out_path, case_json, created_at, updated_at) "
                       "VALUES (?,?,?,?,?,?,?)", (run_id, str(case.get("case_id")), "running", str(out_path),
                                                  canonical(case), now(), now()))
        try:
            result, info = self.diagnose(case, run_id)
        except BaseException:
            with self._db() as db:
                db.execute("UPDATE runs SET status='failed', updated_at=? WHERE run_id=?", (now(), run_id))
            raise
        needs = result["needs_human"]
        if mode == "await" and needs:
            proposal = {"result": result, "plan": info["plan"], "team": info["team"],
                        "findings": info["findings"], "allowlist_note": self._note(result)}
            with self._db() as db:
                db.execute("UPDATE runs SET status='pending', proposal=?, proposal_hash=?, fingerprint=?, "
                           "updated_at=? WHERE run_id=?", (canonical(proposal), sha(proposal),
                                                           policy.fingerprint(info["facts"]), now(), run_id))
            self.echo(f"[approval] {result['decision']} of {result['fix_target']} awaits review. Approve with:\n"
                      f"  python -m app approve {run_id} --action approve|reject\n"
                      f"  or open the approval screen: python -m app dashboard")
            return {"run_id": run_id, "status": "pending", "needs_human": True, "out": None, **info["budget"]}
        status = ("auto_approved" if mode == "auto" else "not_collected") if needs else "not_required"
        approval = {"required": needs, "status": status}
        self._finalize(run_id, result, out_path, approval, info["facts"])
        return {"run_id": run_id, "status": "finalized", "approval": status, "out": str(out_path), **info["budget"]}

    def _note(self, result: dict) -> str | None:
        target = result["root_cause_service"]
        return self.pack.allowlist_note(target, result["decision"]) if target and result["decision"] in REMEDIATIONS \
            else None

    # ---------------- approval ----------------
    def approve(self, run_id: str, action: str, by: str = "cli", reviewer: str | None = None,
                comment: str | None = None, proposal_hash: str | None = None) -> dict[str, Any]:
        if action == "change":
            raise InputError("change: Part B feature, not in this build")
        if action not in ("approve", "reject"):
            raise InputError("action must be approve or reject")
        with self._db() as db:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise InputError(f"unknown run {run_id}")
            claimed = db.execute("UPDATE runs SET status='approving', updated_at=? WHERE run_id=? AND status='pending'",
                                 (now(), run_id)).rowcount
        if not claimed:
            if row["status"] == "finalized" and action == "approve" and row["result"]:
                atomic_write(Path(row["out_path"]), json.dumps(json.loads(row["result"]), indent=2) + "\n")
                raise InputError(f"run {run_id} is already finalized; its result was re-emitted, no new events")
            raise InputError(f"run {run_id} is {row['status']}, not pending")
        try:
            proposal = json.loads(row["proposal"])
            if proposal_hash and proposal_hash != row["proposal_hash"]:
                raise InputError("the proposal changed since it was displayed; reload and review again")
            record = {"required": True, "status": "approved" if action == "approve" else "rejected", "by": by,
                      "at": now(), **({"reviewer": reviewer[:80]} if reviewer else {}),
                      **({"comment": comment[:500]} if comment else {})}
            if action == "reject":
                with self._db() as db:
                    db.execute("UPDATE runs SET status='rejected', approval=?, updated_at=? WHERE run_id=?",
                               (canonical(record), now(), run_id))
                return {"run_id": run_id, "status": "rejected", "written": []}
            result = proposal["result"]
            facts = policy.gather_facts(self.pack, self.pack.alert(self._alert_id(result)))
            if policy.fingerprint(facts) != row["fingerprint"]:
                raise InputError("the evidence changed since the proposal was made; re-run the case")
            validate_result(result, self.schema)
            self._finalize(run_id, result, Path(row["out_path"]), record, facts)
            return {"run_id": run_id, "status": "approved", "out": row["out_path"]}
        except BaseException:
            with self._db() as db:
                db.execute("UPDATE runs SET status='pending', updated_at=? WHERE run_id=? AND status='approving'",
                           (now(), run_id))
            raise

    @staticmethod
    def _alert_id(result: dict) -> str:
        return next(e["ref"] for e in result["timeline"] if e["type"] == "alert")

    def pending(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT run_id, case_id, proposal, proposal_hash, created_at FROM runs "
                              "WHERE status='pending' ORDER BY created_at, rowid").fetchall()
        return [{"run_id": r["run_id"], "case_id": r["case_id"], "created_at": r["created_at"],
                 "proposal_hash": r["proposal_hash"], "proposal": json.loads(r["proposal"])} for r in rows]

    def recent(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT run_id, case_id, status, result, proposal, approval, updated_at FROM runs WHERE "
                              "status IN ('finalized','rejected') ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            # a rejected run has no result; show the proposal it rejected
            result = json.loads(r["result"]) if r["result"] else \
                json.loads(r["proposal"])["result"] if r["proposal"] else {}
            out.append({"run_id": r["run_id"], "case_id": r["case_id"], "status": r["status"],
                        "updated_at": r["updated_at"], "approval": json.loads(r["approval"] or "{}"),
                        **{k: result.get(k) for k in ("decision", "reason_code", "fix_target")}, "result": result})
        return out

    # ---------------- finalize + outbox ----------------
    def _events(self, run_id: str, result: dict, approval: dict, facts: dict) -> list[tuple[str, str, dict]]:
        alert = facts["alert"]
        ticket_id = f"INC-{run_id[4:]}"
        vendor = None
        if result["reason_code"] == "EXTERNAL_PROVIDER" and facts["providers"]:
            p = facts["providers"][0]
            vendor = {"provider": p["provider"], "window": f"{p['start_at']}..{p['end_at']}", "status": p["status"],
                      "sent": False}
        if vendor:
            assignment = "vendor"
        elif facts["coverage"] < policy.MIN_USABLE:
            assignment = f"service team ({alert['service']}): restore monitoring"
        else:
            assignment = "on-call"
        summary = (f"{alert['alert_id']} {alert['service']} {alert['metric']}={alert['value']}: {result['decision']} "
                   f"{result['reason_code']}" + (f" -> {result['fix_target']}" if result["fix_target"] else ""))
        ticket = {"event_id": f"{run_id}:ticket", "ticket_id": ticket_id, "trace_id": run_id, "run_id": run_id,
                  "case_id": result["case_id"], "alert_id": alert["alert_id"], "service": alert["service"],
                  "severity": alert["severity"], "opened_at": alert["fired_at"], "decision": result["decision"],
                  "reason_code": result["reason_code"], "root_cause_service": result["root_cause_service"],
                  "root_cause_ref": result["root_cause_ref"], "fix_target": result["fix_target"],
                  "policy": result.get("policy", []), "citations": result["citations"], "approval": approval,
                  "assignment": assignment, "vendor_follow_up": vendor, "summary": summary}
        events = [("itsm_incidents.jsonl", ticket["event_id"], ticket)]
        action = None
        if result["decision"] in REMEDIATIONS:
            extra = result.get("action", {})
            action = {"kind": "remediation", "action": result["decision"],
                      "target": {"service": result["root_cause_service"], "ref": result["root_cause_ref"],
                                 "setting": extra.get("setting"), "restore_value": extra.get("restore_value")},
                      "allowlist_note": self._note(result)}
        elif vendor:
            action = {"kind": "administrative", "action": "vendor_escalation",
                      "target": {"service": result["root_cause_service"], "ref": vendor["provider"],
                                 "setting": None, "restore_value": None}, "allowlist_note": None}
        if action:
            events.append(("ops_actions.jsonl", f"{run_id}:action",
                           {"event_id": f"{run_id}:action", "action_id": f"ACT-{run_id[4:]}", "ticket_id": ticket_id,
                            "trace_id": run_id, **action, "approval": approval, "recorded_at": now(),
                            "executed": False}))
        return events

    def _finalize(self, run_id: str, result: dict, out_path: Path, approval: dict, facts: dict) -> None:
        result = {**result, "approval": approval}
        events = self._events(run_id, result, approval, facts)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE runs SET status='finalized', result=?, approval=?, updated_at=? WHERE run_id=?",
                       (canonical(result), canonical(approval), now(), run_id))
            for file, event_id, line in events:
                db.execute("INSERT OR IGNORE INTO outbox (event_id, run_id, file, line) VALUES (?,?,?,?)",
                           (event_id, run_id, file, json.dumps(line, default=str)))
            db.execute("COMMIT")
        self.replay_outbox()
        atomic_write(out_path, json.dumps(result, indent=2) + "\n")

    def replay_outbox(self) -> int:
        with self._db() as db:
            rows = db.execute("SELECT event_id, file, line FROM outbox WHERE delivered=0 ORDER BY rowid").fetchall()
        for row in rows:
            path = self.mock_dir / row["file"]
            path.parent.mkdir(parents=True, exist_ok=True)
            present = path.read_text(encoding="utf-8") if path.exists() else ""
            if f'"event_id": "{row["event_id"]}"' not in present:
                with path.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(row["line"] + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            with self._db() as db:
                db.execute("UPDATE outbox SET delivered=1 WHERE event_id=?", (row["event_id"],))
        return len(rows)
