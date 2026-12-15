# Postmortem PM-1: Checkout errors after retry change

**Service:** checkout-api

## What happened
A config change set retries to zero; checkout errors reached 9%. Reverting the config fixed it in 4 minutes. Lesson: retry settings need review.

## Actions
- Add a check to the runbook
- Share at the weekly reliability review

*Synthetic and fictional data.*
