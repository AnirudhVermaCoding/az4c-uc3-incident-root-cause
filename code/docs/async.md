# Async job path: FastAPI + Celery + Redis

The CLI (`python -m app run|eval|approve`) is unchanged and still runs a case in the calling process. The job path
is an addition for callers who should not wait for an LLM workflow: they submit a case, get **202** with a task id
straight away, and poll for the state and the result. Celery workers run the same `Runtime.run` and LangGraph graph.

```mermaid
flowchart LR
    C[client] -->|"POST /api/runs"| API["FastAPI (app/api.py)<br/>uvicorn x API_WORKERS"]
    API -->|"202 {task_id}"| C
    API -->|"SET NX idempotency key<br/>enqueue run_case(run_id)"| R[("Redis<br/>broker · results · locks · keys")]
    API -->|"record run (queued) before enqueue"| DB
    R --> W["Celery workers (app/tasks.py)<br/>--scale worker=N"]
    W -->|"lock uc3:lock:run_id"| R
    W --> RT["Runtime.run(run_id, owner, checkpointer)<br/>IncidentDesk LangGraph"]
    RT --> DB[("out/workflow.sqlite<br/>runs (status, owner) + outbox")]
    RT --> CP[("out/checkpoints.sqlite<br/>LangGraph SqliteSaver")]
    DB -->|"outbox replay (one writer)"| MS["mock_system/*.jsonl"]
    W -.->|"recovery sweep: re-send<br/>unfinished, unlocked runs"| R
    C -->|"GET /api/tasks/{id}[/result]"| API
    API -->|"state = runs row<br/>(+ Celery error text)"| DB
    UI["approval screen / approve CLI"] --> DB
```

## Endpoints

| Method and path | Answer |
| --- | --- |
| `POST /api/runs` body `{"case": {...}, "mode": "await"\|"auto"\|"plain"}` | **202** `{task_id, run_id, duplicate:false, status_url, result_url}`. **200** with the first task and `duplicate:true` for a repeat (same `Idempotency-Key` header, or the same case and mode when there is no header) within `IDEMPOTENCY_TTL_S`, whatever state that run is in (a failed run needs a fresh key to run again). **422** for a bad case or unknown alert (checked before queueing). **503** with `Retry-After: 5` when Redis or the broker refuses: nothing is recorded or queued, so the client retries. Default mode is `await`: rollback, revert and restart wait for a human. |
| `GET /api/tasks/{id}` | `state` is one of `queued`, `running`, `retrying`, `awaiting_approval`, `succeeded`, `rejected`, `failed`, read from the run row (it survives a Redis outage), plus `run_status`, `celery_state`, `retries` and `error` from the result backend (`null` while Redis is down). **404** for an unknown id. |
| `GET /api/tasks/{id}/result` | **200** the result JSON once finalized; **202** while queued, running or retrying; **409** with the state when it awaits approval, was rejected or failed. |
| `GET /api/health` | Readiness: Redis ping, queue depth, worker count. **503** when Redis does not answer (the compose healthcheck uses it). |

The task id is the run id, so the trace (`out/traces/<run_id>.jsonl`), the approval screen and
`python -m app approve <run_id>` all use the same id. Approval stays on the screen and the CLI: it calls no model.

## Delivery and failure semantics

Celery delivers at least once. These pieces make the effect happen once:

