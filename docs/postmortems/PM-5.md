# Postmortem PM-5: PayNimbus outage

**Service:** payment-adapter

## What happened
PayNimbus reported a partial outage for 40 minutes. A rollback of payment-adapter was attempted and made things worse. Lesson: check provider status first.

## Actions
- Add a check to the runbook
- Share at the weekly reliability review

*Synthetic and fictional data.*
