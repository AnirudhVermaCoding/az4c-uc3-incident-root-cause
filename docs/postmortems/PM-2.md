# Postmortem PM-2: Search slowdown during Mega Savings Day

**Service:** search-service

## What happened
Traffic doubled during the sale and search CPU hit 97%. Scaling to 2x fixed it. Lesson: pre-scale before planned sales.

## Actions
- Add a check to the runbook
- Share at the weekly reliability review

*Synthetic and fictional data.*
