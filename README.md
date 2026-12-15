# AZ4C assignment data pack: use case 3, IT incident root-cause desk

This pack holds everything you need to build and test your system for this use case.

## What's inside

```
README.md        this file
USE_CASE.md      the use case on its own
COMMON.md        commands, DATA_DIR, result format, mock system
data/            ops.sqlite plus one CSV per table (9 files)
docs/            company documents as Markdown (29 files)
samples/         5 test cases and their expected answers (10 files)
schema/          result.schema.json, the exact result format
```

## The use case

**Who it's for:** the on-call engineering lead at Brightcart, a fictional online grocery platform that runs eight services.

**The problem:** when an alert fires, the on-call engineer spends 30 to 60 minutes going through metrics, releases and settings changes before acting. A checkout outage costs about ₹4 lakh an hour.

## What your system does

Takes one alert, finds the most likely cause with evidence, proposes one fix from the approved list, and opens a ticket in the mock IT service desk.

## How a run starts

```json
{ "case_id": "UC3-S01", "input": { "alert_id": "ALR-0107" } }
```

## What you get

- **Tables** in `data/ops.sqlite` (also as CSV), 14 days of history: services and what they depend on, alerts, per-minute metrics, deployments, config changes, outside provider status, and the fixes allowed for each service.
- **Documents** in `docs/`:
  - `runbooks/`: one per service: symptoms, likely causes and safe fixes.
  - `postmortems/`: write-ups of past incidents.
  - `change_notes/`: why some config changes were made.
  - `incident_policy.md`: how the team decides on causes and fixes. Your system must follow it.

## What your system returns

- `decision`: `rollback`, `revert_config`, `restart`, `scale_up` or `escalate`
- `reason_code`: `DEPLOY_REGRESSION`, `CONFIG_CHANGE`, `MEMORY_LEAK`, `LOAD_SATURATION`, `EXTERNAL_PROVIDER` or `INSUFFICIENT_EVIDENCE`
- `root_cause_service` and `root_cause_ref` (the deployment, change or provider)
- `timeline`: the events that matter, in order
- `citations`: the alert, the change or deployment, and the runbook used

## Who approves (Parts B and C)

The on-call engineer approves every rollback, config revert and restart.

## What it writes

- A ticket in `mock_system/itsm_incidents.jsonl`
- The approved action in `mock_system/ops_actions.jsonl`

## How to load the data

Unzip the pack and set `DATA_DIR` to its folder.

```python
import os, sqlite3
con = sqlite3.connect(os.path.join(os.environ["DATA_DIR"], "data", "ops.sqlite"))
print(con.execute("SELECT * FROM alerts ORDER BY fired_at LIMIT 3").fetchall())
```

Timestamps are local time (IST) in `YYYY-MM-DDTHH:MM`, one metrics row per service per minute. The same tables are in `data/csv/` if you prefer CSV (the metrics CSV is large). Documents are Markdown files in `docs/`: the incident policy, a runbook per service, past postmortems and change notes.

## Samples and scoring

`samples/` holds 5 test cases. `samples/expected/` holds the expected answer for each. We score these fields: `decision`, `reason_code`, `amount` (within the tolerance shown), `key_numbers` where present (they must appear among the numbers in your result), the IDs in `must_cite` (your `citations` must include them) and `needs_human`. We run our own hidden cases the same way.

The exact result format is in `schema/result.schema.json`, and the shared conventions (commands, `DATA_DIR`, the mock system) are in `COMMON.md`.

*Synthetic and fictional data. All companies, people and figures are invented.*
