# Runbook: search-service

**Team:** Catalogue · **Tier:** 2 · **Depends on:** inventory-service

## Normal behaviour
Error rate under 1%. p95 latency around 95 ms at peak. CPU under 80%. Memory steady between 40% and 60%.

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
Search can be scaled out safely. During sales, CPU above 90% with traffic at twice normal is expected and is fixed by scaling up.

*Synthetic and fictional data.*
