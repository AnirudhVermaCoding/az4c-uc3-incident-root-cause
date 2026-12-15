# Runbook: payment-adapter

**Team:** Payments · **Tier:** 1 · **Depends on:** no internal services · **Outside provider:** PayNimbus payment gateway

## Normal behaviour
Error rate under 1%. p95 latency around 310 ms at peak. CPU under 80%. Memory steady between 40% and 60%.

## Symptoms and likely causes
- **Errors above 5%:** a recent deployment or config change on this service or a dependency; an outside provider outage.
- **Latency above twice normal:** a slow dependency, or a code change that added work to each request.
- **Memory climbing steadily:** a leak. See below.
- **CPU above 90% with high traffic:** load.

## Safe fixes
- `rollback`
- `revert_config`
- `restart`

## Notes
Most payment errors come from the PayNimbus gateway, not from our code. Check the provider status before anything else.

*Synthetic and fictional data.*
