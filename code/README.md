# Brightcart UC3: incident root-cause desk

When an alert fires at Brightcart (a fictional online grocer running eight services), the on-call engineer spends
30–60 minutes reading metrics, deployments and config changes before acting, and a checkout outage costs about
₹4 lakh an hour. This system takes one alert, finds the most likely cause with evidence, proposes one fix from
the approved list, and records a ticket and an action in a mock IT service desk. Rollbacks, config reverts and
restarts can wait for the on-call engineer's approval.

- **Demo video (5 min):** [one live S04 run: plan, evidence, approval, saved decision](https://drive.google.com/file/d/1O44l693z01tz8lT4GmsGOWLiDQnRF_yN/view?usp=sharing)
- **How AI tools were used:** [AI_USAGE.md](AI_USAGE.md)
- **Technical docs:** [full architecture diagram](docs/architecture.md), [async job path](docs/async.md),
  [demo script](docs/demo.md), [label derivations](tests/LABELS.md)
- **Scope:** Part A (Associate role), plus the approval screen and 23 authored test cases.

## Architecture

```mermaid
flowchart LR
    A["case.json<br/>alert_id"] --> P["preflight<br/>(deterministic tools)"]
    P -->|"too little data (IP2)"| D
    P --> O["Orchestrator: plan<br/>(LLM)"]
    O --> G{"policy gate"}
    G -->|"required specialist missing<br/>(at most 2 revisions)"| O
    G --> S["Specialists (LLM + read-only tools)<br/>Telemetry · Change & Dependency<br/>Provider · Resource Pressure"]
    S --> V{"verify findings<br/>(deterministic)"}
    V -->|"feedback, at most 2 retries"| S
    V --> D["Orchestrator proposes once (LLM)<br/>policy.decide decides"]
    D --> H{"needs approval?"}
    H -->|"--await-approval"| UI["approval screen / approve CLI"]
    H -->|"plain run, --auto-approve,<br/>or no approval needed"| W
    UI -->|approve| W["result.json<br/>mock_system/*.jsonl"]
    UI -->|reject| N["nothing written"]
    DB[("DATA_DIR<br/>ops.sqlite + docs/")] -.-> P & S
```

The graph is a LangGraph `StateGraph` in [`app/agents.py`](app/agents.py). Models are called through an
OpenAI-compatible HTTP client ([`app/llm.py`](app/llm.py)); every agent output and tool argument is a Pydantic
model.

| Agent | Model (`.env`, default) | Tools | Output |
| --- | --- | --- | --- |
| Orchestrator | `ORCHESTRATOR_MODEL`, `groq:openai/gpt-oss-120b` | none; gets the typed preflight context | `Plan`, `DecisionProposal` |
| Telemetry | `SPECIALIST_MODEL`, `groq:openai/gpt-oss-20b` | `metric_coverage`, `signal_episodes`, `metric_window` | `TelemetryFinding` |
| Provider | `SPECIALIST_MODEL` | `provider_incidents`, `runbook_section` | `ProviderFinding` |
| Change & Dependency | `SPECIALIST_MODEL` | `dependency_graph`, `candidate_changes`, `change_note_facts`, `signal_episodes` | `ChangeFinding` |
| Resource Pressure | `SPECIALIST_MODEL` | `memory_trend`, `load_profile`, `allowed_fixes` | `ResourceFinding` |

`FALLBACK_MODEL` (default `groq:qwen/qwen3.8-27b`) takes over a call when a model is rate-limited with
`Retry-After` above 30 s or runs out of retries. The orchestrator uses the larger model for planning and
proposing; the specialists use the faster one for reading typed tool output, and splitting them spreads Groq's
per-model free-tier quota (100 requests/day and 8,000 tokens/minute per model, read from Groq's rate-limit
headers on 15 Dec).

## How a run works

**1. Dynamic routing.** Preflight looks up the alert, its dependency closure, metric coverage and the changes in
the hour before it. The orchestrator then picks the specialists, a question for each and their first tools. A
deterministic gate checks the team against the incident policy:

- Provider is required if any provider status row overlaps the hour before the alert.
- Change & Dependency is required if there are candidate changes.
- Telemetry is required for error and latency alerts, and whenever Change runs.
- Resource is required for memory and CPU alerts, and when no change is supported.

If a required specialist is missing, the orchestrator is asked to revise its plan, at most twice; after that the
gate adds it and logs `gate_added`. Teams therefore differ by alert. In the 15 Dec live sample eval
(`out/eval-samples.log`), S01, S02 and S04 ran Telemetry + Change, S03 ran Resource only, and S05 stopped at
preflight with no model call.

**2. Evidence and policy validation.** Each specialist calls its tools (one follow-up round at most) and returns
a typed finding. The verifier then checks:

- every ID and timestamp in the finding appears in that specialist's own tool outputs;
- its classification matches the rule recomputed by [`app/policy.py`](app/policy.py).

A mismatch goes back with concrete feedback (for example
`DEP-3034 02:28 is not before checkout-api onset 02:25`), up to 2 retries. A finding that is still wrong is
marked unverified and the run escalates (`INSUFFICIENT_EVIDENCE`, policy IP9).

**3. Decision.** The orchestrator proposes a decision once, without seeing the policy engine's answer.
`policy.decide` makes the final decision from the verified facts; the proposal is logged as `agreed` or
`overruled` and cannot change it. The result is built from verified facts only, then validated against the
official JSON Schema (Draft 2020-12) and cross-field invariants.

**4. Human approval.** Rollback, config revert and restart need the on-call engineer (`needs_human: true`).

- `run --await-approval` stores a pending proposal and writes nothing.
- The approval screen (`python -m app dashboard`, Flask on 127.0.0.1) or `python -m app approve` resolves it.
  Approve re-checks that the evidence fingerprint is unchanged, re-validates the result and finalizes once (the
  screen also requires the current proposal hash); reject writes nothing.
- A plain `run` (Part A) saves at once with approval `not_collected`; `--auto-approve` records `auto_approved`.

**5. Records.** Finalizing stores the status, result and outbox events in one SQLite transaction, appends the
events to `mock_system/itsm_incidents.jsonl` and `mock_system/ops_actions.jsonl` (de-duplicated by `event_id`),
then writes the result file atomically. Actions are recorded with `executed: false`; nothing is executed.

### Example: S04 (ALR-0131, checkout-api error rate)

The live run shown in the demo video (16 Dec; its result and trace are kept locally in `out/`) produced this
timeline:

| Time | Event | Role in the decision |
| --- | --- | --- |
| 02:17 | `CHG-7021`: inventory-service `cache.ttl_s` 300 → 3 | Likely cause (supported change) |
| 02:20 | inventory-service error rate turns abnormal | Failed first (checkout-api depends on it) |
| 02:25 | checkout-api error rate turns abnormal | Failing |
| 02:28 | `DEP-3034`: checkout-api v5.21.3 deployed | Ruled out: after checkout-api's onset |
| 02:37 | `ALR-0131` fires (error rate 9.95 % > 5 %) | Alert |

Decision: `revert_config` of `CHG-7021` on inventory-service, restoring `cache.ttl_s` to the recorded old value
`300`, reason `CONFIG_CHANGE`, `needs_human: true`. The newer checkout deployment is rejected by timing
(policy IP5/IP6), not chosen for being the latest change. The run made 4 model calls and the orchestrator's
proposal agreed with the policy engine.

## Setup (Python 3.12)

Windows PowerShell, from the repository root:

```powershell
py check_setup.py                        # must end with ALL SET
cd code
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env              # add GROQ_API_KEY; never commit .env
$env:DATA_DIR = '..'                     # the pack root; an absolute path works too
```

macOS / Linux:

```bash
python3 check_setup.py && cd code
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env                     # add GROQ_API_KEY
export DATA_DIR=..
```

- `DATA_DIR` may point at the pack root or its `data/` folder; tables, `docs/` and `schema/` are read from there.
  If unset, the repository root is used. `mock_system/` is always written at the repository root.
- The app reads `code/.env` itself; process environment variables win. With `.env.example` copied, only
  `GROQ_API_KEY` needs a value for the default models. Gemini is supported (`GEMINI_API_KEY`, e.g. `ORCHESTRATOR_MODEL=gemini:<model>`) but has not been
  run live: the key tried on 15 Dec got HTTP 403.
- Redis, Celery and Docker are **not** needed for the CLI (see [Optional async job path](#optional-async-job-path)).

## Commands

Run from `code/` with the venv's Python (`.venv\Scripts\python.exe` on Windows, or activate `.venv`).

| Command | What it does |
| --- | --- |
| `python -m app run --case ../samples/UC3-S01.json --out out/UC3-S01.json` | Diagnoses one case and saves the result, ticket and action now (approval `not_collected`). Overwrites `--out`. |
| `python -m app run ... --auto-approve` | Same, with approval `auto_approved`. |
| `python -m app run ... --await-approval` | Pauses rollback/revert/restart for a human, writes nothing, prints the `run_id`. |
| `python -m app approve <run_id> --action approve\|reject [--reviewer NAME] [--comment TEXT]` | Approve finalizes once; reject records the rejection and writes nothing. `--action change` exits 2 (not built). |
| `python -m app dashboard [--port 8765]` | Approval screen at http://127.0.0.1:8765. Needs no model key. |
| `python -m app eval --cases ../samples` | Runs every case with auto-approve (results in `out/eval/`) and scores it against `../samples/expected/`. |
| `python -m app eval --cases tests/cases` | The 23 authored cases; also writes `tests/score.json`. |
| `python -m pytest` | Offline tests with explicit test doubles; any real HTTP request fails the test. |
| `python -m tests.fixture_dashboard` | Approval screen on scripted test-double runs at http://127.0.0.1:8766, no model key. |

Exit codes: `0` finished or pending, `2` bad input or configuration (unreadable case, unknown alert or run,
missing key, repeated approve), `1` anything else. A run prints a plan → evidence → decision summary to stderr
and one JSON status line to stdout.

**Scoring.** `eval` gives equal weight to each field present in the expected file: `decision`, `reason_code`
(any accepted code), `needs_human`, `root_cause_service`, `root_cause_ref`, `must_cite` ⊆ `citations`,
`amount`, and `key_numbers`. A case that fails to run scores 0 and the batch continues. Each case also gets a
decision path from its trace: verified evidence (orchestrator agreed or overruled), IP2 coverage stop, or
technical fallback (an IP9 escalation for budget, an unverified finding or a provider failure).

## Results

### Offline verification (17 Dec, code at `49c4ebc`)

Run with model keys blank and no provider reachable. Later commits change documentation only.

| Suite | Result |
| --- | --- |
| Fresh public clone, Python 3.12.10, `requirements.txt` only | **302 passed**, 3 skipped (async modules) |
| With `requirements-async.txt` installed | **329 passed**, 1 skipped (Linux integration module) |
| Integration: sealed Docker stack, Redis, real Celery workers, test double | **17 passed** |
| CLI end to end with the `Oracle` test double: `run`, `--await-approval` + approve/reject, `eval` | samples 5/5, authored 23/23 |

The offline suite covers the policy rules and their boundaries, verification and retries, the decide step
(`tests/test_decide.py` crosses every labelled case with each kind of bad orchestrator reply seen live), the
runtime and approval paths, crash recovery around approval and persistence, and prompt-injection text in
`CHG-7038` and `DEP-3013` never reaching a prompt. The deterministic policy engine alone matches all 28 labels
(`test_policy_engine_matches_every_label`). The test double answers from those same deterministic facts, so the
end-to-end check proves the plumbing, not model quality.

### Live evaluation (15 Dec, Groq, code committed as `fa3958b`)

| Suite | Score | Decision paths | Model calls | Tokens | Fallback-model calls |
| --- | --- | --- | --- | --- | --- |
| `../samples` (5) | **100.0** (5/5) | 4 verified evidence, 1 IP2 stop | 25 attempts, 5 × 429 | 24,721 | 0 |
| `tests/cases` (23) | **96.9** (22/23) | 21 verified evidence, 1 IP2 stop, 1 technical fallback | 185 attempts, 57 × 429 | 143,085 | 0 |

Source: `out/eval-samples.log`, `out/eval-authored.log` (local) and [`tests/score.json`](tests/score.json).
Every 429 was retried within its run; no run failed.

- **The one miss, ALR-0168 (UC3-PACK-0168),** escalated safely and scored 0.29. Its change finding (`CHG-7041`,
  revert_config) was verified, but the orchestrator's three decision attempts were all invalid (a reason code
  in the `decision` field, `IP4` as a reason code, then `rollback` for a config change).
- **These runs used the earlier decide step,** a policy-check loop with up to 2 retries. Only 7 of 22
  orchestrator decisions passed on the first attempt, so the score measured the checked loop, not the model's
  first answer.
- **The current decide step (`49c4ebc`)** lets the verified evidence decide and logs the proposal as agreed or
  overruled (`orchestrator_first_try` in `score.json` from the next eval). It replays the three ALR-0168 replies
  offline, each ending in `revert_config CHG-7041`. Live, it has been run only on S04 (three runs on 16 Dec,
  4 model calls each, orchestrator agreed); **no full live eval has been run on the current code**.
- These are single runs at temperature 0 on hosted models; a re-run can differ by a case or two. An earlier
  run that day also scored 100.0 on the authored cases, but 8 of them reached the label only through the
  safety path; three fixes (429s no longer count toward the call cap, invented tool names are dropped, a change
  finding may have a null target) made all 8 reach it on verified evidence.

## Failure handling

| Problem | Handling |
| --- | --- |
| No provider configured | `run`, `eval` and `approve` exit 2 up front and name the missing variable. No silent mock mode. |
| 429, timeout, 5xx | Up to 3 retries per call, honouring `Retry-After` up to 30 s, then `FALLBACK_MODEL`. Every attempt is logged. |
| Malformed JSON, invalid tool call, schema error, failed verification | Up to 2 retries with the bad field, the value sent and the values allowed. |
| Budget (12 completed model calls, 30 tool calls, 240 s per run) or a still-wrong finding | Escalate `INSUFFICIENT_EVIDENCE` with `escalated_because`, naming any cause already verified. |
| Auth error or bad request | Not retried; exit 1, nothing written. |

## Outputs

- **Result** (`--out`): the official fields plus `root_cause_service`, `root_cause_ref`, `fix_target`, a
  time-ordered `timeline` (including ruled-out changes and why), `other_reasons`, `policy`, `action` (setting
  and `restore_value`, or deployment and version) and `approval`. `trace_id` equals the run ID.
- **`mock_system/itsm_incidents.jsonl`**: one ticket per finalized run, with the outcome, citations, approval and
  an assignment (on-call, service team or vendor).
- **`mock_system/ops_actions.jsonl`**: the approved remediation, or an administrative `vendor_escalation` for a
  provider escalation. `INSUFFICIENT_EVIDENCE` writes a ticket only; a rejected run writes nothing.
- **Trace** (`out/traces/<run_id>.jsonl`): preflight, plan, every tool call with arguments and output, gates,
  verification feedback and the decision; every model attempt with provider, model, latency, status, token
  usage and rate-limit headers. Prompts, keys and model reasoning are not logged.

## Optional async job path

For callers that should not hold a connection open during a run, FastAPI answers `POST /api/runs` with **202**
and a task id; Celery workers on Redis run the same `Runtime.run` with a LangGraph SQLite checkpoint per run, so
a retried or redelivered run resumes after its last finished node. Per-run locks, owner fencing and the outbox
make each run's effect happen once. The default mode is `await`, so remediations wait for the same approval
screen.

```powershell
docker compose up -d --build        # redis, api, worker, flower, dashboard; ports on 127.0.0.1 only
```

Without Docker: `pip install -r requirements-async.txt`, a local Redis, `uvicorn app.api:app --port 8000` and
`celery -A app.tasks worker` (`--pool=solo` on Windows). Integration tests with no provider access:
`docker compose -p uc3qa -f docker-compose.yml -f docker-compose.qa.yml run --rm tests`. Endpoints, delivery
semantics, benchmarks and limits are in [docs/async.md](docs/async.md).

## Tool and data safety

- Tools run read-only, parameterised SQLite queries or read header fields from documents. No tool runs shell
  commands, arbitrary SQL, file writes or operational actions.
- Pydantic checks every tool argument: known service IDs, `YYYY-MM-DDTHH:MM` timestamps, windows of 24 hours or
  less, at most 8 services. A bad argument comes back as a logged tool error.
- No free text reaches a model (IP12): commit messages are never selected, change notes give only their header
  line, and runbooks give only the normal p95, dependencies and safe fixes.
- The approval screen accepts JSON POSTs carrying the current proposal hash only, renders values with
  `textContent`, and claims a run atomically before finalizing.

## Policy conventions

Where `docs/incident_policy.md` leaves a threshold open, `app/policy.py` uses these, each boundary tested:

- **IP2 (usable data):** a usable minute is a distinct timestamp in [T-60, T) with five finite, in-range metrics;
  conflicting duplicates count as unknown; 30 or more usable minutes proceed.
- **IP3 (providers):** overlap is `start < T and end > T-60`; only degraded, partial outage and outage count; the
  closure is the alerting service and everything it depends on. `root_cause_ref` is the provider; `fix_target`
  is null.
- **IP4 (look-back):** candidate changes are those in [T-60, T) on any closure service.
- **IP5 (timing):** abnormal means error rate > 3 % or p95 > 2× the runbook normal. A change is supported when
  `0 < onset − change ≤ 15` minutes. A left-censored episode (no healthy minute before its onset) cannot support
  a change.
- **IP6 (dependencies):** a dependency that failed earlier and has a supported change wins. Tied refs at the
  earliest onset, or two supported refs on one service, escalate.
- **IP7 (memory):** 8 × 15-minute bins over [T-120, T), each with at least 12 usable samples; a leak needs at
  least 6 of 7 rising steps, a net rise of at least 5 points, no step falling more than 2 points, and memory
  above 90 %.
- **IP8 (load):** the last 5 usable minutes all have CPU > 90 %, and their median rps is above 1.5× baseline and
  above baseline + 3·1.4826·MAD (baseline: same time of day ±15 min on the previous 1–7 days, falling back to
  [T-120, T-60)). If `scale_up` is not allowed, escalate with `other_reasons: ["LOAD_SATURATION"]`.
- **IP9–IP12:** never pick a cause for being newest; `fix_target` is the DEP/CHG ID for rollback and revert, the
  service for restart and scale_up, and null for escalations; a revert carries the recorded `old_value`;
  `needs_human` stays true after approval.

## Known limitations

- **Part A scope.** The human pause is opt-in (`--await-approval`), and Part B's `change` action is not built.
- **The policy engine decides.** Models choose the team, call the tools and write the findings, and each is
  verified; the orchestrator's decision is advisory. `orchestrator_first_try` reports how often it agreed.
- **Specialists run one after another** inside one graph node, not in parallel.
- **Some thresholds are conventions** the policy text does not fix: at least 10 healthy minutes per baseline
  day, 30 local healthy minutes, 12 samples per memory bin.
- **Approval is not authenticated.** The screen trusts the loopback user; the reviewer name is self-declared.
- **Mock writes are local** append-only JSONL; there is no real ITSM or vendor integration.
- **One provider measured.** Only the Groq model pair has live results; no two-model cost comparison.

## Notes on the data pack

- **ALR-0107 does not exist.** The README/USE_CASE example uses it, but the alerts table has no such alert.
- **Committing the pack.** COMMON.md says "Don't commit the data pack to your repository; we use our own copy",
  while section 8 of the brief and START_HERE.md say to push the starter as downloaded. This repository follows
  the brief: the starter is included unchanged (every file matches its `pack.json` checksum), and the code reads
  it only through `DATA_DIR`, so a reviewer's own copy works the same way.
- **`pack.json` is incomplete.** It does not list the hook files or `check_setup.py`.
- **The starter `code/.gitignore` ignored `tests/score.json`,** a deliverable; this build stops ignoring it.
- **Line endings.** `core.autocrlf=true` would rewrite the CRLF endings of `data/csv/*.csv` on commit; this
  repository uses `core.autocrlf=false`.