| Piece | Stops |
| --- | --- |
| Per-run Redis lock `uc3:lock:<run_id>` (TTL = hard time limit + 5 s), released by compare-and-delete under `WATCH` | two workers running the same run at once (redelivery while the first holder is alive). The second gets `RunBusy` and retries after the lock's TTL. A worker never deletes a lock it no longer holds. |
| Owner token on the run row (`runs.owner`, one per delivery) | a stale worker writing after its lock expired. Every delivery claims the row with its own token; the pending write and the finalize are `UPDATE ... WHERE status=? AND owner=?`, so once another delivery has claimed the run the old one gets `StaleRun`, writes nothing and ends as `superseded`. Approvals use the same fencing. |
| The run row's status (`Runtime.run(run_id=...)`) | a repeat delivery of a finalized, pending or rejected run: it returns the stored status, finishes any outbox lines or result file a crash left, and runs nothing. `queued`, `running`, `retrying` and `failed` are claimed and continue. |
| LangGraph checkpoint per run (`out/checkpoints.sqlite`, thread id = run id) | redoing finished nodes: a retried or redelivered run continues after the last saved node. Deleted once the run is decided; kept for a failed run. A process killed after a node's writes were saved but before its step was committed leaves a checkpoint with no `next` node; that is resumed too (it used to be read as "finished" and fail with `KeyError: 'proposal'`). |
| One budget per run | a retry storm spending past the caps: model calls, tool calls, tokens and 429s of earlier attempts are counted from the run's trace and carried into the next attempt's `Budget` (logged as `budget_carried`). The wall clock is per attempt and bounded by the time limits. |
| Outbox `event_id` + one writer lock on replay | a second ticket or action line. Replay holds SQLite's write lock from read to mark, so concurrent workers cannot append the same event twice (the old code could: 41 lines for 40 events with 4 processes). |
| Result file written under the finalize lock, before `COMMIT` | a committed run without its result file. A crash before the commit leaves the run unfinalized (its retry rewrites the file); a crash after it leaves only outbox lines, which the next replay (any worker start, any finalize, a redelivery, a repeat approve) appends. |
| Run recorded before enqueue + recovery sweep | a run silently stranded by a lost message. The API writes the `queued` row before it touches the broker; each worker host runs a sweep every `RECOVERY_SWEEP_S` (one worker per interval) that re-sends queue-owned runs left `queued`, `running` or `retrying` for `RECOVERY_STALE_S` with no lock held. A re-send of a live run is a no-op. CLI runs are never swept. |
| Approval claim recovery | a run stuck in `approving` because the approving process died: after 60 s the claim lapses and the run is back on the screen. A slow approver whose claim lapsed and was taken over is fenced out and told to reload. |

| Setting | Value | Why |
| --- | --- | --- |
| `task_acks_late`, `task_reject_on_worker_lost` | on | a crash or a killed process requeues the run instead of losing it |
| `worker_prefetch_multiplier` | 1 | runs are long; a worker holds one at a time |
| Retries | `sqlite3.OperationalError`, Redis connection/timeout errors; exponential backoff base 2 s, max 120 s, full jitter, 4 retries | transient infrastructure faults. The run row shows `retrying` between attempts and `failed` once they are used up. Model-call retries (Retry-After, fallback model) already live in `llm.py`, and transient model failures become a policy escalation, not a task failure. |
| Not retried | `InputError`, `ConfigError`, non-transient `LLMError`, soft and hard time limits | retrying cannot fix them; the run is marked `failed` |
| `task_soft_time_limit` / `task_time_limit` | 300 s / 330 s | the run `Budget` already stops at 240 s; the soft limit raises in the task (run marked failed), the hard limit kills the process and the worker's main process marks the run failed (only if no newer delivery has claimed it since). Both are final: not retried, the message is acknowledged. **Keep the hard limit above the soft one**: the prefork pool arms the hard limit only when the soft one fires, so a hard limit below the soft one is never enforced (seen in QA: `soft=60, hard=3` ran 7 s to completion). |
| `LOCK_TTL` | hard limit + 5 s | the lock outlives any live holder; owner fencing covers the case where it does not |
| Broker `visibility_timeout` | 900 s | longer than the hard limit, so a live task is not handed to a second worker |
| `MAX_RUN_STARTS` | 8 (retries + 4) | how many times one run may start. `task_reject_on_worker_lost` requeues a run whose process died, which would loop forever for a run that kills its process every time (out of memory in one step, say). Every start is a `run_start` line in the run's trace; the delivery that finds the cap reached logs `gave_up`, marks the run `failed` (error `TooManyStarts`), keeps the checkpoint and acknowledges the message. |
| `RECOVERY_SWEEP_S` / `RECOVERY_STALE_S` | 60 s / 900 s | how often to look for lost runs, and how long a run may sit untouched before it counts as lost |

## Run it

