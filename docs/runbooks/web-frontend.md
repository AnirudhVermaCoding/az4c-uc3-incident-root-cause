# Runbook: web-frontend

**Team:** Storefront · **Tier:** 1 · **Depends on:** checkout-api, search-service, auth-service

## Normal behaviour
Error rate under 1%. p95 latency around 180 ms at peak. CPU under 80%. Memory steady between 40% and 60%.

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
Latency regressions after a deploy usually come from server-side rendering changes. Roll back first, investigate after.

*Synthetic and fictional data.*
