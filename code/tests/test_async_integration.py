"""Integration: real Redis, real `celery worker` processes (prefork), the job API through TestClient.

Run inside the compose stack (Linux, so prefork, time limits and SIGKILL behave as deployed):
    docker compose run --rm tests
Skipped unless REDIS_URL answers and the platform is Linux. The model is the scripted test double
(tests.doubles:env_factory): no provider call.
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration
if not sys.platform.startswith("linux") or not os.environ.get("REDIS_URL"):
    pytest.skip("needs Linux and REDIS_URL (docker compose run --rm tests)", allow_module_level=True)
redis = pytest.importorskip("redis")
try:
    redis.Redis.from_url(os.environ["REDIS_URL"], socket_connect_timeout=2).ping()
except redis.exceptions.RedisError:
    pytest.skip("Redis at REDIS_URL does not answer", allow_module_level=True)

from fastapi.testclient import TestClient  # noqa: E402

import app.api as api  # noqa: E402
import app.tasks as tasks  # noqa: E402
from app.dashboard import create_app  # noqa: E402
from app.data import DataPack  # noqa: E402
from app.runtime import Runtime  # noqa: E402
from tests.doubles import REPO, Oracle, factory  # noqa: E402

S04 = {"case_id": "UC3-S04", "input": {"alert_id": "ALR-0131"}}      # revert CHG-7021, needs a human
S05 = {"case_id": "UC3-S05", "input": {"alert_id": "ALR-0121"}}      # IP2 escalation, no approval needed
SCORED = ("decision", "reason_code", "root_cause_service", "root_cause_ref", "fix_target", "needs_human",
          "citations", "timeline", "policy")
CASES = [json.loads(p.read_text()) for p in sorted((Path(__file__).parent / "cases").glob("*.json"))]


def wait_for(check: Callable[[], object], timeout: float, what: str):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


class Stack:
    def __init__(self, folder: Path, monkeypatch):
        self.folder, self.workers = folder, []
        self.env = {**os.environ, "OUT_DIR": str(folder / "out"), "MOCK_DIR": str(folder / "mock_system"),
                    "APP_LLM_FACTORY": "tests.doubles:env_factory", "FAKE_FAULT_DIR": str(folder / "faults"),
                    "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        for key in ("OUT_DIR", "MOCK_DIR", "APP_LLM_FACTORY"):
            monkeypatch.setenv(key, self.env[key])
        monkeypatch.setattr(tasks, "_runtime", None)            # this test's folders
        self.redis = tasks.redis_client()
        self.redis.flushdb()
        tasks.celery.control.purge()
        self.client = TestClient(api.app)

    @property
    def rt(self) -> Runtime:
        return tasks.runtime()

    def start_worker(self, name: str, concurrency: int = 1, **env: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-m", "celery", "-A", "app.tasks", "worker", "--loglevel=INFO",
             f"--concurrency={concurrency}", "-n", f"{name}@%h", "--without-gossip", "--without-mingle",
             "--without-heartbeat"],
            env={**self.env, **{k: str(v) for k, v in env.items()}}, cwd=Path(__file__).resolve().parents[1],
            stdout=open(self.folder / f"{name}.log", "ab"), stderr=subprocess.STDOUT, start_new_session=True)
        self.workers.append(proc)
        wait_for(lambda: any(name in w for r in tasks.celery.control.ping(timeout=0.5) for w in r), 30,
                 f"worker {name}")
        return proc

    def submit(self, case: dict, mode: str = "auto") -> dict:
        r = self.client.post("/api/runs", json={"case": case, "mode": mode},
                             headers={"Idempotency-Key": f"{case['case_id']}-{mode}-{time.time_ns()}"})
        assert r.status_code == 202, r.text
        return r.json()

    def send(self, run_id: str, case: dict, mode: str = "auto", **options) -> None:
        """Queue a message directly (as the API does after recording the run), e.g. with per-message limits."""
        self.rt.record_queued(run_id, case, mode, tasks.out_path(self.rt, run_id))
        tasks.run_case.apply_async((run_id, case, mode), task_id=run_id, **options)

    def row(self, run_id: str) -> dict:
        return self.rt.get(run_id)

    def checkpoints(self, run_id: str) -> int:
        with sqlite3.connect(self.folder / "out" / "checkpoints.sqlite") as db:
            return db.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (run_id,)).fetchone()[0]

    def kinds(self, run_id: str, kind: str) -> list[dict]:
        return [e for e in self.trace(run_id) if e["kind"] == kind]

    def state(self, task_id: str) -> dict:
        return self.client.get(f"/api/tasks/{task_id}").json()

    def wait_state(self, task_id: str, states: set[str], timeout: float = 60) -> dict:
        last: dict = {}

        def check():
            last.update(self.state(task_id))
            return last["state"] in states and dict(last)
        try:
            return wait_for(check, timeout, f"{task_id} in {states}")
        except AssertionError as exc:
            raise AssertionError(f"{exc}; last view {last}") from None

    def worker_log(self, name: str = "*") -> str:
        return "".join(p.read_text(errors="replace") for p in sorted(self.folder.glob(f"{name}.log")))

    def trace(self, run_id: str) -> list[dict]:
        path = self.folder / "out" / "traces" / f"{run_id}.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def calls(self, run_id: str, node: str) -> int:
        return sum(e["kind"] == "model_call" and e["node"] == node for e in self.trace(run_id))

    def lines(self, name: str) -> list[dict]:
        path = self.folder / "mock_system" / name
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def stop(self):
        for proc in self.workers:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(10)


@pytest.fixture
def stack(tmp_path: Path, monkeypatch):
    s = Stack(tmp_path, monkeypatch)
    yield s
    s.stop()
    print(s.worker_log()[-6000:])                  # shown by pytest only when the test failed


def test_submit_returns_at_once_and_a_worker_produces_the_same_result_as_a_direct_run(stack, tmp_path):
    stack.start_worker("w1", FAKE_LLM_DELAY_MS=250)
    started = time.perf_counter()
    task = stack.submit(S04, "auto")
    submit_s = time.perf_counter() - started
    seen = {stack.state(task["task_id"])["state"]}
    done = wait_for(lambda: (seen.add((s := stack.state(task["task_id"]))["state"]) or
                             s["state"] == "succeeded") and s, 60, "succeeded")
    print(f"submit took {submit_s * 1000:.0f} ms; states seen {sorted(seen)}")
    assert submit_s < 0.5 and "running" in seen and done["retries"] == 0
    got = stack.client.get(task["result_url"]).json()
    direct = Runtime(REPO, out_dir=tmp_path / "direct", mock_dir=tmp_path / "direct-mock",
                     llm_factory=factory(Oracle(DataPack(REPO))), echo=lambda t: None)
    direct.run(S04, tmp_path / "direct.json", "auto")
    want = json.loads((tmp_path / "direct.json").read_text())
    assert {k: got[k] for k in SCORED} == {k: want[k] for k in SCORED}
    assert len(stack.lines("itsm_incidents.jsonl")) == 1 and len(stack.lines("ops_actions.jsonl")) == 1


def test_await_mode_pauses_without_writes_and_one_approval_writes_once(stack):
    stack.start_worker("w1")
    task = stack.submit(S04, "await")
    stack.wait_state(task["task_id"], {"awaiting_approval"})
    assert stack.client.get(task["result_url"]).status_code == 409 and stack.lines("itsm_incidents.jsonl") == []
    stack.rt.approve(task["task_id"], "approve", reviewer="integration")
    with pytest.raises(Exception, match="already finalized"):
        stack.rt.approve(task["task_id"], "approve")
    assert stack.state(task["task_id"])["state"] == "succeeded"
    assert len(stack.lines("itsm_incidents.jsonl")) == 1 and len(stack.lines("ops_actions.jsonl")) == 1


def test_an_awaiting_run_survives_redelivery_and_a_worker_restart_then_the_screen_rejects_it(stack):
    w1 = stack.start_worker("w1")
    task = stack.submit(S04, "await")
    stack.wait_state(task["task_id"], {"awaiting_approval"})
    tasks.run_case.apply_async((task["task_id"], S04, "await"), task_id=task["task_id"])   # redelivered
    wait_for(lambda: stack.worker_log().count(f"run {task['task_id']} -> pending") == 2, 30,
             "the redelivery to be handled")
    os.killpg(w1.pid, signal.SIGKILL)
    w1.wait(10)
    stack.start_worker("w2")                                     # restart: nothing re-runs a pending run
    time.sleep(2)
    assert stack.state(task["task_id"])["state"] == "awaiting_approval"
    assert len(stack.kinds(task["task_id"], "run_start")) == 1 and stack.lines("itsm_incidents.jsonl") == []
    screen = create_app(stack.rt).test_client()                  # the existing approval screen
    item = next(p for p in screen.get("/api/pending").get_json() if p["run_id"] == task["task_id"])
    res = screen.post(f"/api/runs/{task['task_id']}/decision",
                      json={"action": "reject", "proposal_hash": item["proposal_hash"], "reviewer": "qa"})
    assert res.status_code == 200, res.get_data(as_text=True)
    view = stack.state(task["task_id"])
    assert view["state"] == view["run_status"] == "rejected" and stack.client.get(task["result_url"]).status_code == 409
    assert stack.lines("itsm_incidents.jsonl") == [] and stack.lines("ops_actions.jsonl") == []


def test_transient_faults_retry_with_backoff_and_resume_from_the_checkpoint(stack):
    stack.start_worker("w1", FAKE_FAULT_NODE="orchestrator.decide", FAKE_FAULT_TIMES=2)
    task = stack.submit(S04, "auto")
    done = stack.wait_state(task["task_id"], {"succeeded", "failed"}, timeout=120)
    attempts = [e["ts"] for e in stack.kinds(task["task_id"], "run_start")]
    print(f"attempt start times: {attempts}")
    assert done["state"] == "succeeded" and done["retries"] == 2 and len(attempts) == 3
    assert stack.calls(task["task_id"], "orchestrator.plan") == 1          # resumed, not restarted
    result = tasks.run_case.AsyncResult(task["task_id"]).result
    assert result["model_calls"] == len(stack.kinds(task["task_id"], "model_call"))   # one budget for all attempts
    assert stack.checkpoints(task["task_id"]) == 0                         # decided: checkpoint dropped
    assert len(stack.lines("itsm_incidents.jsonl")) == 1 and len(stack.lines("ops_actions.jsonl")) == 1


def test_retry_exhaustion_fails_the_run_and_keeps_its_checkpoint(stack):
    stack.start_worker("w1", FAKE_FAULT_NODE="orchestrator.decide", FAKE_FAULT_TIMES=99)
    task = stack.submit(S04, "auto")
    done = stack.wait_state(task["task_id"], {"succeeded", "failed"}, timeout=150)
    carried = [e.get("budget_carried", {}).get("calls", 0) for e in stack.kinds(task["task_id"], "run_start")]
    assert done["state"] == done["run_status"] == "failed" and done["error"].startswith("OperationalError")
    assert done["retries"] == tasks.MAX_RETRIES and len(carried) == tasks.MAX_RETRIES + 1
    assert carried == sorted(set(carried))                                 # the budget only grows
    assert stack.calls(task["task_id"], "orchestrator.plan") == 1 and stack.checkpoints(task["task_id"]) > 0
    assert stack.client.get(task["result_url"]).status_code == 409 and stack.lines("itsm_incidents.jsonl") == []


def test_bad_input_fails_once_without_retry(stack):
    stack.start_worker("w1")
    stack.send("run-integbad0001", {"case_id": "X", "input": {"alert_id": "ALR-9999"}})
    done = stack.wait_state("run-integbad0001", {"failed"})
    assert done["retries"] == 0 and done["error"].startswith("InputError") and done["run_status"] == "failed"
    assert stack.trace("run-integbad0001") == [] and stack.lines("itsm_incidents.jsonl") == []


def test_the_soft_time_limit_stops_a_run_and_marks_it_failed(stack):
    stack.start_worker("w1", FAKE_LLM_DELAY_MS=1500)
    # Celery sends the limits in the message (the sender's settings win), so set them on the message
    stack.send("run-integslow001", S04, soft_time_limit=2, time_limit=10)
    done = stack.wait_state("run-integslow001", {"failed", "succeeded"})
    assert done["state"] == "failed" and "SoftTimeLimitExceeded" in done["error"]
    assert done["run_status"] == "failed" and stack.lines("itsm_incidents.jsonl") == []
    assert stack.checkpoints("run-integslow001") > 0                       # a later re-send could resume


def test_the_hard_time_limit_kills_the_process_and_marks_the_run_failed(stack):
    stack.start_worker("w1", FAKE_STUCK_NODE="orchestrator.plan")   # ignores the soft limit, like stuck C code
    # the prefork pool arms the hard limit when the soft one fires, so the hard limit must be the larger
    stack.send("run-integhard001", S04, soft_time_limit=2, time_limit=5)
    done = stack.wait_state("run-integhard001", {"failed", "succeeded"}, timeout=60)
    assert done["state"] == done["run_status"] == "failed" and "TimeLimitExceeded" in done["error"]
    assert "killed at the" in stack.worker_log() and stack.lines("itsm_incidents.jsonl") == []
    time.sleep(3)                                                    # no redelivery: the kill was acknowledged
    assert stack.row("run-integhard001")["status"] == "failed" and len(stack.kinds("run-integhard001", "run_start")) == 1
    after = stack.submit(S05, "auto")                                      # the pool replaced the process
    assert stack.wait_state(after["task_id"], {"succeeded"})["state"] == "succeeded"
    assert len(stack.lines("itsm_incidents.jsonl")) == 1


def _children(pid: int) -> list[int]:
    path = Path(f"/proc/{pid}/task/{pid}/children")
    return [int(p) for p in path.read_text().split()] if path.exists() else []


def _after_plan(stack: Stack, run_id: str) -> bool:
    return stack.calls(run_id, "orchestrator.plan") == 1 and any(
        e["kind"] == "model_call" and e["node"].startswith("specialist.") for e in stack.trace(run_id))


def test_a_killed_worker_process_requeues_the_run_and_it_resumes(stack):
    worker = stack.start_worker("w1", FAKE_LLM_DELAY_MS=800, TASK_TIME_LIMIT=20, TASK_SOFT_TIME_LIMIT=18)
    task = stack.submit(S04, "auto")
    wait_for(lambda: _after_plan(stack, task["task_id"]), 60, "plan and a specialist")
    child = wait_for(lambda: _children(worker.pid), 5, "pool process")[0]
    os.kill(child, signal.SIGKILL)                                  # the pool process dies mid-run
    done = stack.wait_state(task["task_id"], {"succeeded"}, timeout=120)
    kinds = [e["kind"] for e in stack.trace(task["task_id"])]
    assert done["state"] == "succeeded" and "resume" in kinds
    assert stack.calls(task["task_id"], "orchestrator.plan") == 1
    assert len(stack.lines("itsm_incidents.jsonl")) == 1 and len(stack.lines("ops_actions.jsonl")) == 1


def test_a_crash_right_after_a_completed_step_resumes_at_the_next_step(stack):
    stack.start_worker("w1", FAKE_DIE_NODE="orchestrator.decide", TASK_TIME_LIMIT=20, TASK_SOFT_TIME_LIMIT=18)
    task = stack.submit(S04, "auto")
    done = stack.wait_state(task["task_id"], {"succeeded", "failed"}, timeout=120)
    resumes = stack.kinds(task["task_id"], "resume")
    assert (done["state"], done["run_status"]) == ("succeeded", "finalized")
    assert len(stack.kinds(task["task_id"], "run_start")) == 2
    # where LangGraph's async checkpoint writes had got to at the kill varies (decide / after gate / after
    # specialists); in every case the finished model work is reused and only decide is asked again
    assert resumes and resumes[0]["from"] != "finished", resumes
    second = stack.trace(task["task_id"])
    second = second[max(i for i, e in enumerate(second) if e["kind"] == "run_start"):]
    assert [e["node"] for e in second if e["kind"] == "model_call"] == ["orchestrator.decide"]
    assert stack.calls(task["task_id"], "orchestrator.plan") == 1
    assert stack.checkpoints(task["task_id"]) == 0
    assert len(stack.lines("itsm_incidents.jsonl")) == 1 and len(stack.lines("ops_actions.jsonl")) == 1


def test_a_run_that_kills_its_worker_every_time_ends_failed_after_max_starts(stack):
    stack.start_worker("w1", FAKE_DIE_NODE="orchestrator.decide", FAKE_DIE_TIMES=99, MAX_RUN_STARTS=3, LOCK_TTL=3)
    task = stack.submit(S04, "auto")
    done = stack.wait_state(task["task_id"], {"succeeded", "failed"}, timeout=120)
    assert (done["state"], done["run_status"]) == ("failed", "failed") and "TooManyStarts" in done["error"]
    assert len(stack.kinds(task["task_id"], "run_start")) == 3 and len(stack.kinds(task["task_id"], "gave_up")) == 1
    assert stack.worker_log().count("exited with 'exitcode 137'") == 3
    assert stack.checkpoints(task["task_id"]) > 0                    # kept for whoever looks into it
    assert stack.lines("itsm_incidents.jsonl") == [] and stack.lines("ops_actions.jsonl") == []
    time.sleep(5)                                                    # acked: no further delivery
    assert stack.row(task["task_id"])["status"] == "failed" and len(stack.kinds(task["task_id"], "gave_up")) == 1


def test_a_lost_worker_is_recovered_by_another_worker(stack):
    a = stack.start_worker("wa", FAKE_LLM_DELAY_MS=800, TASK_TIME_LIMIT=20, TASK_SOFT_TIME_LIMIT=18,
                           BROKER_VISIBILITY_TIMEOUT=10)
    task = stack.submit(S04, "auto")
    wait_for(lambda: _after_plan(stack, task["task_id"]), 60, "plan and a specialist")
    os.killpg(a.pid, signal.SIGKILL)                                # the whole worker is gone, message unacked
    a.wait(10)
    stack.start_worker("wb", FAKE_LLM_DELAY_MS=800, TASK_TIME_LIMIT=20, TASK_SOFT_TIME_LIMIT=18,
                       BROKER_VISIBILITY_TIMEOUT=10)
    done = stack.wait_state(task["task_id"], {"succeeded"}, timeout=180)
    assert done["state"] == "succeeded" and "resume" in [e["kind"] for e in stack.trace(task["task_id"])]
    assert stack.calls(task["task_id"], "orchestrator.plan") == 1
    assert len(stack.lines("itsm_incidents.jsonl")) == 1


def test_the_same_run_delivered_twice_executes_once(stack):
    limits = {"FAKE_LLM_DELAY_MS": 300, "TASK_TIME_LIMIT": 20, "TASK_SOFT_TIME_LIMIT": 18}
    stack.start_worker("w1", **limits)
    stack.start_worker("w2", **limits)
    stack.send("run-integdup0001", S05)
    tasks.run_case.apply_async(("run-integdup0001", S05, "auto"), task_id="run-integdup0001")   # same run again
    stack.wait_state("run-integdup0001", {"succeeded"})
    wait_for(lambda: stack.worker_log().count("run run-integdup0001 -> finalized") == 2, 90,
             "both deliveries handled")
    assert [e["kind"] for e in stack.trace("run-integdup0001")].count("run_start") == 1
    assert len(stack.lines("itsm_incidents.jsonl")) == 1


def test_simultaneous_duplicate_submits_make_one_run(stack):
    stack.start_worker("w1", FAKE_LLM_DELAY_MS=100)
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda _: stack.client.post("/api/runs", json={"case": S05, "mode": "auto"}),
                                range(8)))
    assert sorted(r.status_code for r in replies) == [200] * 7 + [202]
    run_id = {r.json()["task_id"] for r in replies}.pop()
    assert stack.wait_state(run_id, {"succeeded"})["state"] == "succeeded"
    assert len(stack.kinds(run_id, "run_start")) == 1 and len(stack.lines("itsm_incidents.jsonl")) == 1


def test_a_stale_worker_cannot_commit_after_its_lock_expired_and_another_took_over(stack):
    stack.start_worker("wa", FAKE_LLM_DELAY_MS=2000, LOCK_TTL=4, TASK_TIME_LIMIT=60, TASK_SOFT_TIME_LIMIT=55)
    task = stack.submit(S04, "auto")
    run_id = task["task_id"]
    wait_for(lambda: "run_start" in [e["kind"] for e in stack.trace(run_id)], 30, "worker A to start")
    stack.start_worker("wb", FAKE_LLM_DELAY_MS=200, TASK_TIME_LIMIT=60, TASK_SOFT_TIME_LIMIT=55)
    wait_for(lambda: not stack.redis.exists(tasks.lock_key(run_id)), 30, "A's lock to expire while A runs")
    assert stack.row(run_id)["status"] == "running"
    tasks.run_case.apply_async((run_id, S04, "auto"), task_id=run_id)        # redelivered: B takes it over
    stack.wait_state(run_id, {"succeeded"}, timeout=60)
    wait_for(lambda: "no longer running under this owner" in stack.worker_log("wa"), 60, "A's refused commit")
    assert f"run {run_id} -> finalized" in stack.worker_log("wb")
    assert stack.calls(run_id, "orchestrator.plan") == 1                    # B resumed A's checkpoint
    assert len(stack.lines("itsm_incidents.jsonl")) == 1 and len(stack.lines("ops_actions.jsonl")) == 1
    assert stack.row(run_id)["status"] == "finalized" and not stack.redis.exists(tasks.lock_key(run_id))


def test_distinct_runs_progress_concurrently_without_corrupting_shared_state(stack):
    stack.start_worker("w1", concurrency=2, FAKE_LLM_DELAY_MS=600)
    stack.start_worker("w2", concurrency=2, FAKE_LLM_DELAY_MS=600)
    ids = [stack.submit(case, "auto")["task_id"] for case in CASES[:8]]
    views = [stack.wait_state(i, {"succeeded", "failed"}, timeout=120) for i in ids]
    assert [v["state"] for v in views] == ["succeeded"] * 8, views
    tickets, actions = stack.lines("itsm_incidents.jsonl"), stack.lines("ops_actions.jsonl")
    assert sorted(t["run_id"] for t in tickets) == sorted(ids)               # one ticket per run, none torn
    events = [e["event_id"] for e in tickets + actions]
    assert len(events) == len(set(events)) and {a["trace_id"] for a in actions} <= set(ids)
    spans = [(stack.kinds(i, "run_start")[0]["ts"], stack.row(i)["updated_at"]) for i in ids]
    assert any(a[0] < b[1] and b[0] < a[1] for n, a in enumerate(spans) for b in spans[n + 1:]), spans
    assert "-> finalized" in stack.worker_log("w1") and "-> finalized" in stack.worker_log("w2")


def test_a_message_redis_lost_is_re_sent_by_the_recovery_sweep(stack):
    task = stack.submit(S05, "auto")                                          # no worker yet
    assert stack.redis.llen("celery") == 1
    stack.redis.delete("celery")                                             # Redis loses the message
    with stack.rt._db() as db:
        db.execute("UPDATE runs SET updated_at='2000-01-01T00:00:00+00:00' WHERE run_id=?", (task["task_id"],))
    assert stack.state(task["task_id"])["state"] == "queued"                 # still visible, not silently gone
    stack.start_worker("w1", RECOVERY_STALE_S=1, RECOVERY_SWEEP_S=2)
    assert stack.wait_state(task["task_id"], {"succeeded"}, timeout=60)["state"] == "succeeded"
    assert "recovery sweep re-sent 1 run(s)" in stack.worker_log()
    assert len(stack.kinds(task["task_id"], "run_start")) == 1 and len(stack.lines("itsm_incidents.jsonl")) == 1
