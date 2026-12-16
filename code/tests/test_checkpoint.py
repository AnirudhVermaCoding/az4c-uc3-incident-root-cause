"""Redelivery safety for the job queue: a caller-chosen run_id resumes from the LangGraph checkpoint and never
writes twice. Offline: scripted test double, SQLite checkpointer in a temp folder."""
from __future__ import annotations

import json
import multiprocessing
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("langgraph.checkpoint.sqlite")
from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402

from app.data import DataPack  # noqa: E402
from app.runtime import Runtime  # noqa: E402
from tests.doubles import REPO, Oracle, SlowFaultyOracle, factory, reply  # noqa: E402

S04 = {"case_id": "UC3-S04", "input": {"alert_id": "ALR-0131"}}
SCORED = ("decision", "reason_code", "root_cause_service", "root_cause_ref", "fix_target", "needs_human",
          "citations", "timeline", "policy")


def runtime(folder: Path, responder, sink=None) -> Runtime:
    return Runtime(REPO, out_dir=folder / "out", mock_dir=folder / "mock_system",
                   llm_factory=factory(responder, sink), echo=lambda text: None)


def lines(rt: Runtime, name: str) -> list[dict]:
    path = rt.mock_dir / name
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


def saver(path: Path) -> SqliteSaver:
    s = SqliteSaver(sqlite3.connect(path, check_same_thread=False))
    s.setup()
    return s


def test_a_crashed_run_resumes_after_the_last_saved_node_and_matches_a_clean_run(tmp_path: Path):
    sink: list = []
    rt = runtime(tmp_path / "a", SlowFaultyOracle(DataPack(REPO), fail_at="orchestrator.decide", fail_times=1), sink)
    cp = saver(tmp_path / "cp.sqlite")
    out = tmp_path / "a" / "S04.json"
    with pytest.raises(sqlite3.OperationalError):
        rt.run(S04, out, "auto", run_id="run-resume000001", checkpointer=cp)
    assert rt.get("run-resume000001")["status"] == "failed" and lines(rt, "itsm_incidents.jsonl") == []

    status = rt.run(S04, out, "auto", run_id="run-resume000001", checkpointer=cp)
    first, second = sink
    assert "orchestrator.plan" in first.nodes and any(n.startswith("specialist.") for n in first.nodes)
    assert second.nodes == ["orchestrator.decide"]          # plan and specialists were not called again
    assert status["status"] == "finalized"
    assert len(lines(rt, "itsm_incidents.jsonl")) == 1 and len(lines(rt, "ops_actions.jsonl")) == 1

    clean = runtime(tmp_path / "b", Oracle(DataPack(REPO)))
    clean.run(S04, tmp_path / "b" / "S04.json", "auto")
    got, want = json.loads(out.read_text()), json.loads((tmp_path / "b" / "S04.json").read_text())
    assert {k: got[k] for k in SCORED} == {k: want[k] for k in SCORED}


class DiesBeforeCommittingDecide(SqliteSaver):
    """The process dies after `gate` saved its writes but before the step that schedules `decide` is committed:
    LangGraph then reports no `next` node although the run is not finished. Everything after is lost."""
    dead = False

    def put(self, config, checkpoint, metadata, new_versions):
        if self.dead or "branch:to:decide" in checkpoint["channel_values"]:
            self.dead = True
            raise RuntimeError("process died")
        return super().put(config, checkpoint, metadata, new_versions)

    def put_writes(self, config, writes, task_id, task_path=""):
        if self.dead:
            raise RuntimeError("process died")
        return super().put_writes(config, writes, task_id, task_path)


def test_a_crash_between_a_nodes_writes_and_its_commit_resumes_instead_of_reading_as_finished(tmp_path: Path):
    sink: list = []
    rt = runtime(tmp_path, Oracle(DataPack(REPO)), sink)
    dying = DiesBeforeCommittingDecide(sqlite3.connect(tmp_path / "cp.sqlite", check_same_thread=False))
    dying.setup()
    with pytest.raises(RuntimeError, match="process died"):
        rt.run(S04, tmp_path / "S04.json", "auto", run_id="run-uncommitted1", checkpointer=dying)
    cp = saver(tmp_path / "cp.sqlite")
    snapshot = runtime(tmp_path, Oracle(DataPack(REPO)))       # what a restarted worker finds
    assert lines(snapshot, "itsm_incidents.jsonl") == []
    status = rt.run(S04, tmp_path / "S04.json", "auto", run_id="run-uncommitted1", checkpointer=cp)
    assert status["status"] == "finalized" and "orchestrator.plan" not in sink[-1].nodes
    assert json.loads((tmp_path / "S04.json").read_text())["decision"] == "revert_config"
    trace = [json.loads(l) for l in (rt.out_dir / "traces" / "run-uncommitted1.jsonl").read_text().splitlines()]
    assert [e["from"] for e in trace if e["kind"] == "resume"] != ["finished"]
    assert len(lines(rt, "itsm_incidents.jsonl")) == 1 and len(lines(rt, "ops_actions.jsonl")) == 1


