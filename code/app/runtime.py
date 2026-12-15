from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import uuid
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict

from jsonschema import Draft202012Validator
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import ValidationError

from .agents import SpecialistAgents
from .data import EvidenceStore
from .domain import IncidentResult, ReviewReply
from .llm import JsonModel, OpenAICompatibleModels
from .policy import diagnose


CODE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = CODE_DIR.parent
MOCK_DIR = REPO_DIR / "mock_system"
_REPLAY_LOCK = threading.Lock()


class RunState(TypedDict, total=False):
    run_id: str
    case: dict[str, Any]
    out_path: str
    auto_approve: bool
    trace: list[dict[str, Any]]
    attempt: int
    feedback: str
    skip_review: bool
    proposal: dict[str, Any]
    evidence_summary: dict[str, Any]
    result: dict[str, Any] | None
    status: str
    approval_action: str
    approval_response: dict[str, Any]
    approval_needs_review: bool


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def proposal_hash(value: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def _lock_file(path: Path):
    class Lock:
        def __enter__(self):
            self.stream = path.open("a+b")
            if os.name == "nt":
                import msvcrt

                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX)
            return self

        def __exit__(self, *_):
            if os.name == "nt":
                import msvcrt

                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
            self.stream.close()

    return Lock()


class IncidentRuntime:
    def __init__(
        self,
        data_dir: Path,
        model: JsonModel | None = None,
        *,
        out_dir: Path | None = None,
        mock_dir: Path | None = None,
    ):
        self.data_dir = data_dir.resolve()
        self.store = EvidenceStore(self.data_dir)
        self.out_dir = (out_dir or CODE_DIR / "out").resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.mock_dir = (mock_dir or MOCK_DIR).resolve()
        self.db_path = self.out_dir / "workflow.sqlite"
        self.connection = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.checkpoint_connection = sqlite3.connect(
            self.db_path, timeout=30, check_same_thread=False
        )
        self.checkpoint_connection.row_factory = sqlite3.Row
        self.saver = SqliteSaver(self.checkpoint_connection)
        self.saver.setup()
        self._create_tables()
        self.model = model
        self.validator = Draft202012Validator(
            json.loads((REPO_DIR / "schema" / "result.schema.json").read_text(encoding="utf-8"))
        )
        self.graph = self._build_graph()
        self._recover_runs()
        self._replay_outbox()

    def close(self) -> None:
        try:
            self.connection.close()
        finally:
            self.checkpoint_connection.close()

    def _create_tables(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS app_runs (
                run_id TEXT PRIMARY KEY,
                case_json TEXT NOT NULL,
                out_path TEXT NOT NULL,
                status TEXT NOT NULL,
                proposal_json TEXT,
                result_json TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                event_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                stream TEXT NOT NULL,
                payload TEXT NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        self.connection.commit()

    def _recover_runs(self) -> None:
        rows = self.connection.execute(
            "SELECT run_id, out_path, status, proposal_json, result_json FROM app_runs "
            "WHERE status IN ('running', 'resuming', 'pending', 'approved', "
            "'auto_approved', 'not_required', 'rejected')"
        ).fetchall()
        for row in rows:
            lock_path = self.out_dir / "runs" / f"{row['run_id']}.resume.lock"
            lock = _lock_file(lock_path) if row["status"] == "resuming" else nullcontext()
            with lock:
                current = self.connection.execute(
                    "SELECT run_id, out_path, status, proposal_json, result_json "
                    "FROM app_runs WHERE run_id = ?",
                    (row["run_id"],),
                ).fetchone()
                if current is not None:
                    self._recover_run(current)

    def _recover_run(self, row: sqlite3.Row) -> None:
        if row["status"] in {"approved", "auto_approved", "not_required"}:
            if row["result_json"]:
                self._persist_result(
                    Path(row["out_path"]), json.loads(row["result_json"])
                )
            return
        if row["status"] == "rejected":
            return
        if row["status"] == "resuming" and row["proposal_json"] is not None:
            snapshot = self.graph.get_state(
                {"configurable": {"thread_id": row["run_id"]}}
            )
            if not snapshot:
                proposal = json.loads(row["proposal_json"])
                self._save_run(row["run_id"], "pending", proposal, None)
                self._persist_private_state(row["run_id"], {
                    "run_id": row["run_id"],
                    "status": "pending",
                    "proposal": proposal,
                    "proposal_hash": proposal_hash(proposal),
                })
                return
        else:
            snapshot = self.graph.get_state(
                {"configurable": {"thread_id": row["run_id"]}}
            )
        values = snapshot.values if snapshot else {}
        interrupted = bool(
            snapshot
            and any(getattr(task, "interrupts", ()) for task in snapshot.tasks)
        )
        if snapshot and not interrupted and "finalize" in snapshot.next:
            snapshot = self.graph.invoke(
                None,
                config={"configurable": {"thread_id": row["run_id"]}},
            )
            values = snapshot
            interrupted = bool(values.get("__interrupt__"))
        elif snapshot:
            values = snapshot.values
        if interrupted and values.get("proposal"):
            proposal = values["proposal"]
            self._save_run(row["run_id"], "pending", proposal, None)
            self._persist_private_state(row["run_id"], {
                "run_id": row["run_id"],
                "status": "pending",
                "proposal": proposal,
                "proposal_hash": proposal_hash(proposal),
                "trace": self._redact_trace(values.get("trace", [])),
            })
        elif values.get("status") in {"approved", "auto_approved", "not_required"} and values.get("result"):
            result = values["result"]
            result["run_id"] = row["run_id"]
            self._save_run(row["run_id"], values["status"], None, result)
            self._persist_result(Path(row["out_path"]), result)
        elif values.get("status") == "rejected":
            self._save_run(row["run_id"], "rejected", None, None)

    def _model_for(self, trace: list[dict[str, Any]]) -> JsonModel:
        if self.model is not None:
            return self.model
        return OpenAICompatibleModels(trace.append)

    def _build_graph(self):
        builder = StateGraph(RunState)

        def analyze(state: RunState) -> dict[str, Any]:
            case = state["case"]
            alert_id = case.get("input", {}).get("alert_id")
            if not isinstance(alert_id, str) or not alert_id:
                raise ValueError("case.input.alert_id must be a non-empty string")
            alert = self.store.alert(alert_id)
            attempt = state.get("attempt", 0)
            trace = list(state.get("trace", []))
            model = self._model_for(trace)
            agents = SpecialistAgents(self.store, model, trace)
            evidence = agents.collect(alert, attempt, state.get("feedback", ""))
            trace.append({
                "kind": "attempt",
                "attempt": attempt,
                "route_complete": True,
            })
            result, _ = diagnose(
                case.get("case_id", "UC3"),
                state["run_id"],
                alert,
                evidence,
                trace,
            )
            errors = sorted(self.validator.iter_errors(result.model_dump()))
            if errors:
                raise ValueError(f"Result failed the official schema: {errors[0].message}")
            summary = {
                "providers": len(evidence["providers"]),
                "deployments": [row["deploy_id"] for row in evidence["deployments"]],
                "config_changes": [row["change_id"] for row in evidence["config_changes"]],
                "valid_prior_hour_minutes": result.model_dump().get("valid_prior_hour_minutes"),
            }
            return {
                "proposal": result.model_dump(),
                "evidence_summary": summary,
                "skip_review": (
                    result.model_dump().get("valid_prior_hour_minutes", 0) < 30
                ),
                "trace": trace,
            }

        def review(state: RunState) -> dict[str, Any]:
            trace = list(state.get("trace", []))
            if state.get("skip_review", False):
                trace.append({
                    "kind": "review",
                    "attempt": state.get("attempt", 0),
                    "action": "skipped",
                    "reason": "IP2 preflight below 30 valid prior minutes",
                })
                return {"trace": trace, "feedback": ""}
            model = self._model_for(trace)
            raw = model.complete(
                "orchestrator.review",
                "Review only whether the structured proposal has the cited evidence coverage. "
                "Never change its diagnosis or action. Request rework only for a clear evidence gap. "
                "Return JSON with action accept|rework and focus from the allowlist.",
                {
                    "proposal": {
                        "decision": state["proposal"].get("decision"),
                        "reason_code": state["proposal"].get("reason_code"),
                        "needs_human": state["proposal"].get("needs_human"),
                        "citation_count": len(state["proposal"].get("citations", [])),
                        "timeline_event_types": [
                            item.get("type") for item in state["proposal"].get("timeline", [])
                        ],
                    },
                    "evidence_summary": {
                        "provider_count": state.get("evidence_summary", {}).get("providers", 0),
                        "deployment_count": len(state.get("evidence_summary", {}).get("deployments", [])),
                        "config_count": len(state.get("evidence_summary", {}).get("config_changes", [])),
                        "valid_prior_hour_minutes": state.get("evidence_summary", {}).get(
                            "valid_prior_hour_minutes"
                        ),
                    },
                    "allowed_focus": ["telemetry", "provider", "changes", "resources"],
                    "attempt": state.get("attempt", 0),
                    "maximum_reworks": 2,
                },
            )
            try:
                reply = ReviewReply.model_validate(raw)
            except ValidationError as exc:
                raise ValueError("Orchestrator returned an invalid review") from exc
            attempt = state.get("attempt", 0)
            should_rework = reply.action == "rework" and attempt < 2
            trace.append({
                "kind": "review",
                "attempt": attempt,
                "action": "rework" if should_rework else "accept",
                "focus": reply.focus if should_rework else [],
            })
            return {
                "feedback": ",".join(reply.focus) if should_rework else "",
                "attempt": attempt + 1 if should_rework else attempt,
                "trace": trace,
            }

        def approval(state: RunState) -> dict[str, Any]:
            response = interrupt({
                "type": "incident_approval",
                "run_id": state["run_id"],
                "proposal": state["proposal"],
                "proposal_hash": proposal_hash(state["proposal"]),
            })
            return {"approval_response": response}

        def process_approval(state: RunState) -> dict[str, Any]:
            original = state["proposal"]
            trace = list(state.get("trace", []))
            response = state.get("approval_response", {})
            action = response.get("action") if isinstance(response, dict) else None
            if action == "reject":
                trace.append({"kind": "approval", "action": "reject"})
                return {
                    "status": "rejected",
                    "result": None,
                    "proposal": {},
                    "approval_needs_review": False,
                    "trace": trace,
                }
            if action == "approve":
                trace.append({"kind": "approval", "action": "approve"})
                return {
                    "status": "approved",
                    "result": original,
                    "approval_needs_review": False,
                    "trace": trace,
                }
            if action != "change":
                raise ValueError("Approval resume must be approve, reject, or change")
            changed = response.get("change")
            if not isinstance(changed, dict):
                raise ValueError("change action requires a JSON change proposal")
            reviewed = self._validate_change(original, changed, trace)
            fresh = self._model_for(trace).complete(
                "orchestrator.fresh_review",
                "Freshly review a bounded proposal edit. Verify the decision, cause, target, "
                "and evidence identity are unchanged. Return JSON {\"action\":\"accept\"}.",
                {
                    "original": {
                        key: original.get(key)
                        for key in ("decision", "reason_code", "root_cause_service", "root_cause_ref", "fix_target")
                    },
                    "changed": {
                        key: reviewed.get(key)
                        for key in ("decision", "reason_code", "root_cause_service", "root_cause_ref", "fix_target")
                    },
                    "editable_fields": ["timeline", "other_reasons"],
                },
            )
            try:
                fresh_reply = ReviewReply.model_validate(fresh)
            except ValidationError as exc:
                raise ValueError("Fresh review returned an invalid response") from exc
            if fresh_reply.action != "accept":
                raise ValueError("Fresh review did not accept the bounded change")
            trace.append({"kind": "approval", "action": "change", "reviewed": True})
            return {
                "proposal": reviewed,
                "approval_needs_review": True,
                "status": "pending",
                "trace": trace,
            }

        def finalize(state: RunState) -> dict[str, Any]:
            result = state.get("result")
            status = state.get("status")
            if status == "rejected":
                return {"status": "rejected", "result": None}
            if result is None:
                proposal = state.get("proposal")
                if not isinstance(proposal, dict):
                    raise ValueError("Finalization requires an approved proposal")
                if proposal.get("needs_human") and not state.get("auto_approve", False):
                    raise ValueError("A human approval is required before finalization")
                result = proposal
                status = (
                    "auto_approved"
                    if proposal.get("needs_human")
                    else "not_required"
                )
            elif status is None:
                raise ValueError("Finalization is missing its approval status")
            result = {**result, "status": status, "approval_status": status}
            self._validate_result(result)
            self._enqueue_final_events(state["run_id"], result)
            self._replay_outbox()
            return {"result": result, "status": status}

        builder.add_node("analyze", analyze)
        builder.add_node("review", review)
        builder.add_node("approval", approval)
        builder.add_node("process_approval", process_approval)
        builder.add_node("finalize", finalize)
        builder.add_edge(START, "analyze")
        builder.add_edge("analyze", "review")

        def review_route(state: RunState) -> str:
            return (
                "approval"
                if state["proposal"].get("needs_human") and not state.get("auto_approve", False)
                else "finalize"
            )

        builder.add_conditional_edges("review", review_route, {
            "approval": "approval",
            "finalize": "finalize",
        })
        builder.add_edge("approval", "process_approval")
        builder.add_conditional_edges(
            "process_approval",
            lambda state: "approval" if state.get("approval_needs_review") else "finalize",
            {"approval": "approval", "finalize": "finalize"},
        )
        builder.add_edge("finalize", END)
        return builder.compile(checkpointer=self.saver)

    def _validate_change(
        self,
        original: dict[str, Any],
        changed: dict[str, Any],
        trace: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self._validate_result(changed)
        if set(changed) != set(original):
            raise ValueError("Change must preserve the proposal fields")
        editable = {"timeline", "other_reasons"}
        if any(
            changed.get(field) != original.get(field)
            for field in original if field not in editable
        ):
            raise ValueError("Change is outside the bounded timeline/other_reasons scope")
        allowed_timeline_keys = {
            "at", "type", "ref", "service", "signals", "end_at", "status", "provider"
        }
        timeline = changed.get("timeline")
        if not isinstance(timeline, list) or any(
            not isinstance(item, dict) or set(item) - allowed_timeline_keys for item in timeline
        ):
            raise ValueError("Changed timeline contains unsupported fields")
        original_timeline = original.get("timeline", [])
        if any(item not in original_timeline for item in timeline):
            raise ValueError("Changed timeline may only retain original evidence events")
        if not any(item.get("type") == "alert" for item in timeline):
            raise ValueError("Changed timeline must retain the triggering alert")
        cause_ref = original.get("root_cause_ref")
        if cause_ref and any(item.get("ref") == cause_ref for item in original_timeline) and not any(
            item.get("ref") == cause_ref for item in timeline
        ):
            raise ValueError("Changed timeline must retain the root-cause event")
        if original.get("decision") in {"restart", "scale_up"} and not any(
            item.get("type") == ("memory" if original["decision"] == "restart" else "load")
            for item in timeline
        ):
            raise ValueError("Changed timeline must retain the resource evidence event")
        if any(not isinstance(item, str) or item not in original.get("other_reasons", [])
               for item in changed.get("other_reasons", [])):
            raise ValueError("Changed other_reasons may only retain original reason codes")
        trace.append({"kind": "change_validation", "result": "valid"})
        return changed

    def _validate_result(self, value: dict[str, Any]) -> None:
        errors = sorted(self.validator.iter_errors(value))
        if errors:
            raise ValueError(f"Result failed the official schema: {errors[0].message}")
        parsed = IncidentResult.model_validate(value)
        expected = {
            "rollback": "DEPLOY_REGRESSION",
            "revert_config": "CONFIG_CHANGE",
            "restart": "MEMORY_LEAK",
            "scale_up": "LOAD_SATURATION",
        }
        if parsed.decision in expected and parsed.reason_code != expected[parsed.decision]:
            raise ValueError("Decision and reason code do not match")
        escalation_reasons = {"EXTERNAL_PROVIDER", "INSUFFICIENT_EVIDENCE"}
        if parsed.reason_code in escalation_reasons and parsed.decision != "escalate":
            raise ValueError("Escalation reason requires the escalate decision")
        if parsed.needs_human != (parsed.decision in {"rollback", "revert_config", "restart"}):
            raise ValueError("needs_human must follow the UC3 approval policy")
        if parsed.reason_code == "INSUFFICIENT_EVIDENCE" and (
            parsed.root_cause_service is not None or parsed.root_cause_ref is not None
        ):
            raise ValueError("Insufficient-evidence results must have null cause fields")
        if parsed.reason_code != "INSUFFICIENT_EVIDENCE" and parsed.root_cause_service is None:
            raise ValueError("Supported causes require a root-cause service")
        if parsed.reason_code == "EXTERNAL_PROVIDER" and (
            parsed.root_cause_service is None or parsed.root_cause_ref is None
        ):
            raise ValueError("External-provider results require the provider cause")
        if parsed.decision in {"rollback", "revert_config"} and parsed.root_cause_ref is None:
            raise ValueError("Change and deployment actions require an exact source reference")
        if parsed.amount is not None:
            raise ValueError("UC3 amount must be null")
        timeline = parsed.timeline
        try:
            times = [datetime.fromisoformat(item["at"]) for item in timeline]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Timeline events require valid timestamps") from exc
        if times != sorted(times):
            raise ValueError("Timeline must be chronological")
        alert_refs = {
            item.get("ref") for item in timeline if item.get("type") == "alert"
        }
        if not alert_refs or not alert_refs.issubset(set(parsed.citations)):
            raise ValueError("Citations must include the triggering alert")
        if not any(item.startswith("RUNBOOK:") for item in parsed.citations):
            raise ValueError("Citations must include the runbook used")
        if parsed.root_cause_ref and parsed.root_cause_ref not in parsed.citations:
            raise ValueError("Citations must include the root-cause reference")

    def start(self, case: dict[str, Any], out_path: Path, auto_approve: bool) -> dict[str, Any]:
        run_id = str(uuid.uuid4())
        resolved_out = self._validate_output_path(out_path)
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            occupied = self.connection.execute(
                "SELECT run_id FROM app_runs WHERE out_path = ?", (str(resolved_out),)
            ).fetchone()
            if occupied:
                raise ValueError("Output path is already reserved by another run")
            if resolved_out.exists():
                raise FileExistsError(f"Refusing to overwrite existing output: {resolved_out}")
            self.connection.execute(
                "INSERT INTO app_runs(run_id, case_json, out_path, status, created_at) "
                "VALUES (?, ?, ?, 'running', ?)",
                (run_id, canonical_json(case), str(resolved_out), datetime.now().isoformat(timespec="seconds")),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        state: RunState = {
            "run_id": run_id,
            "case": case,
            "out_path": str(resolved_out),
            "auto_approve": auto_approve,
            "trace": [],
            "attempt": 0,
            "feedback": "",
        }
        try:
            completed = self.graph.invoke(
                state,
                config={"configurable": {"thread_id": run_id}},
            )
        except Exception:
            self.connection.execute(
                "UPDATE app_runs SET status = 'failed' WHERE run_id = ?", (run_id,)
            )
            self.connection.commit()
            raise
        if completed.get("__interrupt__"):
            proposal = completed["proposal"]
            self._save_run(run_id, "pending", proposal, None)
            output = {
                "run_id": run_id,
                "status": "pending",
                "proposal": proposal,
                "proposal_hash": proposal_hash(proposal),
                "trace": self._redact_trace(completed.get("trace", [])),
            }
            self._persist_private_state(run_id, output)
        else:
            output = completed.get("result") or {"run_id": run_id, "status": completed.get("status")}
            output["run_id"] = run_id
            output["trace"] = self._redact_trace(completed.get("trace", []))
            if completed.get("status") == "rejected":
                output = {"run_id": run_id, "status": "rejected"}
                self._save_run(run_id, "rejected", None, None)
                self._persist_private_state(run_id, output)
                return output
            status = completed.get("status", "completed")
            self._save_run(run_id, status, None, output)
            self._persist_private_state(run_id, {
                "run_id": run_id,
                "status": status,
                "trace": output.get("trace", []),
            })
            self._persist_result(resolved_out, output)
        return output

    def approve(
        self,
        run_id: str,
        action: str,
        change: dict[str, Any] | None = None,
        expected_hash: str | None = None,
    ) -> dict[str, Any]:
        try:
            canonical_run_id = str(uuid.UUID(run_id))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("Invalid run_id: must be a canonical UUID") from exc
        if run_id != canonical_run_id:
            raise ValueError("Invalid run_id: must be a canonical UUID")
        lock_path = self.out_dir / "runs" / f"{run_id}.resume.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with _lock_file(lock_path):
            return self._approve_locked(run_id, action, change, expected_hash)

    def _approve_locked(
        self,
        run_id: str,
        action: str,
        change: dict[str, Any] | None = None,
        expected_hash: str | None = None,
    ) -> dict[str, Any]:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            row = self.connection.execute(
                "SELECT status, out_path, proposal_json FROM app_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown run_id: {run_id}")
            if row["status"] != "pending" or row["proposal_json"] is None:
                raise ValueError(f"Run is not pending (status={row['status']})")
            proposal = json.loads(row["proposal_json"])
            if expected_hash is not None and expected_hash != proposal_hash(proposal):
                raise ValueError("Stale approval review; reload the current proposal")
            if action == "change" and change is None:
                raise ValueError("change requires --change-file")
            claimed = self.connection.execute(
                "UPDATE app_runs SET status = 'resuming' "
                "WHERE run_id = ? AND status = 'pending' AND proposal_json = ?",
                (run_id, row["proposal_json"]),
            )
            if claimed.rowcount != 1:
                raise ValueError("Run approval is already being resumed")
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        resume = {"action": action}
        if change is not None:
            resume["change"] = change
        try:
            completed = self.graph.invoke(
                Command(resume=resume),
                config={"configurable": {"thread_id": run_id}},
            )
        except Exception:
            self.connection.execute(
                "UPDATE app_runs SET status = 'pending' "
                "WHERE run_id = ? AND status = 'resuming'",
                (run_id,),
            )
            self.connection.commit()
            raise
        if completed.get("__interrupt__"):
            changed_proposal = completed["proposal"]
            self._save_run(run_id, "pending", changed_proposal, None)
            output = {
                "run_id": run_id,
                "status": "pending",
                "proposal": changed_proposal,
                "proposal_hash": proposal_hash(changed_proposal),
                "trace": self._redact_trace(completed.get("trace", [])),
            }
            self._persist_private_state(run_id, output)
        elif completed.get("status") == "rejected":
            output = {"run_id": run_id, "status": "rejected"}
            self._save_run(run_id, "rejected", None, None)
            self._persist_private_state(run_id, output)
        else:
            output = completed["result"]
            output["run_id"] = run_id
            output["trace"] = self._redact_trace(completed.get("trace", []))
            self._save_run(run_id, completed.get("status", "approved"), None, output)
            self._persist_private_state(run_id, {
                "run_id": run_id,
                "status": completed.get("status", "approved"),
                "trace": output.get("trace", []),
            })
            self._persist_result(Path(row["out_path"]), output)
        return output

    def _save_run(
        self,
        run_id: str,
        status: str,
        proposal: dict[str, Any] | None,
        result: dict[str, Any] | None,
    ) -> None:
        self.connection.execute(
            "UPDATE app_runs SET status = ?, proposal_json = ?, result_json = ? WHERE run_id = ?",
            (
                status,
                canonical_json(proposal) if proposal is not None else None,
                canonical_json(result) if result is not None else None,
                run_id,
            ),
        )
        self.connection.commit()

    def _validate_output_path(self, out_path: Path) -> Path:
        resolved = out_path.resolve()
        repo_root = REPO_DIR.resolve()
        output_dir = (CODE_DIR / "out").resolve()
        try:
            resolved.relative_to(repo_root)
        except ValueError:
            pass
        else:
            try:
                resolved.relative_to(output_dir)
            except ValueError as exc:
                raise ValueError(
                    "Output inside the repository must be under code/out"
                ) from exc
        runtime_out_dirs = {self.out_dir, (CODE_DIR / "out").resolve()}
        workflow_databases = {
            self.db_path.resolve(),
            (CODE_DIR / "out" / "workflow.sqlite").resolve(),
        }
        protected = {
            out_dir / "outbox-replay.lock" for out_dir in runtime_out_dirs
        }
        for database in workflow_databases:
            protected.add(database)
            protected.update(
                database.with_name(database.name + suffix)
                for suffix in ("-wal", "-shm", "-journal")
            )
        private_runs_dirs = {out_dir / "runs" for out_dir in runtime_out_dirs}
        is_private_run_path = any(
            resolved == directory or directory in resolved.parents
            for directory in private_runs_dirs
        )
        if resolved in protected or is_private_run_path:
            raise ValueError("Output path is reserved for runtime state")
        return resolved

    def _persist_private_state(self, run_id: str, value: dict[str, Any]) -> None:
        atomic_json(self.out_dir / "runs" / f"{run_id}.json", value)

    def _persist_result(self, path: Path, result: dict[str, Any]) -> None:
        resolved = path.resolve()
        if resolved.exists():
            try:
                existing = json.loads(resolved.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise FileExistsError(
                    f"Refusing to overwrite existing output: {resolved}"
                ) from exc
            if canonical_json(existing) == canonical_json(result):
                return
            raise FileExistsError(f"Refusing to overwrite existing output: {resolved}")
        atomic_json(resolved, result)

    def pending_runs(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT run_id, proposal_json FROM app_runs WHERE status = 'pending' ORDER BY created_at"
        ).fetchall()
        return [
            {
                "run_id": row["run_id"],
                "proposal": json.loads(row["proposal_json"]),
                "proposal_hash": proposal_hash(json.loads(row["proposal_json"])),
            }
            for row in rows
        ]

    def _enqueue_final_events(self, run_id: str, result: dict[str, Any]) -> None:
        alert_id = next(
            (item.get("ref") for item in result.get("timeline", []) if item.get("type") == "alert"),
            None,
        )
        ticket = {
            "event_id": f"{run_id}:incident",
            "run_id": run_id,
            "case_id": result["case_id"],
            "alert_id": alert_id,
            "status": result.get("approval_status"),
            "incident": result,
        }
        events = [("itsm_incidents.jsonl", ticket)]
        if result["decision"] != "escalate" or result["reason_code"] == "EXTERNAL_PROVIDER":
            action = {
                "event_id": f"{run_id}:action",
                "run_id": run_id,
                "decision": result["decision"],
                "reason_code": result["reason_code"],
                "target": result.get("action_details"),
                "vendor_follow_up": result["reason_code"] == "EXTERNAL_PROVIDER",
            }
            events.append(("ops_actions.jsonl", action))
        with self.connection:
            for stream, payload in events:
                self.connection.execute(
                    "INSERT OR IGNORE INTO outbox(event_id, run_id, stream, payload) VALUES (?, ?, ?, ?)",
                    (payload["event_id"], run_id, stream, canonical_json(payload)),
                )

    def _replay_outbox(self) -> None:
        rows = self.connection.execute(
            "SELECT event_id, stream, payload FROM outbox WHERE delivered = 0 ORDER BY rowid"
        ).fetchall()
        lock_path = self.out_dir / "outbox-replay.lock"
        with _REPLAY_LOCK, _lock_file(lock_path):
            for row in rows:
                target = self.mock_dir / row["stream"]
                target.parent.mkdir(parents=True, exist_ok=True)
                existing: list[str] = []
                if target.is_file():
                    existing = target.read_text(encoding="utf-8").splitlines()
                event = json.loads(row["payload"])
                if not any(
                    (parsed := json.loads(line)).get("event_id") == row["event_id"]
                    for line in existing if line.strip()
                ):
                    existing.append(canonical_json(event))
                    self._atomic_lines(target, existing)
                self.connection.execute(
                    "UPDATE outbox SET delivered = 1 WHERE event_id = ?", (row["event_id"],)
                )
                self.connection.commit()

    @staticmethod
    def _atomic_lines(path: Path, lines: list[str]) -> None:
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                for line in lines:
                    stream.write(line + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
        except Exception:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _redact_trace(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
        redacted = []
        for event in trace:
            cleaned = {
                key: value for key, value in event.items()
                if key not in {"prompt", "response", "content", "payload", "message"}
            }
            redacted.append(cleaned)
        return redacted

    def resume_pending_after_restart(self) -> None:
        self._replay_outbox()
