# Brightcart UC3: incident root-cause desk

An orchestrator agent and four specialist agents take one alert, find the most likely cause with evidence,
propose one allowed fix, and save the decision with a ticket (and an action record) in the mock IT service desk.
Rollbacks, config reverts and restarts can be paused for the on-call engineer (approval screen or CLI).

## Setup (fresh laptop, Python 3.12)

Windows (PowerShell), from the repository root:

```powershell
py check_setup.py                       # must end with ALL SET
cd code
py -3.12 -m venv .venv                  # or: uv venv -p 3.12 .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env             # then put your GROQ_API_KEY in .env (never commit it)
$env:DATA_DIR = '..'                    # the pack root; an absolute path works too
```

macOS / Linux:

```bash
python3 check_setup.py && cd code
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env                    # add GROQ_API_KEY
export DATA_DIR=..
```

`DATA_DIR` may point at the pack root or at its `data/` folder. The result schema is read from
`DATA_DIR/schema/`, falling back to the repository copy. `mock_system/` is always written at the repository root.

## Commands

Run from `code/` (activate `.venv` or call `.venv\Scripts\python.exe`):

| Command | What it does |
| --- | --- |
| `python -m app run --case ..\samples\UC3-S01.json --out out\UC3-S01.json` | Diagnoses one case and saves the decision now: result, ticket and action. Approval is recorded as `not_collected`. An existing `--out` file is overwritten. |
| `python -m app run ... --auto-approve` | Same, with approval `auto_approved`. |
| `python -m app run ... --await-approval` | Pauses rollback/revert/restart for a human and writes nothing. Prints the `run_id`. |
| `python -m app approve <run_id> --action approve\|reject [--reviewer NAME] [--comment TEXT]` | Approving finalizes the run once; rejecting records the rejection and writes nothing. `--action change` exits 2: it is a Part B feature, not in this build. |
| `python -m app dashboard [--port 8765] [--host 127.0.0.1]` | The approval screen at http://127.0.0.1:8765. Needs no model keys: approving calls no model. |
| `python -m app eval --cases ..\samples` | Runs every case (auto-approve; results in `out/eval/`) and scores it against `expected/`. |
| `python -m app eval --cases tests\cases` | The same for the 23 authored cases. Also writes `tests/score.json`. |
| `python -m pytest` | 96 offline tests that use explicit test doubles. `tests/conftest.py` refuses any real HTTP request, so the suite cannot reach a provider. 9 more cover crash recovery around approval and persistence. 197 more cover the decide step (`tests/test_decide.py`): every labelled case crossed with each kind of bad orchestrator reply seen live, the UC3-PACK-0168 replay, the escalation paths and the proposal contract. With `requirements-async.txt` installed, 27 more cover the job API, the Celery task (retries, budget, lock fencing, recovery sweep) and checkpoint resume. |
| `python -m tests.fixture_dashboard` | A labelled test fixture: the approval screen on scripted runs at http://127.0.0.1:8766, in a temp folder. No model call. |
| `docker compose up -d --build` | Optional async job path: FastAPI answers `POST /api/runs` with 202 and a task id, Celery workers on Redis run the case. Integration tests with no provider access: `docker compose -p uc3qa -f docker-compose.yml -f docker-compose.qa.yml run --rm tests`. See [docs/async.md](docs/async.md). |

Exit codes: `0` for a finished or pending run, `2` for bad input or configuration (unreadable case, unknown
alert or run, missing key, repeated approve), `1` for anything unexpected. A run prints a plan → evidence →
decision summary to stderr and one JSON status line to stdout.

## Design

A LangGraph `StateGraph` (`agents.py`). The diagram is in [docs/architecture.md](docs/architecture.md).

1. **preflight** (deterministic tools): looks up the alert, the dependency closure (cycle-safe BFS), IP2
   coverage and the candidate refs. If IP2 fails, the run goes straight to the decision with no model call.
2. **orchestrator.plan** (LLM) picks the team for this alert: specialists, a question for each, and the
   first tools to run.