```powershell
cd code
docker compose up -d --build                     # redis, api, worker, flower, dashboard
docker compose up -d --scale worker=4            # more workers, same API
```

Ports are published on 127.0.0.1 only: API `API_PORT` (8000), approval screen `DASHBOARD_PORT` (8765), Flower
`FLOWER_PORT` (5555). Redis is not published. `out/` (SQLite) is a named volume because SQLite locking over a
Windows bind mount is unreliable; `mock_system/` is bind-mounted so records land in the repository.

Without Docker: `pip install -r requirements-async.txt`, a local Redis, then
`uvicorn app.api:app --port 8000` and `celery -A app.tasks worker` (`--pool=solo` on Windows, which has no time
limits).

Monitoring: Flower (workers, task states, retries, runtimes), `GET /api/health`, worker logs with the task id on
every line, and the per-run trace files.

Celery sends the time limits inside each message, taken from the **sender's** settings. Keep `TASK_*` the same for
the API and the workers (compose does); a worker's own value does not override the message.

## Tests (QA pass, 16 Dec 2026)

The counts in this table were measured before `tests/test_decide.py` (197 tests) was added in `49c4ebc`.
Re-run on `49c4ebc` on 17 Dec, with keys blank and no provider reachable: offline with `requirements-async.txt`
**329 passed**, 1 skipped; a fresh clone with `requirements.txt` only **302 passed**, 3 skipped; integration in
the sealed compose stack **17 passed**.

| Suite | Where | Result |
| --- | --- | --- |
| Offline, with `requirements-async.txt` | Windows, Python 3.12, keys unset | **133 passed**, 1 skipped (the integration module) |
| Offline, fresh venv from `requirements.txt` only | same; no redis, celery, fastapi or checkpoint package installed | **105 passed**, 3 skipped (`test_api`, `test_checkpoint`, integration skip cleanly); the CLI tests (`run`, `eval`, `approve`, exit code 2 on bad input) pass |
| Offline, the original project venv | same | **110 passed**, 2 skipped |
| Integration (`docker compose ... --profile test run --rm tests`) | Linux containers, Redis 7, real `celery worker` processes, sealed network | **17 passed** |

Offline (fakeredis, eager Celery, threads): 202/200/422/404/409/503 answers; status read from the run row (correct
while Redis is down); `retrying` between attempts and `failed` once retries run out; one cumulative budget across
retries (a retried run that already spent the 12-call cap makes no new call); a stale worker cannot commit after its
lock is taken over; lock release never deletes another worker's lock; 8 simultaneous duplicate submits make one run;
a broker refusal is 503 and forgets the submission; a submit that died before enqueue is re-sent by the sweep, which
skips locked runs and CLI runs; a hard-limit kill fails the run but not a newer claim; checkpoint resume after a
crash at `decide`, after a crash between a node's writes and its commit, and between two `decide` attempts
(`test_checkpoint.py`); awaiting runs stay pending across redelivery and restart; concurrent approve/approve and
approve/reject decide once; crashes while writing the result file, after the commit and before the mock writes, and
in the middle of an approval are each completed exactly once; a dead approver's claim lapses; a live one is not
taken over; a slow approver whose claim was recovered cannot commit (`test_recovery.py`).

Integration (real Redis, real workers): submit returns at once and the result equals a direct run; `await` pauses
with no writes, survives a redelivery and a worker restart, and is rejected through the approval screen with
nothing written; transient faults retry and resume after `plan`; retry exhaustion ends `failed` with no ticket; bad
input fails once with no retry; the soft limit and the hard limit (a call that swallows the soft limit) both end
`failed`, once, with no ticket; a pool process killed (`os._exit(137)`) right after `gate` completed is requeued,
resumes, and only `decide` is asked again; a run whose process dies at `decide` every time ends `failed` after 3
starts (`MAX_RUN_STARTS=3`) with no ticket and no further delivery; a SIGKILLed pool process and a SIGKILLed whole
worker are recovered;
simultaneous duplicate submits and the same run delivered to two workers run once; a worker whose lock expired
mid-run is superseded by the taker and writes nothing (one ticket, one action); 8 distinct runs on 2 × 2 slots
overlap in time and each write one ticket; a run whose message was deleted from Redis is re-sent by the sweep.

