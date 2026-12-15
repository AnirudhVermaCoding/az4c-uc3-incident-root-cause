# Runbook: order-service

**Team:** Orders · **Tier:** 1 · **Depends on:** inventory-service, notification-service

## Normal behaviour
Error rate under 1%. p95 latency around 140 ms at peak. CPU under 80%. Memory steady between 40% and 60%.

## Symptoms and likely causes
- **Errors above 5%:** a recent deployment or config change on this service or a dependency; an outside provider outage.
- **Latency above twice normal:** a slow dependency, or a code change that added work to each request.
- **Memory climbing steadily:** a leak. See below.
- **CPU above 90% with high traffic:** load.

## Safe fixes
- `rollback`
- `revert_config`
- `restart`
- `scale_up`

## Notes
Order-service has a known pattern of slow memory growth when caches are misconfigured. If memory climbs steadily and passes 90%, a rolling restart clears it safely.

*Synthetic and fictional data.*