3. **gate** (deterministic) checks the team against the policy:
   - Provider is required if any provider status row touches the hour before the alert.
   - Change & Dependency is required if there are candidate changes.
   - Telemetry is required for error and latency alerts, and whenever Change runs.
   - Resource is required for memory and CPU alerts, and when no change is supported.

   If a specialist is missing, the gate asks **orchestrator.revise** (LLM) to add it, at most twice. After
   that the gate adds it itself and logs `gate_added`.
4. **specialists** (LLM + tools): each gets first-look results from the tools in the plan. It may make one
   follow-up round of OpenAI-style tool calls, then returns a typed finding (Pydantic).
5. **verify** (deterministic) checks each finding:
   - Every ID and timestamp in it must appear in that specialist's own tool outputs.
   - Its classification is recomputed by `policy.py`.

   A mismatch gets concrete feedback (e.g. `DEP-3034 02:28 is not before checkout-api onset 02:25`) and up to
   2 retries. If the finding is still wrong, it is marked unverified, the run escalates under IP9, and the
   trace shows why.
6. **orchestrator.decide** (LLM) proposes the decision once, without seeing the policy engine's answer. The
   decision itself comes from `policy.decide` over the verified facts. A proposal that matches it is logged as
   `agreed`. One that disagrees or is invalid is logged as `overruled`, with the difference, and the engine's
   decision stands; there is no retry loop. The run escalates (IP9) as before on an unverified finding, the
   budget, a provider outage, or verified findings that do not back the engine's cause.
7. The runtime builds the result (timeline and citations from verified facts), then validates it against the
   official Draft 2020-12 schema and the cross-field invariants. It then finalizes the run or stores a pending
   proposal.

| Agent | Model (env) | Tools | Typed output |
| --- | --- | --- | --- |
| Orchestrator | `ORCHESTRATOR_MODEL` | none (gets the typed preflight context) | `Plan`, `DecisionProposal` |
| Telemetry | `SPECIALIST_MODEL` | metric_coverage, signal_episodes, metric_window | `TelemetryFinding` (coverage, active signals with onset and left-censoring, first failing) |
| Provider | `SPECIALIST_MODEL` | provider_incidents, runbook_section | `ProviderFinding` (counted vs ignored, verdict) |
| Change & Dependency | `SPECIALIST_MODEL` | dependency_graph, candidate_changes, change_note_facts, signal_episodes | `ChangeFinding` (supported, rejected with rule and reason, target and path) |
| Resource Pressure | `SPECIALIST_MODEL` | memory_trend, load_profile, allowed_fixes | `ResourceFinding` (leaking services, load, scale allowed) |

Teams differ by input. In the live sample eval, S03 ran Resource only, S01/S02/S04 ran Telemetry + Change, and
S05 stopped at IP2 before any model call.

### Tools

Agents get data only through tools (`Toolbox` in `agents.py`):

- **Read-only, parameterised.** Every tool runs read-only, parameterised SQLite queries or reads header fields
  from a document.
- **Validated arguments.** Pydantic checks every argument: known service IDs only, `YYYY-MM-DDTHH:MM`
  timestamps, windows of 24 hours or less, at most 8 services.
- **Nothing that acts.** No tool runs shell commands, arbitrary SQL, file writes or operational actions. An
  unknown tool name or bad argument comes back as a tool error and is logged.
- **No free text (IP12).** Commit messages are never selected, change notes give only their header line
  (service, setting, old, new, when), and runbooks give only the normal p95, dependencies and safe fixes. A
  test asserts that the injected text in CHG-7038 and DEP-3013 never appears in any prompt.

### Policy conventions (`policy.py`, each boundary tested)

- **IP2 (usable data).**
  - A usable minute is a distinct timestamp in [T-60, T) whose five metrics are finite and in range.
  - Conflicting duplicates and invalid values count as unknown.
  - The alert-minute sample is not counted.
  - 30 or more usable minutes proceed; exactly half proceeds.
- **IP3 (providers).**
  - Overlap is half-open: `start < T and end > T-60`.
  - Only degraded, partial outage and outage count; maintenance and unknown statuses are ignored and logged.
  - The closure is the alerting service plus everything it depends on, directly or not.
  - `root_cause_service` is the affected service, `root_cause_ref` the provider name, and `fix_target` is
    null.
  - A coincident supported change goes in `other_reasons`.
