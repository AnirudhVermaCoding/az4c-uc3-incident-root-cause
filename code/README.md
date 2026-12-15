# Brightcart UC3 incident desk

## Setup and run

Use Python 3.12. From the repository root, complete the supplied `check_setup.py`
step, then work from `code/`:

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
# Set GEMINI_API_KEY and/or GROQ_API_KEY in .env (do not commit it).
python -m app run --case ..\samples\UC3-S04.json --out out\UC3-S04.json
python -m app approve <run_id> --action approve
# For a bounded edit, save the proposal object to a separate JSON file:
python -m app approve <run_id> --action change --change-file revised-proposal.json
# The revised proposal pauses again and requires a fresh approval.
python -m app eval --cases ..\samples
python -m app eval --cases tests\cases
```

The CLI uses the current proposal under the run lock when `--proposal-hash` is
omitted; a supplied hash is checked against that proposal.

Set `DATA_DIR` to the pack root, or to the `data` directory containing
`ops.sqlite`. The runtime uses the configured Gemini or Groq OpenAI-compatible
HTTPS endpoint only; it has no implicit offline or simulated mode. The orchestrator prefers `gemini-3.1-flash-lite`; specialists prefer
`openai/gpt-oss-120b`. If only one provider is configured, it serves both
roles. Transient provider failures get one bounded retry and then a
configured-provider fallback.

## Design and safety

The LangGraph orchestrator routes through telemetry, provider, changes/dependency,
and resources specialists. Provider and change evidence are collected in
parallel. Specialists request only named, scoped tools; Pydantic validation
rejects invalid routes, tool names, and model replies. The policy evaluator,
not the model, determines a diagnosis from read-only parameterized SQLite
queries and typed runbook/change-note facts. Change descriptions and commit
messages are never passed to a model as instructions or used as policy.

See [the architecture](docs/architecture.md) and [the S04 demo](docs/demo-uc3-s04.md).
Provider overlaps take precedence over internal changes. Missing evidence is
not inferred. Fix targets must be recorded deployment/config IDs or service
names; config reverts carry the recorded prior value, and no new version or
instance count is invented.

## Approval, persistence, and writes

Rollback, config revert, and restart pause at a dedicated LangGraph interrupt.
The checkpoint and proposal are stored privately in `out/workflow.sqlite` and
`out/runs/`; the `--out` path is reserved for the final result and is not
created for a pending or rejected run. `approve`, `reject`, and bounded
`change` actions resume that checkpoint. A changed proposal is independently
validated and reviewed, then pauses for a fresh approval. Results may be
written to a new path under `out/` (including `out/UC3-S01.json`) or to a new
external path. Runtime-private paths such as the workflow database, its SQLite
sidecars, replay lock, and `out/runs/` are reserved. Existing files and paths
reserved by another run are never overwritten.

Only after the approval gate passes (or approval is not required) is the final
result written to `--out`. Final events are placed in a SQLite outbox and
atomically replayed, idempotently, to repository-root
`mock_system/itsm_incidents.jsonl` and
`mock_system/ops_actions.jsonl`. Those files are independent of `DATA_DIR`.
The optional dashboard is loopback-only:

```powershell
python -m app dashboard
```

The dashboard uses the same approval service and proposal hash to reject stale
reviews; concurrent resumes are serialized. Evaluation prints per-case scores
without creating a live score file.

## Evaluation

The five official examples remain under `../samples`. `tests/cases/` and
`tests/expected/` contain a separate 23-case authored pack. Evaluation compares
only criteria present in each expected file, supports accepted reason-code
lists, citation IDs, exact/null cause references, and numeric tolerances. Case
failures are reported individually; only successful real model runs contribute
to a measured score. An unavailable model configuration leaves measurement
pending rather than reporting simulated scores.
