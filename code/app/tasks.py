"""Celery side of the job API: one task runs one case through Runtime.run, off the request path.

    celery -A app.tasks worker --loglevel=INFO            # Linux / Docker (prefork)
    celery -A app.tasks worker --pool=solo                # native Windows: no time limits on this pool

Delivery is at least once (late ack, requeue on a lost worker). The effect still happens once: a per-run Redis
lock stops two workers running the same run, the run row's owner token fences out a worker whose lock expired,
the row's status turns a repeat into a no-op, the LangGraph checkpoint lets a retry continue after the last
finished node, and the outbox de-duplicates by event_id. A periodic sweep re-sends queue-owned runs that no
worker holds and nothing has touched for RECOVERY_STALE_S (a message Redis lost).
"""
from __future__ import annotations

import importlib
import logging
import os
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import redis
from celery import Celery, Task
from celery.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded
from celery.signals import worker_ready
from celery.utils.log import get_task_logger
from celery.utils.time import get_exponential_backoff_interval

from .runtime import CODE_DIR, REPO_DIR, Runtime, StaleRun, TooManyStarts

REDIS_URL = os.environ.get("REDIS_URL") or "redis://localhost:6379/0"
SOFT_LIMIT = int(os.environ.get("TASK_SOFT_TIME_LIMIT") or 300)   # the run Budget already stops at 240 s
HARD_LIMIT = int(os.environ.get("TASK_TIME_LIMIT") or 330)
LOCK_TTL = int(os.environ.get("LOCK_TTL") or HARD_LIMIT + 5)      # outlives the hard limit; fencing covers less
MAX_RETRIES = 4
# every start counts: retries, redeliveries after a lost worker, sweep re-sends. Bounds a run that kills its process
MAX_STARTS = int(os.environ.get("MAX_RUN_STARTS") or MAX_RETRIES + 4)
SWEEP_S = int(os.environ.get("RECOVERY_SWEEP_S") or 60)
STALE_S = int(os.environ.get("RECOVERY_STALE_S") or 900)
TRANSIENT = (sqlite3.OperationalError, redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)