- **IP4 (look-back).** Candidate changes are those in [T-60, T) on any closure service.
- **IP5 (timing).**
  - Abnormal means error rate > 3 %, or p95 > 2× the runbook normal.
  - An episode is the abnormal run that ends at T-1. A service's onset is the earliest start among its active
    signals.
  - If there is no healthy minute just before the onset, the episode is left-censored and cannot support a
    change.
  - Supported means `0 < onset − change ≤ 15` minutes.
- **IP6 (dependencies).**
  - A dependency that started failing earlier and has a supported change wins; the timeline shows the path.
  - If different refs tie at the earliest onset, or one service has two supported refs, the run escalates
    (nothing in the pack separates them).
- **IP7 (memory).**
  - Checked for the alerting service, and for a dependency only if its episode began before the alerting
    service's onset.
  - Uses 8 × 15-minute bins over [T-120, T), each with at least 12 usable samples.
  - Leak means all of: at least 6 of the 7 median steps rise, a net rise of at least 5 points, no step falls by
    more than 2 points, and current memory above 90 %.
- **IP8 (load).**
  - Only the alerting service is checked.
  - The last 5 usable minutes must all have CPU > 90 %.
  - Their median rps must be above 1.5× the baseline and above baseline + 3·1.4826·MAD.
  - The baseline is the same time of day ±15 min on the previous 1–7 days (healthy minutes, at least 3 days).
    Failing that, the healthy minutes in [T-120, T-60). Otherwise load is unproven.
  - If `scale_up` is not allowed: escalate `INSUFFICIENT_EVIDENCE`, keep `root_cause_service`, and set
    `other_reasons: ["LOAD_SATURATION"]`.
- **IP9–IP12.**
  - Never pick a cause because it is the newest change.
  - `fix_target` is the DEP/CHG ID for rollback and revert, the service for restart and scale_up, and null for
    escalations.
  - A revert carries the recorded `old_value`. No previous version or instance count is ever invented.
  - `needs_human` is true for rollback, revert_config and restart, and stays true after approval.

## Models and rate-limit budget

Defaults (leave the `.env` lines blank; override with `provider:model`):

| Role | Default | Why |
| --- | --- | --- |
| Orchestrator | `groq:openai/gpt-oss-120b` | The strongest model for planning and the final decision (2–4 calls a run). |
| Specialists | `groq:openai/gpt-oss-20b` | Fast, and good at reading typed tool output (2–3 calls a run). Splitting the roles spreads the per-model quota. |
| Fallback | `groq:qwen/qwen3.8-27b` | Used when a model is rate-limited with Retry-After > 30 s or exhausts its retries. |

A live check on 15 Dec found all three models listed. Each accepted `response_format: json_object`, tool calls
and `reasoning_effort: low`. Groq's rate-limit headers showed **100 requests per day** and **8,000 tokens per
minute** for each model. A run is capped at 12 completed model calls, 30 tool calls and 240 s; the final evals
averaged about 6. Rate-limited attempts do not count toward the 12; the retry limit and the 240 s clock bound
them. The two evals together take about 210 attempts, about 150 of which complete, so one free-tier key can run
them once a day. The final evals on 15 Dec used a second Groq key with its own quota, because development runs
had spent the first key's quota. The app still reads only `GROQ_API_KEY`. The 8,000 tokens/minute limit causes
most 429s. Gemini is optional: set `GEMINI_API_KEY` and, for example, `ORCHESTRATOR_MODEL=gemini:<model>`. The
Gemini path has not been run live: the key tried on 15 Dec got HTTP 403 (a billing-account problem).

## Failure handling

- **No provider configured.** `run`, `eval`, `approve` and `dashboard` stop up front with exit 2 and say which
  variable is missing. There is no silent mock mode; test doubles exist only in `tests/`.
- **Transport problems** (429, timeout, 5xx). Up to 3 retries per call, with backoff that honours
  `Retry-After` up to 30 s, inside the run budget. A longer `Retry-After`, or retries running out, switches to
  `FALLBACK_MODEL`. Every attempt is logged. Rate-limited attempts do not count toward the 12-call cap.
