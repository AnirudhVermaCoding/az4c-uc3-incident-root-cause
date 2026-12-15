# Postmortem PM-4: Notification memory leak

**Service:** notification-service

## What happened
Memory climbed for six hours until workers crashed. A rolling restart fixed it; the root cause was a queue consumer bug.

## Actions
- Add a check to the runbook
- Share at the weekly reliability review

*Synthetic and fictional data.*
