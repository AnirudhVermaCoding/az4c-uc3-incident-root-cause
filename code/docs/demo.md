# Demo outline (3–5 minutes)

Run everything from `code/` in PowerShell, with `$env:DATA_DIR='..'`.

1. **S04, paused for a human (≈90 s).**
   `python -m app run --case ..\samples\UC3-S04.json --out out\UC3-S04.json --await-approval`
   - stderr shows the plan (Telemetry + Change), each verified finding, and the decision:
     `revert_config` of `CHG-7021` on `inventory-service`.
   - Point out IP6. Inventory's TTL change (02:17) leads to inventory errors at 02:20, before checkout's onset
     at 02:25. The checkout deploy `DEP-3034` (02:28) comes after the onset, so it is rejected.
   - Nothing has been written yet. `out\UC3-S04.json` does not exist and `mock_system/` has no new lines.
2. **Approve on the screen (≈60 s).** `python -m app dashboard`, then open http://127.0.0.1:8765.
   - S04 is selected first under "Awaiting approval". The top of the page shows the status ("Awaiting approval.
     Nothing has been written yet."), the action "Revert config change CHG-7021" and the exact target
     `inventory-service · cache.ttl_s: 3 → 300 (the recorded old value)`. Below them is the plain-English why.
   - The evidence timeline separates the two services. 02:17 CHG-7021 (Likely cause), 02:20 inventory-service
     (Failed first), 02:25 checkout-api (Failing), 02:28 DEP-3034 (Ruled out: not before checkout's onset), 02:37
     alert.
   - Type a reviewer name and click **Approve**. The status changes to Approved and the run moves to "Decided".
   - No API key? `python -m tests.fixture_dashboard` serves the same screen on scripted test-double runs (S04 and
     S01 pending, S02 rejected, S05 missing evidence) at http://127.0.0.1:8766, with a TEST FIXTURE banner.
3. **Show what was written (≈60 s).**
   - `out\UC3-S04.json` has `approval.status = approved, by = screen`.
   - `..\mock_system\itsm_incidents.jsonl` has one ticket; `..\mock_system\ops_actions.jsonl` has one
     `revert_config` with `executed: false`.
   - `out\traces\<run_id>.jsonl` has each model call (model, attempt, latency, tokens, rate-limit headers),
     each tool call, the gates and the verification results.
   - Run `python -m app approve <run_id> --action approve` again. It exits 2 and writes no duplicate events.
4. **S03, a different team (≈45 s).**
   `python -m app run --case ..\samples\UC3-S03.json --out out\UC3-S03.json`
   - The CPU alert sends only the Resource specialist. The load profile is about 515 rps against a 232 rps
     same-time baseline (×2.2), so the decision is `scale_up`, which needs no approval and is saved at once.
5. **Optional: S05.** The IP2 stop happens before any model call: 0 model calls, and a ticket that asks the
   service team to restore monitoring.
