# Runbook: checkout-api

**Team:** Checkout · **Tier:** 1 · **Depends on:** payment-adapter, inventory-service, order-service, auth-service

## Normal behaviour
Error rate under 1%. p95 latency around 220 ms at peak. CPU under 80%. Memory steady between 40% and 60%.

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
Checkout depends on payments, inventory, orders and auth. When checkout errors, look at those services first: checkout usually fails because something under it did.

*Synthetic and fictional data.*
