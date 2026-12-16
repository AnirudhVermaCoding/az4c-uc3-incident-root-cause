"""Job API and Celery task, offline: FastAPI TestClient, fakeredis, the task run in-process with Task.apply and the
scripted model double. The real broker, worker processes and time limits are in test_async_integration.py."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
fakeredis = pytest.importorskip("fakeredis")
import redis  # noqa: E402
from celery.exceptions import TimeLimitExceeded  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from kombu.exceptions import OperationalError as BrokerDown  # noqa: E402

import app.api as api  # noqa: E402
import app.tasks as tasks  # noqa: E402
from app.data import DataPack  # noqa: E402
from app.runtime import Runtime, sha  # noqa: E402
from tests.doubles import REPO, SlowFaultyOracle, factory  # noqa: E402

S04 = {"case_id": "UC3-S04", "input": {"alert_id": "ALR-0131"}}      # revert CHG-7021, needs a human
S05 = {"case_id": "UC3-S05", "input": {"alert_id": "ALR-0121"}}      # IP2 escalation, no approval needed
REAL_CELERY_STATE = api.celery_state
LONG_AGO = "2000-01-01T00:00:00+00:00"


def result_state(res) -> tuple:
    return res.state, (f"{type(res.result).__name__}: {res.result}" if res.failed() else None), 0


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    sink: list = []
    oracle = SlowFaultyOracle(DataPack(REPO))
    rt = Runtime(REPO, out_dir=tmp_path / "out", mock_dir=tmp_path / "mock_system",
                 llm_factory=factory(oracle, sink), echo=lambda text: None)
    server = fakeredis.FakeServer()
    monkeypatch.setattr(tasks, "_runtime", rt)
    monkeypatch.setattr(tasks, "_redis", fakeredis.FakeRedis(server=server))
    results: dict = {}
    queued: list = []

    def enqueue(run_id, case, mode):                       # run the task here, as a worker would
        queued.append(run_id)
        if not env_flags.get("hold"):
            results[run_id] = tasks.run_case.apply((run_id, case, mode), task_id=run_id)

    def resend(args, task_id):                             # the recovery sweep's send, run in-process
        results[task_id] = tasks.run_case.apply(args, task_id=task_id)

    env_flags: dict = {}
    monkeypatch.setattr(api, "enqueue", enqueue)
    monkeypatch.setattr(tasks.run_case, "apply_async", resend)
    monkeypatch.setattr(api, "celery_state", lambda task_id: result_state(results[task_id])
                        if task_id in results else ("PENDING", None, 0))
    return type("Env", (), {"rt": rt, "sink": sink, "oracle": oracle, "queued": queued, "flags": env_flags,
                            "client": TestClient(api.app), "results": results, "server": server})


def lines(rt: Runtime, name: str) -> list[dict]:
    path = rt.mock_dir / name
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


def trace(rt: Runtime, run_id: str, kind: str) -> list[dict]:
    path = rt.out_dir / "traces" / f"{run_id}.jsonl"
    return [e for e in map(json.loads, path.read_text().splitlines()) if e["kind"] == kind]


def run_count(rt: Runtime) -> int:
    with rt._db() as db:
        return db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]


def sql(rt: Runtime, statement: str, *args) -> None:
    with rt._db() as db:
        db.execute(statement, args)


def test_submit_answers_202_with_a_task_id_and_the_result_is_served_when_done(env):
    r = env.client.post("/api/runs", json={"case": S05, "mode": "auto"})
    assert r.status_code == 202
    body = r.json()
    assert body["task_id"] == body["run_id"] and body["task_id"].startswith("run-") and body["duplicate"] is False
    assert body["status_url"] == f"/api/tasks/{body['task_id']}"
    status = env.client.get(body["status_url"]).json()
    assert status["state"] == "succeeded" and status["run_status"] == "finalized"
    result = env.client.get(body["result_url"])
    assert result.status_code == 200 and result.json()["trace_id"] == body["run_id"]
    assert result.json()["decision"] == "escalate" and len(lines(env.rt, "itsm_incidents.jsonl")) == 1


def test_a_repeat_submit_returns_the_same_task_and_runs_once(env):
    first = env.client.post("/api/runs", json={"case": S05, "mode": "auto"}).json()
    again = env.client.post("/api/runs", json={"case": S05, "mode": "auto"})
    assert again.status_code == 200 and again.json()["task_id"] == first["task_id"] and again.json()["duplicate"]
    keyed = [env.client.post("/api/runs", json={"case": S04, "mode": mode}, headers={"Idempotency-Key": "k-1"})
             for mode in ("await", "auto")]
    assert [k.status_code for k in keyed] == [202, 200] and keyed[0].json()["task_id"] == keyed[1].json()["task_id"]
    assert len(env.queued) == 2 and len(env.sink) == 2 and len(lines(env.rt, "itsm_incidents.jsonl")) == 1


@pytest.mark.parametrize("case", [{"case_id": "X"}, {"case_id": "X", "input": {"alert_id": "ALR-9999"}},
                                  {"case_id": "bad id!", "input": {"alert_id": "ALR-0131"}}])
def test_a_bad_case_is_refused_before_it_is_queued(env, case):
    r = env.client.post("/api/runs", json={"case": case})
    assert r.status_code == 422 and env.queued == []


def test_unknown_task_is_404(env):
    assert env.client.get("/api/tasks/run-000000000000").status_code == 404
    assert env.client.get("/api/tasks/run-000000000000/result").status_code == 404


def test_queued_then_awaiting_approval_then_approved(env):
    env.flags["hold"] = True                                 # accepted, no worker yet
    body = env.client.post("/api/runs", json={"case": S04}).json()
    assert env.client.get(body["status_url"]).json()["state"] == "queued"
    assert env.client.get(body["result_url"]).status_code == 202
    env.results[body["task_id"]] = tasks.run_case.apply((body["task_id"], S04, "await"), task_id=body["task_id"])
    view = env.client.get(body["result_url"])
    assert view.status_code == 409 and view.json()["state"] == "awaiting_approval" and "approve" in view.json()["hint"]
    assert lines(env.rt, "itsm_incidents.jsonl") == []                       # pending: nothing written
    env.rt.approve(body["task_id"], "approve", reviewer="test")
    done = env.client.get(body["result_url"])
    assert done.status_code == 200 and done.json()["approval"]["status"] == "approved"
    assert len(lines(env.rt, "itsm_incidents.jsonl")) == 1 and len(lines(env.rt, "ops_actions.jsonl")) == 1


def test_retries_show_as_retrying_and_exhaustion_leaves_a_failed_run(env, monkeypatch):
    env.oracle.fail_at, env.oracle.fail_times = "orchestrator.decide", 99
    seen, run = [], env.rt.run

    def spy(*args, **kwargs):                                # the state a client sees the moment an attempt fails
        try:
            return run(*args, **kwargs)
        except Exception:
            seen.append(env.client.get(f"/api/tasks/{kwargs['run_id']}").json()["state"])
            raise
    monkeypatch.setattr(env.rt, "run", spy)
    body = env.client.post("/api/runs", json={"case": S04, "mode": "auto"}).json()
    view = env.client.get(body["status_url"]).json()
    assert seen == ["retrying"] * tasks.MAX_RETRIES + ["failed"]        # never "failed" while a retry is due
    assert view["state"] == view["run_status"] == "failed" and view["error"].startswith("OperationalError")
    assert env.client.get(body["result_url"]).status_code == 409
    carried = [e.get("budget_carried", {}).get("calls", 0) for e in trace(env.rt, body["run_id"], "run_start")]
    assert len(carried) == tasks.MAX_RETRIES + 1 and carried == sorted(set(carried))   # budget grows, never resets
    assert lines(env.rt, "itsm_incidents.jsonl") == [] and lines(env.rt, "ops_actions.jsonl") == []


def test_transient_faults_retry_resume_from_the_checkpoint_and_keep_one_budget(env):
    env.oracle.fail_at, env.oracle.fail_times = "orchestrator.decide", 2
    res = tasks.run_case.apply(("run-retry0000001", S04, "auto"), task_id="run-retry0000001")
    assert res.state == "SUCCESS" and res.result["status"] == "finalized"
    first, *later = env.sink
    assert "orchestrator.plan" in first.nodes and all(l.nodes == ["orchestrator.decide"] for l in later)
    assert len(later) == 2 and len(lines(env.rt, "itsm_incidents.jsonl")) == 1
    made = sum(len(llm.nodes) for llm in env.sink)
    assert res.result["model_calls"] == made == len(first.nodes) + 2      # every attempt's calls, counted once
    assert len(trace(env.rt, "run-retry0000001", "model_call")) == made


def test_a_retried_run_cannot_exceed_the_model_call_cap(env):
    run_id = "run-capped000001"
    path = env.rt.out_dir / "traces" / f"{run_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"kind": "model_call", "status": "ok", "usage": {"total_tokens": 10}}) + "\n"
                            for _ in range(12)))         # earlier attempts already spent the whole cap
    res = tasks.run_case.apply((run_id, S04, "auto"), task_id=run_id)
    assert res.state == "SUCCESS" and env.sink[-1].nodes == []            # no further model call was made
    assert res.result["model_calls"] == 12 and res.result["tokens"] == 120
    assert trace(env.rt, run_id, "agent_failure")                         # fail closed, as a live overrun would


def test_a_run_that_keeps_killing_its_worker_is_failed_after_max_starts(env):
    run_id = "run-crashloop001"
    env.rt.record_queued(run_id, S04, "auto", tasks.out_path(env.rt, run_id))
    sql(env.rt, "UPDATE runs SET status='running', owner='a-process-that-died' WHERE run_id=?", run_id)
    path = env.rt.out_dir / "traces" / f"{run_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((json.dumps({"kind": "run_start"}) + "\n") * tasks.MAX_STARTS)    # every earlier start died
    res = env.results[run_id] = tasks.run_case.apply((run_id, S04, "auto"), task_id=run_id)
    assert res.state == "FAILURE" and f"started {tasks.MAX_STARTS} times" in str(res.result)
    assert env.sink == [] and len(trace(env.rt, run_id, "run_start")) == tasks.MAX_STARTS   # nothing ran
    assert trace(env.rt, run_id, "gave_up")[0]["max_starts"] == tasks.MAX_STARTS
    view = env.client.get(f"/api/tasks/{run_id}").json()
    assert (view["state"], view["run_status"]) == ("failed", "failed") and "TooManyStarts" in view["error"]
    assert not (env.rt.mock_dir / "itsm_incidents.jsonl").exists()
    assert env.rt.unfinished(0) == []                                    # the sweep will not re-send it


def test_a_run_below_max_starts_still_resumes(env):
    run_id = "run-crashloop002"
    path = env.rt.out_dir / "traces" / f"{run_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((json.dumps({"kind": "run_start"}) + "\n") * (tasks.MAX_STARTS - 1))
    assert tasks.run_case.apply((run_id, S04, "auto"), task_id=run_id).result["status"] == "finalized"


def test_a_stale_worker_cannot_commit_after_its_lock_is_taken_over(env):
    run_id, takeover = "run-takeover0001", {}

    def responder(node, messages, tools):
        if node == "orchestrator.decide" and not takeover:
            takeover["started"] = True
            tasks.redis_client().delete(tasks.lock_key(run_id))             # worker A's lock expires mid-run
            takeover["b"] = tasks.run_case.apply((run_id, S04, "auto"), task_id=run_id)   # worker B takes over
        return env.oracle(node, messages, tools)
    env.rt.llm_factory = factory(responder, env.sink)
    a = tasks.run_case.apply((run_id, S04, "auto"), task_id=run_id)
    assert takeover["b"].result["status"] == "finalized" and env.sink[1].nodes[0] == "orchestrator.decide"
    assert a.state == "SUCCESS" and a.result["status"] == "superseded"   # A finished its work but wrote nothing
    assert env.rt.get(run_id)["status"] == "finalized"
    assert len(lines(env.rt, "itsm_incidents.jsonl")) == 1 and len(lines(env.rt, "ops_actions.jsonl")) == 1


def test_lock_release_never_deletes_another_workers_lock(env):
    r = tasks.redis_client()
    with tasks.run_lock("run-lockrelease1"):
        r.set(tasks.lock_key("run-lockrelease1"), b"worker-b", ex=60)   # ours expired and B took it
    assert r.get(tasks.lock_key("run-lockrelease1")) == b"worker-b"
    with tasks.run_lock("run-lockrelease2"):
        assert r.exists(tasks.lock_key("run-lockrelease2"))
    assert not r.exists(tasks.lock_key("run-lockrelease2"))


def test_redis_down_refuses_new_work_and_status_still_answers_from_the_run_store(env, monkeypatch):
    env.flags["hold"] = True
    queued = env.client.post("/api/runs", json={"case": S05, "mode": "auto"}).json()
    env.server.connected = False                             # every Redis command now raises ConnectionError
    r = env.client.post("/api/runs", json={"case": S04})
    assert r.status_code == 503 and "nothing was queued" in r.json()["detail"] and r.headers["retry-after"] == "5"
    assert run_count(env.rt) == 1 and env.queued == [queued["task_id"]]

    def backend_down(task_id):
        raise redis.exceptions.ConnectionError("backend down")
    monkeypatch.setattr(api, "celery_state", REAL_CELERY_STATE)
    monkeypatch.setattr(tasks.run_case, "AsyncResult", backend_down)
    view = env.client.get(queued["status_url"])
    assert view.status_code == 200 and view.json()["state"] == "queued" and view.json()["celery_state"] is None
    assert env.client.get("/api/health").status_code == 503


def test_a_broker_refusal_is_503_and_forgets_the_submission(env, monkeypatch):
    def refuse(run_id, case, mode):
        raise BrokerDown("connection refused")
    monkeypatch.setattr(api, "enqueue", refuse)
    r = env.client.post("/api/runs", json={"case": S05, "mode": "auto"})
    assert r.status_code == 503 and run_count(env.rt) == 0
    monkeypatch.undo()                                       # broker back: the same submission is new again
    monkeypatch.setattr(tasks, "_runtime", env.rt)
    monkeypatch.setattr(tasks, "_redis", fakeredis.FakeRedis(server=env.server))
    monkeypatch.setattr(api, "enqueue", lambda run_id, case, mode: env.queued.append(run_id))
    again = env.client.post("/api/runs", json={"case": S05, "mode": "auto"})
    assert again.status_code == 202 and run_count(env.rt) == 1


def test_simultaneous_duplicate_submits_make_one_run(env):
    env.flags["hold"] = True
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda _: env.client.post("/api/runs", json={"case": S05, "mode": "auto"}),
                                range(8)))
    assert sorted(r.status_code for r in replies) == [200] * 7 + [202]
    assert len({r.json()["task_id"] for r in replies}) == 1 and len(env.queued) == 1 and run_count(env.rt) == 1


def test_a_submit_that_died_before_enqueue_is_recorded_and_the_sweep_sends_it(env):
    tasks.redis_client().set("uc3:idem:" + sha("k-crash"), "run-orphan000001")   # first submit died after SET
    r = env.client.post("/api/runs", json={"case": S05, "mode": "auto"}, headers={"Idempotency-Key": "k-crash"})
    assert r.status_code == 200 and r.json()["task_id"] == "run-orphan000001" and env.queued == []
    assert env.client.get(r.json()["status_url"]).json()["state"] == "queued"
    assert tasks.recover() == []                             # not stale yet
    sql(env.rt, "UPDATE runs SET updated_at=?", LONG_AGO)
    assert tasks.recover() == ["run-orphan000001"]
    assert env.client.get(r.json()["status_url"]).json()["state"] == "succeeded"
    assert tasks.recover() == [] and len(lines(env.rt, "itsm_incidents.jsonl")) == 1


def test_the_sweep_skips_locked_runs_and_never_takes_cli_runs(env):
    env.flags["hold"] = True
    body = env.client.post("/api/runs", json={"case": S05, "mode": "auto"}).json()
    env.rt.run(S04, env.rt.out_dir / "cli.json", "await")             # a CLI run: never queue-owned
    sql(env.rt, "UPDATE runs SET status='running', updated_at=?", LONG_AGO)
    tasks.redis_client().set(tasks.lock_key(body["task_id"]), b"live-worker", ex=60)
    assert tasks.recover() == []
    tasks.redis_client().delete(tasks.lock_key(body["task_id"]))
    assert tasks.recover() == [body["task_id"]]


def test_a_hard_time_limit_kill_marks_the_run_failed_but_not_a_newer_claim(env):
    env.flags["hold"] = True
    body = env.client.post("/api/runs", json={"case": S05, "mode": "auto"}).json()
    run_id = body["task_id"]
    sql(env.rt, "UPDATE runs SET status='running', owner='taken-over-just-now' WHERE run_id=?", run_id)
    tasks.run_case.on_failure(TimeLimitExceeded(330), run_id, (run_id, S05, "auto"), {}, None)
    assert env.client.get(body["status_url"]).json()["state"] == "running"   # a younger claim is someone else's
    sql(env.rt, "UPDATE runs SET owner='killed-child', updated_at=? WHERE run_id=?", LONG_AGO, run_id)
    tasks.run_case.on_failure(TimeLimitExceeded(330), run_id, (run_id, S05, "auto"), {}, None)
    assert env.client.get(body["status_url"]).json()["state"] == "failed"


def test_bad_input_fails_once_without_retry(env):
    res = tasks.run_case.apply(("run-badinput0001", {"case_id": "X", "input": {"alert_id": "ALR-9999"}}, "auto"),
                               task_id="run-badinput0001")
    assert res.state == "FAILURE" and type(res.result).__name__ == "InputError" and env.sink == []
    assert env.rt.get("run-badinput0001")["status"] == "failed"


def test_a_run_locked_by_another_worker_is_not_run_twice(env):
    tasks.redis_client().set("uc3:lock:run-locked000001", "other-worker", ex=60)
    res = tasks.run_case.apply(("run-locked000001", S05, "auto"), task_id="run-locked000001")
    assert res.state == "FAILURE" and type(res.result).__name__ == "RunBusy"
    assert env.sink == [] and env.rt.get("run-locked000001") is None


def test_health_reports_redis_and_queue_depth(env, monkeypatch):
    monkeypatch.setattr(tasks.celery.control, "ping", lambda timeout: [{"w1": "pong"}])
    body = env.client.get("/api/health").json()
    assert body == {"ok": True, "redis": "ok", "queue_depth": 0, "workers": 1, "eager": False}