- **Content problems** (malformed JSON, invalid tool call, schema error, failed verification) in a plan or a
  finding. Up to 2 retries with concrete feedback: each bad field with the value sent and the values allowed.
  These retries are counted separately from transport retries. An invalid or disagreeing decision proposal
  is overruled, not retried.
- **Budget, rate-limit exhaustion, or a still-wrong finding.** The run escalates `INSUFFICIENT_EVIDENCE` (IP9)
  with `escalated_because`, which names any cause already verified, so the on-call engineer still gets a
  ticket with a lead.
- **Auth errors and bad requests.** Not retried. The run fails with exit 1 and writes nothing.

## Approval screen

`python -m app dashboard` serves on 127.0.0.1 only. The page answers four questions, in this order:

- **Has it been approved?** On the left, the queue lists the runs awaiting approval first, then recent
  decisions. Each run has a status chip: Awaiting approval, Approved, Rejected, Auto-approved, Approval not
  collected or No approval needed.
- **What action is proposed?** The top of the detail view shows the status, the action in words (e.g. "Revert
  config change CHG-7021"), the exact target (service, setting, current and restore value, or deployment and
  version), the reason and policy, and the allowlist note.
- **Why?** A short plain-English summary built from the verified timeline: the cause, when each service started
  failing, the dependency path, and which candidate changes were ruled out and why. Approve and Reject sit right
  below it, with an optional reviewer name and comment.
- **What happened, and what supports it?** Below that come the alert, the timeline (each row is marked Alert,
  Likely cause, Failed first, Failing, Ruled out or Evidence gap) and the citations. The orchestrator plan and
  the specialists that ran are under "How the agents got here".

A decided run can be opened from the queue to see what was written. The layout is a single column on narrow
screens.

Safety:

- POSTs must be JSON (which blocks cross-site form posts) and must carry the proposal hash; a stale hash is
  refused.
- All values are rendered with `textContent`.
- The screen uses the same approval service as the CLI. Approving claims the run atomically
  (pending → approving), checks the evidence fingerprint is unchanged, re-validates, and finalizes once.

## Results, mock records and traces

- **Result** (`--out`):
  - The official fields, plus `root_cause_service`, `root_cause_ref`, `fix_target`, `timeline` (time-ordered
    events), `other_reasons` and `policy`. For a rollback or revert, the timeline also lists each candidate change
    that was ruled out, with the reason (in S04, `DEP-3034 02:28 is not before checkout-api onset 02:25`).
  - `action`: the setting and `restore_value` for a revert, or the deployment and its version for a rollback.
  - `approval`: `{required, status}`, where status is `not_required`, `not_collected`, `auto_approved` or
    `approved`, plus `by`, `reviewer` and `at`.
  - `trace_id`, which equals the run ID.
- **`mock_system/itsm_incidents.jsonl`**: one line per finalized run. It has `event_id`, `ticket_id`,
  `trace_id`, `run_id`, `case_id` and `alert_id`; the alert's service, severity and `opened_at`; the outcome
  (decision, reason, root cause, `fix_target`); `policy` and `citations`; `approval`; an `assignment` of
  on-call, service team or vendor; `vendor_follow_up` (`sent: false`); and a `summary`.
- **`mock_system/ops_actions.jsonl`**: one line per recorded action. It has `event_id`, `action_id`,
  `ticket_id` and `trace_id`; a `kind` of remediation or administrative; the `action`; the `target` (service,
  ref, setting, `restore_value`); the `allowlist_note`; `approval`; `recorded_at`; and `executed: false`,
  because this is a mock and nothing is executed.
- **What each outcome writes.**
  - `INSUFFICIENT_EVIDENCE`: a ticket only.
  - A provider escalation: a ticket and an administrative `vendor_escalation` action, never an internal
    remediation.
  - A rejected run: nothing.
  - `eval` runs also write tickets, because they finalize with auto-approve.
- **Persistence.** Runs and the outbox live in `out/workflow.sqlite`. Finalizing works in three steps:
  1. One transaction stores the status, the result and the outbox events.
  2. An idempotent replay appends the events to the JSONL files, de-duplicated by `event_id`.
  3. The result file is written atomically.

  Startup only replays undelivered outbox rows.
