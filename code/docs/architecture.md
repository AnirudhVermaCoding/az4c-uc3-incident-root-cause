# Architecture and trust boundaries

```mermaid
flowchart TD
    A[Case alert_id] --> O[LLM orchestrator route]
    O --> P[Provider specialist]
    O --> C[Changes and dependencies specialist]
    P <-->|parallel| C
    P --> S[Deterministic policy evaluator]
    C --> S
    O --> T[Telemetry specialist when needed]
    O --> R[Resources specialist]
    T --> S
    R --> S
    S --> V[Draft 2020-12 + Pydantic validation]
    V --> Q{Approval required?}
    Q -->|yes| I[Pure LangGraph interrupt]
    I --> U[CLI or loopback dashboard]
    U -->|approve / reject / bounded change| I
    Q -->|no| F[Finalize]
    I --> F
    F --> X[SQLite outbox]
    X --> M[Atomic idempotent mock JSONL replay]
    F --> J[Atomic result JSON]
```

The orchestrator uses the configured Gemini adapter; specialists use the
configured model set with the same bounded transient retry/fallback behavior.
No model selects a root cause or performs an operation. It may route and name
tools only; replies are validated against strict Pydantic contracts. Provider
and change checks run concurrently, and the deterministic IP3 provider rule
wins over any internal candidate. Telemetry can be skipped after a provider
overlap; resources and both safety-critical primary checks are mandatory.

The evidence boundary consists of parameterized, read-only SQLite access and
small typed document facts. SQL identifiers are fixed in code, all values are
bound parameters, and the SQLite connection is query-only. Runbooks contribute
normal p95 values and allowed-fix references. Change notes contribute only
service, setting, and old/new values after a constrained heading parse.
Commit messages, prose, and arbitrary document bodies are excluded from model
prompts. In particular, instruction-like strings in change/deployment source
fields remain opaque, unused source text.

Policy evaluation uses valid distinct metric minutes in `[T-60,T)`, rejects
future data, and never fills missing values. Signal episodes are tracked
separately for errors and latency, with known healthy predecessors and a strict
1–15 minute change-to-episode delay. Dependency failures are compared before
the alerting service. Provider intervals use half-open overlap; maintenance is
excluded. Memory and traffic checks use fixed windows and documented sample
minimums. If a target is missing, ambiguous, unsupported, or not in the service
allowlist, the system escalates instead of inventing an operation.

LangGraph's SQLite checkpointer stores pre-approval state so a restarted
approval resumes without replaying model work. The outbox uses stable event IDs
and SQLite uniqueness; JSON and JSONL files are replaced atomically. Dashboard
approval includes the current proposal hash to protect against stale reviews.
Traces retain routes, tool names, elapsed times, usage counts, policy rules and
attempt numbers while omitting model prompts, replies, secrets, and free-form
source text.
