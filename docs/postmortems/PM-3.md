# Postmortem PM-3: Inventory cache TTL incident

**Service:** inventory-service

## What happened
A cache TTL lowered from 300s to 3s overloaded the database. Inventory errors started first, then checkout failed. Lesson: when checkout fails, check its dependencies first.

## Actions
- Add a check to the runbook
- Share at the weekly reliability review

*Synthetic and fictional data.*