### Compose QA (sealed stack, non-default ports)

`API_PORT=8100 DASHBOARD_PORT=8767 FLOWER_PORT=5556 docker compose -p uc3qa -f docker-compose.yml -f
docker-compose.qa.yml up -d --scale worker=2`, test double with 1 s per call:

| Check | Result |
| --- | --- |
| Health | redis, api, dashboard, both workers `healthy` within 45 s; ports bound to 127.0.0.1 only; another project's Redis on 6379 untouched |
| Redis stopped | `POST` → **503** with `Retry-After: 5` and nothing queued; `GET /api/tasks/<id>` → 200 from the run row; `/api/health` → 503. After `start redis`: health 200, the refused submit retried with the same key runs once (1 ticket, 1 action) |
| Both workers SIGKILLed mid-run, then started | the run resumed after `specialists` and succeeded (67 s with a 30 s visibility timeout): 2 starts, 1 ticket, 1 action |
| Graceful worker restart mid-run | succeeded, 1 ticket, 1 action |
| API restart | every run's state unchanged |
| Approval screen (browser) | approve → API `succeeded`, result 200, 1 ticket + 1 action; reject → API `rejected`, result 409, nothing written |
| Two decisions at once on the screen | approve/approve, approve/reject, reject/approve: one 200 and one 409 each time, one outcome, at most 1 ticket + 1 action |

### Zero provider calls

QA spent no provider budget. Every QA process ran with `GROQ_API_KEY` and `GEMINI_API_KEY` unset (host: `env -u`,
and no `code/.env` in the worktree) or empty (`docker-compose.qa.yml`), and with
`APP_LLM_FACTORY=tests.doubles:env_factory`, so the worker never builds the real client. The overlay puts redis,
workers and the test runner on an `internal: true` network with no route out (from a worker, `api.groq.com` does
not resolve and `1.1.1.1:443` is unreachable); only the API, screen and Flower also join the default network to
publish their loopback ports. The offline suite's `conftest.py` fails any test that reaches the network. Every
trace's `model_call` comes from the test double.

## Benchmarks (16 Dec 2026, test double, no provider calls)

Setup: Docker Desktop (WSL2, 16 vCPU), compose stack, `FAKE_LLM_DELAY_MS=300` per model call (a run makes 4–6
calls), 2 uvicorn processes. Each burst submits 48 runs (the 23 authored cases, cycled) from 32 client threads with
unique `Idempotency-Key`s, then polls to completion; a side thread probes `GET /api/tasks/<id>` every 200 ms.
**Before** is the same API with `CELERY_TASK_ALWAYS_EAGER=1`: the workflow runs inside the request, which is what a
synchronous endpoint does. Two bursts per setting: *a* right after the containers start (cold), *b* warm. Raw JSON
in `out/bench/` (`python tests/bench_async.py --label ...`).

| Setting | Run slots | POST p50 / p95 | Status probe p50 / p95 | End-to-end p50 / p95 | Runs/min |
| --- | --- | --- | --- | --- | --- |
| Before, inline, a | thread pool | 5,882 / 11,765 ms | 7 / 16 ms | 5.9 / 11.8 s | 236 |
| Before, inline, b | thread pool | 3,501 / 5,947 ms | 8 / 14 ms | 3.5 / 5.9 s | 393 |
| After, 1 worker × 2, a | 2 | 336 / 511 ms | 8 / 33 ms | 32.2 / 54.5 s | 51 |
| After, 1 worker × 2, b | 2 | 124 / 192 ms | 7 / 32 ms | 26.2 / 45.2 s | 61 |
| After, 4 workers × 2, a | 8 | 406 / 626 ms | 11 / 46 ms | 12.7 / 19.7 s | 144 |
| After, 4 workers × 2, b | 8 | 88 / 121 ms | 8 / 44 ms | 9.2 / 16.4 s | 173 |
| After, 8 workers × 4, a | 32 | 400 / 626 ms | 11 / 71 ms | 8.7 / 11.5 s | 237 |
| After, 8 workers × 4, b | 32 | 134 / 269 ms | 15 / 62 ms | 9.0 / 12.1 s | 223 |