def test_a_run_resumed_between_two_decide_attempts_rebuilds_the_orchestrator_conversation(tmp_path: Path):
    oracle, decides = Oracle(DataPack(REPO)), []

    def responder(node, messages, tools):
        if node == "orchestrator.decide":
            decides.append(list(messages))                 # the desk appends to its list after the call
            if len(decides) == 1:
                return reply("not json")                   # policy check feeds back: a second decide attempt
            if len(decides) == 2:
                raise sqlite3.OperationalError("worker lost before the second attempt finished")
        return oracle(node, messages, tools)
    sink: list = []
    rt, cp = runtime(tmp_path, responder, sink), saver(tmp_path / "cp.sqlite")
    with pytest.raises(sqlite3.OperationalError):
        rt.run(S04, tmp_path / "S04.json", "auto", run_id="run-redecide0001", checkpointer=cp)
    status = rt.run(S04, tmp_path / "S04.json", "auto", run_id="run-redecide0001", checkpointer=cp)
    assert status["status"] == "finalized" and sink[-1].nodes == ["orchestrator.decide"]
    assert "Policy check failed" in decides[-1][-1]["content"]          # the feedback reached the retry
    assert json.loads((tmp_path / "S04.json").read_text())["decision"] == "revert_config"


def test_a_repeat_delivery_of_a_decided_run_runs_nothing_and_writes_nothing(tmp_path: Path):
    sink: list = []
    rt = runtime(tmp_path, Oracle(DataPack(REPO)), sink)
    cp = saver(tmp_path / "cp.sqlite")
    first = rt.run(S04, tmp_path / "S04.json", "auto", run_id="run-repeat000001", checkpointer=cp)
    again = rt.run(S04, tmp_path / "S04.json", "auto", run_id="run-repeat000001", checkpointer=cp)
    assert first["status"] == "finalized" and again == {"run_id": "run-repeat000001", "status": "finalized",
                                                         "duplicate": True, "out": first["out"]}
    assert len(sink) == 1 and len(lines(rt, "itsm_incidents.jsonl")) == 1

    pending = rt.run(S04, tmp_path / "p.json", "await", run_id="run-repeat000002", checkpointer=cp)
    assert pending["status"] == "pending"
    assert rt.run(S04, tmp_path / "p.json", "await", run_id="run-repeat000002")["status"] == "pending"
    assert len(sink) == 2 and len(lines(rt, "itsm_incidents.jsonl")) == 1


def _replay(out_dir: str, mock_dir: str, barrier) -> None:
    rt = Runtime.__new__(Runtime)                      # only the outbox: no data pack or schema needed
    rt.db_path, rt.mock_dir = Path(out_dir) / "workflow.sqlite", Path(mock_dir)
    barrier.wait()
    rt.replay_outbox()


def test_concurrent_outbox_replays_append_each_event_once(tmp_path: Path):
    rt = runtime(tmp_path, Oracle(DataPack(REPO)))
    with rt._db() as db:                                   # 40 undelivered events, as after a crash
        for i in range(40):
            db.execute("INSERT INTO outbox (event_id, run_id, file, line) VALUES (?,?,?,?)",
                       (f"run-x:{i}", "run-x", "itsm_incidents.jsonl", json.dumps({"event_id": f"run-x:{i}"})))
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    procs = [ctx.Process(target=_replay, args=(str(rt.out_dir), str(rt.mock_dir), barrier)) for _ in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    ids = [e["event_id"] for e in lines(rt, "itsm_incidents.jsonl")]
    assert sorted(ids) == sorted(f"run-x:{i}" for i in range(40))
