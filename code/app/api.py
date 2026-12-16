"""Job API: POST a case and get 202 with a task id at once; a Celery worker (app/tasks.py) runs the workflow.

    uvicorn app.api:app --host 127.0.0.1 --port 8000

No authentication: publish it on the loopback address only. Approval stays on the approval screen and the CLI.
"""
from __future__ import annotations

import logging
import os
import uuid
from typing import Any, Literal

import redis
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .domain import Case
from .runtime import sha
from .tasks import celery, out_path, redis_client, run_case, runtime

IDEMPOTENCY_TTL = int(os.environ.get("IDEMPOTENCY_TTL_S") or 3600)
VIEW = {"queued": "queued", "running": "running", "retrying": "retrying", "failed": "failed",
        "pending": "awaiting_approval", "approving": "awaiting_approval", "finalized": "succeeded",
        "rejected": "rejected"}                                    # run row status -> API state
log = logging.getLogger("uc3.api")
app = FastAPI(title="UC3 incident desk job API")


class RunRequest(BaseModel):
    case: dict[str, Any]
    mode: Literal["plain", "auto", "await"] = "await"


def enqueue(run_id: str, case: dict, mode: str) -> None:
    run_case.apply_async((run_id, case, mode), task_id=run_id)


def celery_state(task_id: str) -> tuple[str | None, str | None, int]:
    """(Celery state, error text, retries) from the result backend; (None, None, 0) while Redis is down."""
    try:
        res = run_case.AsyncResult(task_id)
        state = res.state
        error = f"{type(res.result).__name__}: {res.result}" if state in ("FAILURE", "RETRY") and res.result \
            else None
        return state, error, getattr(res, "retries", None) or 0
    except Exception as exc:                # the run row still answers; the error detail waits for Redis
        log.warning("result backend unavailable for %s: %s", task_id, type(exc).__name__)
        return None, None, 0


def links(run_id: str) -> dict[str, str]:
    return {"status_url": f"/api/tasks/{run_id}", "result_url": f"/api/tasks/{run_id}/result"}


@app.post("/api/runs", status_code=202)
def submit(body: RunRequest, response: Response,
           idempotency_key: str | None = Header(default=None, max_length=200)) -> dict[str, Any]:
    rt = runtime()
    try:                                   # reject a bad case here, before it costs a worker or a model call
        rt.pack.alert(Case.model_validate(body.case).alert_id)
    except (ValueError, LookupError) as exc:
        raise HTTPException(422, f"bad case: {exc}") from exc
    key = "uc3:idem:" + sha(idempotency_key if idempotency_key else {"case": body.case, "mode": body.mode})
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    try:
        r = redis_client()
        if not r.set(key, run_id, nx=True, ex=IDEMPOTENCY_TTL):
            existing = r.get(key)
            if existing:
                # Same submission: same run. If its first submit has not recorded the run yet (or died first),
                # record it now; that submit enqueues it, or the recovery sweep re-sends it.
                existing = existing.decode()
                rt.record_queued(existing, body.case, body.mode, out_path(rt, existing))
                response.status_code = 200
                log.info("duplicate submit -> %s", existing)
                return {"task_id": existing, "run_id": existing, "duplicate": True, **links(existing)}
            r.set(key, run_id, ex=IDEMPOTENCY_TTL)                 # expired between SET and GET
    except redis.exceptions.RedisError as exc:
        raise HTTPException(503, f"queue unavailable: {type(exc).__name__}; nothing was queued, retry later",
                            headers={"Retry-After": "5"}) from exc
    rt.record_queued(run_id, body.case, body.mode, out_path(rt, run_id))   # durable before it reaches the broker
    try:
        enqueue(run_id, body.case, body.mode)
    except Exception as exc:               # broker down: forget the run and the key so the client can retry
        rt.forget_queued(run_id)
        try:
            r.delete(key)
        except redis.exceptions.RedisError:
            pass                           # a retry then finds the key, re-records the run, the sweep sends it
        raise HTTPException(503, f"queue unavailable: {type(exc).__name__}; nothing was queued, retry later",
                            headers={"Retry-After": "5"}) from exc
    log.info("queued %s case %s mode %s", run_id, body.case.get("case_id"), body.mode)
    return {"task_id": run_id, "run_id": run_id, "duplicate": False, **links(run_id)}


def task_view(task_id: str) -> dict[str, Any]:
    """The run row is the truth (it survives Redis); Celery adds the error text and the retry count."""
    run = runtime().get(task_id)
    if run is None:
        raise HTTPException(404, f"unknown task {task_id}")
    state, error, retries = celery_state(task_id)
    view = VIEW[run["status"]]
    return {"task_id": task_id, "run_id": task_id, "state": view, "run_status": run["status"], "celery_state": state,
            "retries": retries, "error": error if view in ("failed", "retrying") else None,
            "case_id": run["case_id"], "updated_at": run["updated_at"], **links(task_id)}


@app.get("/api/tasks/{task_id}")
def status(task_id: str) -> dict[str, Any]:
    return task_view(task_id)


@app.get("/api/tasks/{task_id}/result")
def result(task_id: str) -> JSONResponse:
    view = task_view(task_id)
    if view["state"] == "succeeded":
        return JSONResponse(runtime().get(task_id)["result"])
    if view["state"] in ("queued", "running", "retrying"):
        return JSONResponse(view, status_code=202)
    if view["state"] == "awaiting_approval":
        view["hint"] = f"approve on the approval screen or: python -m app approve {task_id} --action approve|reject"
    return JSONResponse(view, status_code=409)                     # awaiting_approval, rejected, failed


@app.get("/api/health")
def health() -> JSONResponse:
    try:
        r = redis_client()
        r.ping()
        depth = r.llen("celery")
    except Exception as exc:
        return JSONResponse({"ok": False, "redis": f"{type(exc).__name__}: {exc}"}, status_code=503)
    workers = len(celery.control.ping(timeout=1.0) or []) if not celery.conf.task_always_eager else 0
    return JSONResponse({"ok": True, "redis": "ok", "queue_depth": depth, "workers": workers,
                         "eager": bool(celery.conf.task_always_eager)})


@app.exception_handler(Exception)
def unexpected(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error on %s", request.url.path)
    return JSONResponse({"error": f"unexpected error: {type(exc).__name__}"}, status_code=500)
