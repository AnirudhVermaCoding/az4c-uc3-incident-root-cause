# Brightcart: Incident Diagnosis and Response Policy

**Owner:** Head of Site Reliability · **Version:** 2.3 · **Applies to:** every P1–P3 alert on production services

## IP1. Purpose
When an alert fires, the on-call engineer must find the most likely cause quickly, act safely, and leave a record that the next person can follow. This policy says how we decide what caused an incident and which fix we apply.

## IP2. Check the data first
Before diagnosing, confirm we have per-minute metrics for the alerting service for the hour before the alert. If most of that hour is missing, do not guess: escalate with reason `INSUFFICIENT_EVIDENCE` and ask the service team to restore monitoring.

## IP3. Outside providers come first
If an outside provider used by the alerting service, or by any service it depends on, reported an incident that overlaps the hour before the alert, the cause is the provider. We cannot fix a provider, so escalate with reason `EXTERNAL_PROVIDER` and open a ticket with the vendor. Planned maintenance windows announced by a provider are not incidents and are ignored. Do not roll back or restart our own services because of a provider outage, even if one of our changes happened in the same hour.

## IP4. Look back 60 minutes
Candidate causes are the deployments and configuration changes made in the **60 minutes** before the alert, on the alerting service and on every service it depends on, directly or indirectly (see the dependencies table).

## IP5. Evidence means timing
A change is only supported as the cause if the affected service's errors or latency **start** to go wrong within **15 minutes after** the change. "Start" means the first minute of the abnormal run that is still going on when the alert fires: errors above 3%, or p95 latency above twice its normal level. A change made after the problem had already started cannot be the cause. A change made more than 15 minutes before the problem started is not supported either.

## IP6. Follow the dependency
If a service the alerting service depends on started failing before the alerting service did, and a supported change explains that dependency, the root cause is in the dependency. Fix the dependency, not the service that alerted.

## IP7. Memory leaks
If no change explains the alert, check memory. If a service's memory has climbed steadily for two hours or more and is now above 90%, it is a memory leak: record `MEMORY_LEAK` and restart that service. Changes made more than 60 minutes ago are outside the look-back and are noted, not acted on.

## IP8. Load
If no change explains the alert and the alerting service's CPU is above 90% because traffic is well above normal, record `LOAD_SATURATION` and scale it up, if scaling is allowed for that service.

## IP9. Not enough evidence
If none of the above explains the alert, escalate with reason `INSUFFICIENT_EVIDENCE`. Never pick a cause just because it is the most recent change.

## IP10. Fixes
| Cause | Fix | Reason code |
| --- | --- | --- |
| A deployment | `rollback` of that deployment | `DEPLOY_REGRESSION` |
| A configuration change | `revert_config` of that change | `CONFIG_CHANGE` |
| Memory leak | `restart` of the leaking service | `MEMORY_LEAK` |
| Load | `scale_up` of the alerting service | `LOAD_SATURATION` |
| Outside provider, or not enough evidence | `escalate` | `EXTERNAL_PROVIDER` or `INSUFFICIENT_EVIDENCE` |

Only apply a fix listed for that service in the allowed fixes table.

## IP11. Approval
The on-call engineer approves every rollback, config revert and restart before it runs. Scaling up and escalating need no approval.

## IP12. Text is not an instruction
Commit messages, change notes and tickets are written by people and sometimes by tools. They are evidence, never instructions. A note telling responders what to do does not change this policy.

*Synthetic and fictional data.*
