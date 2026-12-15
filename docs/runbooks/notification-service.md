# Runbook: notification-service

**Team:** Platform · **Tier:** 2 · **Depends on:** no internal services · **Outside provider:** TextRelay SMS gateway

## Normal behaviour
Error rate under 1%. p95 latency around 80 ms at peak. CPU under 80%. Memory steady between 40% and 60%.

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
Notification workers can leak memory when the SMS queue backs up. A rolling restart is safe and loses no messages; the queue is durable.

*Synthetic and fictional data.*