- **Traces** (`out/traces/<run_id>.jsonl`): one event per line. They cover the preflight, the plan, every
  tool call with its arguments and output, gates, verification feedback, the policy check and the decision.
  Every model attempt is logged with node, provider, model, attempt, latency, status, error type, token usage
  and rate-limit headers. Prompts, keys and model reasoning are never logged. To inspect one:
  `Get-Content out\traces\<run_id>.jsonl | Select-String model_call`.

## Scoring

`eval` gives equal weight to each scored field present in the expected file: `decision`, `reason_code` (any
accepted code), `needs_human`, `root_cause_service`, `root_cause_ref`, `must_cite` ⊆ citations, `amount`, and
`key_numbers` when present. A case that fails to run scores 0 (the reason goes to stderr) and the batch
continues.

`eval` also records how each decision was reached, from the run's own trace:
- `verified evidence: orchestrator agreed`: every finding passed verification, and the orchestrator's single
  proposal matched the policy decision.
- `verified evidence: orchestrator overruled (...)`: every finding passed verification; the proposal was wrong
  or invalid, so the policy decision stood. The first difference is recorded.
- `IP2 coverage stop`: too little usable data, so the run stopped before any model call.
- `technical fallback`: an IP9 escalation because of the budget, an unverified finding, a provider failure, or
  verified findings that do not back the policy decision. The reason is recorded.

`tests/score.json` holds:
- the score, per-case scores and misses
- the totals: model-call attempts, tokens, 429s, and calls served by the fallback model
- the models used
- each case's path (`decision_path`) and the path counts (`decision_paths`)
- `orchestrator_first_try`: how many proposals were agreed or overruled. The score credits the verified
  evidence; this count is how the orchestrator did on its own.

Final live runs, 15 Dec (Python 3.12, Groq `gpt-oss-120b` / `gpt-oss-20b`, fallback `qwen3.8-27b`). They
measured the code committed as `fa3958b`, which used the earlier decide step, a policy-check loop with up to 2
retries. The 16 Dec change (step 6 above, `49c4ebc`) has been tested offline (`tests/test_decide.py`) and by
three single live S04 runs on 16 Dec (4 model calls each, the orchestrator agreed, approved on the CLI or the
screen). No live eval has been run since, so the table below has not been re-measured on the current code.

| Suite | Score | Decision paths | Model calls | Tokens | Fallback-model calls |
| --- | --- | --- | --- | --- | --- |
| `../samples` (5), 14:27 IST | **100.0** (5/5 fully correct) | 4 verified evidence, 1 IP2 stop | 25 attempts, 5 × 429 | 24,721 | 0 |
| `tests/cases` (23), 14:28–14:37 IST | **96.9** (22/23 fully correct) | 21 verified evidence, 1 IP2 stop, 1 technical fallback | 185 attempts, 57 × 429 | 143,085 | 0 |

No run failed. Every 429 was retried within its run.

**Caveats**

- **The one miss, ALR-0168 (UC3-PACK-0168), escalated safely.** The change specialist's finding (CHG-7041,
  revert_config) passed verification, but all three orchestrator decision attempts were wrong:
  1. it put the reason code in the `decision` field;
  2. it put `IP4` as the reason code;
  3. it proposed `rollback` / `DEPLOY_REGRESSION` for a config change.

  The policy check rejected each one, so the run escalated `INSUFFICIENT_EVIDENCE` with `escalated_because`.
  It scores 0.29 (2 of 7 fields). The 16 Dec decide change addresses this. The verified evidence now decides,
  and each of the three replies is overruled in one call. `tests/test_decide.py` replays all three, and each
  ends in `revert_config` CHG-7041 with `needs_human` true. It also crosses every labelled case with each
  kind of bad reply seen live.
- **The decision depended on the policy-check loop.** Only 7 of the 22 orchestrator decisions passed the policy
  check on the first attempt; 14 passed after one or two rounds of feedback. The specialists needed 12 feedback
  rounds in all. In 9 runs the orchestrator needed one revision to add a specialist the gate required. The score
  measured the whole checked loop, not the model's first answer. The orchestrator's first-try rate is now
  reported separately (`orchestrator_first_try`).