celery = Celery("uc3", broker=REDIS_URL, backend=os.environ.get("CELERY_RESULT_BACKEND") or REDIS_URL)
celery.conf.update(
    task_serializer="json", result_serializer="json", accept_content=["json"],
    task_acks_late=True,                 # ack after the run, so a crash mid-run redelivers it
    task_reject_on_worker_lost=True,     # a killed worker process requeues its task
    worker_prefetch_multiplier=1,        # runs are long: take one at a time
    task_track_started=True, result_extended=True, result_expires=86400,
    task_soft_time_limit=SOFT_LIMIT, task_time_limit=HARD_LIMIT,
    broker_transport_options={"visibility_timeout": int(os.environ.get("BROKER_VISIBILITY_TIMEOUT") or 900)},
    broker_connection_retry_on_startup=True,
    task_always_eager=os.environ.get("CELERY_TASK_ALWAYS_EAGER") == "1",   # benchmark baseline: run inline
    task_store_eager_result=True,
)
log = get_task_logger(__name__)
logging.basicConfig(level=os.environ.get("LOG_LEVEL") or "INFO",
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")


class RunBusy(RuntimeError):
    """Another worker holds this run's lock."""


_runtime: Runtime | None = None
_redis: redis.Redis | None = None


def llm_factory() -> Callable | None:
    """APP_LLM_FACTORY=module:function swaps in a test double (tests/doubles.py:env_factory). Default: real LLM."""
    spec = os.environ.get("APP_LLM_FACTORY")
    if not spec:
        return None
    module, _, name = spec.partition(":")
    return getattr(importlib.import_module(module), name)()


def runtime() -> Runtime:
    global _runtime
    if _runtime is None:                 # once per process (after the prefork fork)
        _runtime = Runtime(Path(os.environ.get("DATA_DIR") or REPO_DIR),
                           out_dir=Path(os.environ.get("OUT_DIR") or CODE_DIR / "out"),
                           mock_dir=Path(os.environ.get("MOCK_DIR") or REPO_DIR / "mock_system"),
                           llm_factory=llm_factory(), echo=log.info)
    return _runtime


def redis_client() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(REDIS_URL, socket_timeout=5, socket_connect_timeout=5)
    return _redis


@contextmanager
def checkpointer(out_dir: Path) -> Iterator[Any]:
    from langgraph.checkpoint.sqlite import SqliteSaver
    conn = sqlite3.connect(out_dir / "checkpoints.sqlite", timeout=30, check_same_thread=False)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        saver = SqliteSaver(conn)
        saver.setup()
        yield saver
    finally:
        conn.close()


def lock_key(run_id: str) -> str:
    return f"uc3:lock:{run_id}"


@contextmanager
def run_lock(run_id: str) -> Iterator[None]:
    key, token, r = lock_key(run_id), uuid.uuid4().hex.encode(), redis_client()
    if not r.set(key, token, nx=True, ex=LOCK_TTL):
        raise RunBusy(f"{run_id} is running on another worker")
    try:
        yield
    finally:
        with r.pipeline() as p:              # compare-and-delete under WATCH: never removes another worker's lock
            try:
                p.watch(key)
                if p.get(key) == token:
                    p.multi()
                    p.delete(key)
                    p.execute()
                else:
                    log.warning("run %s: lock expired or was taken over before release; left alone", run_id)
            except redis.exceptions.WatchError:
                log.warning("run %s: lock changed hands during release; left alone", run_id)


def out_path(rt: Runtime, run_id: str) -> Path:
    return rt.out_dir / "api" / f"{run_id}.json"


class RunTask(Task):
    def on_failure(self, exc, task_id, args, kwargs, einfo):
        if isinstance(exc, TimeLimitExceeded):   # hard limit: the pool killed the process mid-run (we are the parent)
            run_id = args[0] if args else kwargs["run_id"]
            limit = float(exc.args[0]) if exc.args else HARD_LIMIT
            if runtime().fail_abandoned(run_id, claimed_s_ago=limit - 2):
                log.error("run %s killed at the %ss hard time limit; marked failed", run_id, HARD_LIMIT)


@celery.task(bind=True, base=RunTask, name="uc3.run_case", max_retries=MAX_RETRIES)
def run_case(self, run_id: str, case: dict[str, Any], mode: str = "await") -> dict[str, Any]:
    """InputError, ConfigError and time limits are final; TRANSIENT errors retry with exponential backoff."""
    rt = runtime()
    owner = f"{self.request.id}:{self.request.retries}:{uuid.uuid4().hex[:8]}"     # one per delivery
    log.info("run %s case %s mode %s attempt %d", run_id, case.get("case_id"), mode, self.request.retries + 1)

    def left_as(exc: BaseException) -> str:      # what the run row says while Celery schedules the next attempt
        return "retrying" if isinstance(exc, TRANSIENT) and self.request.retries < MAX_RETRIES else "failed"
    try:
        with run_lock(run_id), checkpointer(rt.out_dir) as saver:
            status = rt.run(case, out_path(rt, run_id), mode, run_id=run_id, checkpointer=saver, owner=owner,
                            on_error=left_as, max_starts=MAX_STARTS)
            if not status.get("duplicate"):
                saver.delete_thread(run_id)          # decided: the checkpoint is no longer needed
    except RunBusy as exc:
        ttl = redis_client().ttl(lock_key(run_id))
        log.warning("run %s busy, retry in %ss", run_id, max(ttl, 1) + 1)
        raise self.retry(exc=exc, countdown=max(ttl, 1) + 1, max_retries=10)
    except StaleRun as exc:
        log.warning("run %s: %s", run_id, exc)    # another delivery owns it now and will decide it
        return {"run_id": run_id, "status": "superseded", "duplicate": True}
    except TooManyStarts as exc:
        log.error("%s", exc)                      # the row is failed and the checkpoint kept; the message is acked
        raise
    except TRANSIENT as exc:
        if self.request.retries >= MAX_RETRIES:
            log.error("run %s failed after %d attempts: %s", run_id, MAX_RETRIES + 1, exc)
            raise                                    # the row stays failed
        rt.set_retrying(run_id, owner)               # a fault after the run's own attempt (finalize, release)
        raise self.retry(exc=exc, countdown=get_exponential_backoff_interval(2, self.request.retries, 120, True))
    except SoftTimeLimitExceeded:
        log.error("run %s hit the %ss soft time limit", run_id, SOFT_LIMIT)   # Runtime.run marked it failed
        raise
    log.info("run %s -> %s", run_id, status["status"])
    return status


def recover() -> list[str]:
    """Re-send queue-owned runs left unfinished with no lock held: a message Redis lost, or a submission whose
    enqueue never happened. A re-send of a live run is harmless (the lock and the row make it a no-op)."""
    rt, r, sent = runtime(), redis_client(), []
    for run in rt.unfinished(STALE_S):
        if r.exists(lock_key(run["run_id"])):
            continue
        run_case.apply_async((run["run_id"], run["case"], run["mode"]), task_id=run["run_id"])
        rt.touch(run["run_id"])
        sent.append(run["run_id"])
    if sent:
        log.warning("recovery sweep re-sent %d run(s): %s", len(sent), ", ".join(sent))
    return sent


@worker_ready.connect
def _start_sweep(sender, **_):
    def sweep():
        try:
            if redis_client().set("uc3:sweep", "1", nx=True, ex=max(SWEEP_S - 1, 1)):   # one worker per interval
                recover()
        except Exception as exc:              # never take the worker down; next interval tries again
            log.warning("recovery sweep skipped: %s", exc)
    sweep()
    sender.timer.call_repeatedly(SWEEP_S, sweep)
