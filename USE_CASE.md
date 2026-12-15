# Use case 3: IT incident root-cause desk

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

*Synthetic and fictional data.*