- **The models vary between runs.** These are single live runs at temperature 0 on hosted models, so a re-run
  can differ by a case or two.
- **An earlier run that day scored 100.0, but 8 cases took the safety path.** That run came before three fixes.
  Its 8 safety-path cases are the ones below: 7 stopped at the 12-call cap, because 429 attempts then counted
  toward it, and 0129's correct `target: null` was rejected by a schema bug. The fixes:
  - 429 attempts no longer count toward the cap.
  - The revise prompt lists each specialist's tools, and invented tool names are dropped.
  - A change finding may have `target: null`.

In the final run, all 8 of those alerts reached the labelled `escalate INSUFFICIENT_EVIDENCE` on verified evidence,
without using the fallback model:

| Alert | Earlier run | Final run | Specialists verified (retries) | Policy-check attempts | Calls ok / 429 |
| --- | --- | --- | --- | --- | --- |
| ALR-0114 | call cap | verified evidence | telemetry, resource | 2 | 6 / 2 |
| ALR-0126 | call cap | verified evidence | telemetry, resource | 2 | 6 / 2 |
| ALR-0130 | call cap | verified evidence | telemetry (1), resource | 2 | 7 / 3 |
| ALR-0147 | call cap | verified evidence | telemetry (1), resource (1) | 2 | 8 / 4 |
| ALR-0148 | call cap | verified evidence | telemetry, resource | 1 | 5 / 3 |
| ALR-0149 | call cap | verified evidence | telemetry (1), resource | 2 | 7 / 3 |
| ALR-0153 | call cap | verified evidence | telemetry, resource (1) | 2 | 7 / 3 |
| ALR-0129 | unverified change finding | verified evidence | telemetry (1), change, resource | 2 | 8 / 4 |

The deterministic policy engine alone matches all 28 labels (`test_policy_engine_matches_every_label`). The
live score also measures whether the agents get there through verification. How each label was derived is in
[tests/LABELS.md](tests/LABELS.md).

## Known gaps

- **Scope is Part A (Associate role) plus the approval screen.** A plain `run` saves at once with approval
  `not_collected`; the human pause is opt-in with `--await-approval`. Part B's default pause before saving is
  therefore not the default here. The 23 test cases and the approval screen are Associate bonus items.
- **Part B `change` editing is not built.** `approve --action change` exits 2.
- **The deterministic policy decides; the orchestrator's decision is advisory.** Once the evidence is verified,
  `policy.decide` sets the decision and the orchestrator's proposal is only logged as agreed or overruled. The
  models still choose the team, run the tools and write the findings, and the verifier checks each of those.
  The score therefore measures verified evidence, not the orchestrator's judgement; `orchestrator_first_try`
  reports that. A wrong finding still costs retries and, at worst, a safe escalation.
- **Some policy limits are our own conventions.** The ≥ 10 healthy minutes per baseline day, the ≥ 30 local
  healthy minutes and the ≥ 12 samples per memory bin are conventions that the policy text does not fix.
- **Approval is not authenticated.** The screen trusts the loopback user, and the reviewer name is
  self-declared.
- **Mock writes are local.** They are append-only JSONL; there is no real ITSM or vendor integration.

## Discrepancies found in the pack

- **ALR-0107 does not exist.** The README/USE_CASE example uses it, but the alerts table has no such alert.
- **The instructions disagree on committing the data pack.** COMMON.md says "Don't commit the data pack to
  your repository; we use our own copy", while section 8 of the brief and START_HERE.md say to push the starter
  as downloaded, with `data/`, `docs/`, `samples/` and `schema/` unchanged. This repository follows the brief:
  the UC3 starter is included unchanged (every file matches its `pack.json` checksum), and the code reads the
  pack only through `DATA_DIR`, so a reviewer's own copy works the same way.
- **`pack.json` is incomplete.** It does not list the hook files or `check_setup.py`.
- **The starter `code/.gitignore` ignored `tests/score.json`**, which is a deliverable. This build stops
  ignoring it.
- **`core.autocrlf=true` would change the data files.** It would rewrite the CRLF line endings of
  `data/csv/*.csv` on commit; this repo uses `core.autocrlf=false`.
