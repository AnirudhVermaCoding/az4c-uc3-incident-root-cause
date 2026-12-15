# Demo: official case UC3-S04

The sample alert is `ALR-0131` on `checkout-api`. The diagnosis must inspect the
full transitive service closure, not just checkout. Inventory's cache TTL
change `CHG-7021` is recorded at 02:17; inventory errors begin at 02:20, before
checkout's symptoms at 02:25. The later checkout deployment at 02:28 is
therefore not a supported cause and cannot supersede the earlier failing
dependency. The recorded prior value is `300`, so the proposed operation is a
config revert of the exact change to that value.

Run from `code/` with a configured real provider:

```powershell
python -m app run --case ..\samples\UC3-S04.json --out out\UC3-S04.json
```

The first result is a pending proposal with a run ID and review hash. Approval
is explicit:

```powershell
python -m app approve <run_id> --action approve
```

Before approval, the proposal and LangGraph checkpoint are durable, but neither
mock JSONL file receives a ticket or action. On approval, the result records
`CHG-7021`, `inventory-service`, restore value `300`, the abnormal-episode
timeline, the checkout runbook citation, and `needs_human: true`; an outbox
replay writes the incident and approved action exactly once. A rejected
proposal does not create either event.

This is a walkthrough of the designed flow, not a claim that the real model
run or dashboard was verified in this environment. See `AI_USAGE.md` for the
verification state.