One client, 12 runs: inline POST p50 / p95 **1,821 / 2,255 ms** (the whole run); queued POST **17 / 32 ms**
(8 workers × 4; end-to-end 2.9 / 3.4 s including the 50 ms poll and the queue hop).

Across all bursts, 504 finished runs wrote exactly 504 tickets and 294 actions, every `event_id` unique.

What this shows:
- **The request is off the critical path.** Submitting takes 17 ms unloaded and about 90–130 ms warm under a
  32-client burst, against 1.8 s unloaded and 3.5–5.9 s loaded inline. Status reads stay fast in both.
- **Throughput follows worker slots.** 2 → 8 → 32 slots gave 61 → 173 → about 230 runs/min. Scaling is
  sub-linear above 8 slots: every run serializes on SQLite's single writer (run rows, outbox) on one volume.
- **Inline looked faster here, and that is misleading.** FastAPI ran all 32 clients' runs at once in its thread
  pool (40 threads per process) because the test double only sleeps. Each of those holds an HTTP connection for the whole run (real runs:
  seconds to minutes, 240 s budget), is lost if the API restarts or a proxy times out, and cannot be scaled apart
  from the API. With real models, the provider's rate limit is the ceiling (the 15 Dec eval met 57 × 429 over 23
  cases), so a bounded number of worker slots is the right throttle.
- The *a* rows include cold start (each uvicorn process builds its `Runtime`; first Redis connections).

## Live check (one run, real Groq)

`samples/UC3-S04.json` through the stack (`mode=auto`, 1 worker, the real `LLM` client): POST **202 in 111 ms**,
`running` → `succeeded` in **5.1 s**, 5 model calls (gpt-oss-120b / gpt-oss-20b), 6,710 tokens, no 429s. The result
matches `samples/expected/UC3-S04.json`: `revert_config`, `CONFIG_CHANGE`, `inventory-service`, `CHG-7021`,
`needs_human` true. One ticket and one action written. No live eval was run; the published scores in the README
remain the 15 Dec results.

## Limitations

- **One host.** Workers, API and approval screen share `out/` (SQLite run store, checkpoints) and `mock_system/`
  through a volume. Several hosts would need the run store in a server database and the mock records behind a
  service.
- **One API container.** `API_WORKERS` scales uvicorn processes inside it; several API containers need a reverse
  proxy, which is not included.
- **No authentication** on the job API; publish on loopback only.
- **The wall-clock budget is per attempt.** Model calls, tool calls, tokens and 429s carry over between attempts;
  the 240 s clock restarts, bounded by the time limits and 4 retries.
- **Lock TTL.** After a worker dies holding a run, the run waits up to the hard time limit + 5 s (335 s by default)
  before another worker takes it over. Lowering `TASK_TIME_LIMIT` shortens this.
- **Idempotency window.** Without an `Idempotency-Key`, the same case and mode within `IDEMPOTENCY_TTL_S` returns
  the first task; send a fresh key to run it again. A submit that died between storing the key and queueing is
  re-sent by the recovery sweep after `RECOVERY_STALE_S` (15 min by default), not at once.
- **The start cap counts every start.** Transient retries, lost-worker redeliveries and sweep re-sends share
  `MAX_RUN_STARTS` (8), so a run that used its 4 retries can survive only 3 process deaths. A process that dies
  while writing a trace line can tear that line, and the start it records is then not counted.
- **A broker restart redelivers unacknowledged messages** older than the visibility timeout; the lock and the run
  row absorb these (seen in QA as `busy` then a duplicate no-op), but they cost a worker slot for a moment.
- **An approval claim lapses after 60 s.** An approval slower than that (a stalled mock-system write) can be taken
  over; the slow one is then refused with "reload" and writes nothing.
- **Native Windows workers** need `--pool=solo`, which ignores time limits.
- **Benchmarks use a test double.** Real model latency and rate limits were measured on one live run only.
