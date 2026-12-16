"""Crash points around approval and persistence, with the core dependencies only (no Redis, no Celery): each
approved run ends with exactly one result file, one ticket and one action, whatever step a process died at."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

import app.runtime as runtime_module
from app.data import DataPack
from app.runtime import InputError, Runtime
from tests.doubles import REPO, Oracle, factory

S04 = {"case_id": "UC3-S04", "input": {"alert_id": "ALR-0131"}}      # revert CHG-7021, needs a human
LONG_AGO = "2000-01-01T00:00:00+00:00"


def make(folder: Path, sink: list | None = None) -> Runtime:
    return Runtime(REPO, out_dir=folder / "out", mock_dir=folder / "mock_system",
                   llm_factory=factory(Oracle(DataPack(REPO)), sink), echo=lambda text: None)


def counts(rt: Runtime) -> tuple[int, int]:
    def n(name):
        path = rt.mock_dir / name
        return len(path.read_text().splitlines()) if path.exists() else 0
    return n("itsm_incidents.jsonl"), n("ops_actions.jsonl")


def status(rt: Runtime, run_id: str) -> str:
    return rt.get(run_id)["status"]


def sql(rt: Runtime, statement: str, *args) -> None:
    with rt._db() as db:
        db.execute(statement, args)


def test_an_awaiting_run_stays_pending_across_redelivery_and_restart(tmp_path: Path):
    sink: list = []
    rt, out = make(tmp_path, sink), tmp_path / "S04.json"
    assert rt.run(S04, out, "await", run_id="run-await0000001")["status"] == "pending"
    again = rt.run(S04, out, "await", run_id="run-await0000001")
    assert again["status"] == "pending" and again["duplicate"] and len(sink) == 1     # no second diagnosis
    restarted = make(tmp_path, sink)
    assert [p["run_id"] for p in restarted.pending()] == ["run-await0000001"]
    assert restarted.run(S04, out, "await", run_id="run-await0000001")["status"] == "pending"
    assert len(sink) == 1 and not out.exists() and counts(restarted) == (0, 0)
    assert restarted.approve("run-await0000001", "approve", reviewer="qa")["status"] == "approved"
    assert counts(restarted) == (1, 1) and json.loads(out.read_text())["approval"]["status"] == "approved"


@pytest.mark.parametrize("actions", [("approve", "approve"), ("approve", "reject")])
def test_concurrent_approvals_decide_once(tmp_path: Path, actions):
    rt = make(tmp_path)
    run_id = rt.run(S04, tmp_path / "S04.json", "await")["run_id"]
    gate, outcomes = threading.Barrier(len(actions)), []

    def act(action):
        gate.wait()
        try:
            outcomes.append(make(tmp_path).approve(run_id, action, reviewer=action)["status"])
        except InputError as exc:
            outcomes.append(f"refused: {exc}")
    threads = [threading.Thread(target=act, args=(a,)) for a in actions]
    [t.start() for t in threads]
    [t.join() for t in threads]
    decided = [o for o in outcomes if not o.startswith("refused")]
    assert len(decided) == 1, outcomes
    assert counts(rt) == ((1, 1) if decided == ["approved"] else (0, 0))
    assert status(rt, run_id) == ("finalized" if decided == ["approved"] else "rejected")


def test_a_crash_while_writing_the_result_file_leaves_nothing_committed(tmp_path: Path, monkeypatch):
    rt, out = make(tmp_path), tmp_path / "S04.json"
    real, crashed = runtime_module.atomic_write, []

    def crash_once(path, text):
        if not crashed:
            crashed.append(path)
            raise OSError("disk went away")
        real(path, text)
    monkeypatch.setattr(runtime_module, "atomic_write", crash_once)
    with pytest.raises(OSError):
        rt.run(S04, out, "auto", run_id="run-filecrash001")
    assert status(rt, "run-filecrash001") == "running" and not out.exists() and counts(rt) == (0, 0)
    with rt._db() as db:
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    sql(rt, "UPDATE runs SET status='failed' WHERE run_id='run-filecrash001'")   # what the worker's retry sees
    assert rt.run(S04, out, "auto", run_id="run-filecrash001")["status"] == "finalized"
    assert out.exists() and counts(rt) == (1, 1)


def test_a_crash_after_commit_before_the_mock_writes_is_completed_once(tmp_path: Path, monkeypatch):
    rt, out = make(tmp_path), tmp_path / "S04.json"
    monkeypatch.setattr(rt, "replay_outbox", lambda: (_ for _ in ()).throw(SystemExit("killed")))
    with pytest.raises(SystemExit):
        rt.run(S04, out, "auto", run_id="run-commitcrash1")
    assert status(rt, "run-commitcrash1") == "finalized" and out.exists() and counts(rt) == (0, 0)
    restarted = make(tmp_path)                               # any new worker or screen process replays
    assert counts(restarted) == (1, 1)
    assert restarted.run(S04, out, "auto", run_id="run-commitcrash1")["duplicate"]   # redelivery: no new events
    assert counts(restarted) == (1, 1)


def test_an_approval_cut_short_after_commit_is_completed_by_the_next_approve(tmp_path: Path, monkeypatch):
    rt = make(tmp_path)
    run_id = rt.run(S04, tmp_path / "S04.json", "await")["run_id"]
    monkeypatch.setattr(rt, "replay_outbox", lambda: (_ for _ in ()).throw(SystemExit("killed")))
    with pytest.raises(SystemExit):
        rt.approve(run_id, "approve", reviewer="qa")
    assert status(rt, run_id) == "finalized" and counts(rt) == (0, 0)
    monkeypatch.undo()
    with pytest.raises(InputError, match="already finalized"):
        rt.approve(run_id, "approve", reviewer="qa")
    assert counts(rt) == (1, 1)


def test_an_approver_that_died_mid_claim_does_not_strand_the_run(tmp_path: Path):
    rt = make(tmp_path)
    run_id = rt.run(S04, tmp_path / "S04.json", "await")["run_id"]
    sql(rt, "UPDATE runs SET status='approving', owner='dead-approver', updated_at=? WHERE run_id=?", LONG_AGO,
        run_id)
    assert [p["run_id"] for p in rt.pending()] == [run_id]        # back on the approval screen
    assert rt.approve(run_id, "approve", reviewer="qa")["status"] == "approved" and counts(rt) == (1, 1)


def test_a_live_approval_is_not_taken_over(tmp_path: Path):
    rt = make(tmp_path)
    run_id = rt.run(S04, tmp_path / "S04.json", "await")["run_id"]
    sql(rt, "UPDATE runs SET status='approving', owner='live-approver' WHERE run_id=?", run_id)
    assert rt.pending() == []
    with pytest.raises(InputError, match="approving, not pending"):
        rt.approve(run_id, "reject")


def test_a_slow_approver_whose_claim_was_recovered_cannot_commit(tmp_path: Path, monkeypatch):
    rt = make(tmp_path)
    run_id = rt.run(S04, tmp_path / "S04.json", "await")["run_id"]
    real, overtaken = runtime_module.policy.gather_facts, []

    def stall(pack, alert):                                  # approver A stalls past the claim window...
        if not overtaken:
            overtaken.append(True)
            sql(rt, "UPDATE runs SET updated_at=? WHERE run_id=?", LONG_AGO, run_id)
            assert make(tmp_path).approve(run_id, "approve", reviewer="b")["status"] == "approved"   # ...B decides
        return real(pack, alert)
    monkeypatch.setattr(runtime_module.policy, "gather_facts", stall)
    with pytest.raises(InputError, match="decided by another approval"):
        rt.approve(run_id, "approve", reviewer="a")
    assert counts(rt) == (1, 1) and rt.get(run_id)["approval"]["reviewer"] == "b"
