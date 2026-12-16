# Architecture

```mermaid
flowchart TD
    CASE["case.json<br/>alert_id"] --> PRE["preflight (deterministic tools)<br/>alert, dependency closure, IP2 coverage, candidate refs"]
    PRE -->|"IP2 fails: fewer than 30 usable minutes"| DEC
    PRE --> PLAN["Orchestrator · plan (LLM)<br/>chooses specialists, questions, tools"]
    PLAN --> GATE{"coverage / gap gate<br/>(deterministic)"}
    GATE -->|"required specialist missing<br/>(at most 2 revisions)"| REV["Orchestrator · revise (LLM)"]
    REV --> GATE
    GATE -->|"still missing after 2 revisions"| ADD["gate_added"] --> SPEC
    GATE -->|pending dispatch| SPEC
    subgraph SPEC["Specialists (LLM + tools, at most 1 follow-up tool round)"]
        TEL["Telemetry<br/>metric_coverage · signal_episodes · metric_window"]
        PRV["Provider<br/>provider_incidents · runbook_section"]
        CHG["Change & Dependency<br/>dependency_graph · candidate_changes · change_note_facts · signal_episodes"]
        RES["Resource Pressure<br/>memory_trend · load_profile · allowed_fixes"]
    end
    SPEC --> VER{"verify (deterministic)<br/>IDs and times grounded in own tool outputs,<br/>classification recomputed by policy.py"}
    VER -->|"feedback, up to 2 retries"| SPEC
    VER -->|"still wrong: unverified, IP9"| DEC
    VER --> GATE
    GATE -->|"all required evidence verified"| DEC["Orchestrator · decide (LLM)<br/>one DecisionProposal,<br/>logged as agreed or overruled"]
    DEC --> PC{"policy.decide on verified facts<br/>(findings must back its cause)"}
    PC -->|"decision, or escalate IP9"| RESULT["result: schema + invariants"]
    RESULT -->|"plain run / --auto-approve / no approval needed"| FIN
    RESULT -->|"--await-approval and needs_human"| PEND["pending proposal<br/>out/workflow.sqlite"]
    PEND --> UI["approval screen (127.0.0.1)<br/>or approve CLI"]
    UI -->|reject| NOTHING["nothing written"]
    UI -->|"approve: fingerprint unchanged"| FIN["finalize: one DB transaction<br/>(status + result + outbox)"]
    FIN --> OUTBOX["outbox replay (idempotent by event_id)"]
    OUTBOX --> ITSM["mock_system/itsm_incidents.jsonl"]
    OUTBOX --> OPS["mock_system/ops_actions.jsonl"]
    FIN --> OUT["--out result.json (atomic)"]

    DATA[("DATA_DIR<br/>ops.sqlite + docs/")] -. "read-only, parameterised" .-> TOOLS["Toolbox (agents.py)<br/>typed read-only tools"]
    TOOLS -.-> PRE
    TOOLS -.-> SPEC
    LLMN["llm.py: Groq/Gemini, retries, Retry-After,<br/>fallback model, per-run budget"] -.-> PLAN & REV & SPEC & DEC
    TRACE["out/traces/&lt;run_id&gt;.jsonl<br/>every model call, tool call, gate, verify"] -.- LLMN
```

## Responsibilities

| Module | Owns |
| --- | --- |
| `data.py` | Read-only SQLite and document access. Change notes give header fields only; commit messages are never selected. |
| `policy.py` | The incident policy as small rules (IP2–IP10), `gather_facts`, `decide`, the coverage gate and `build_result`. |
| `agents.py` | Tools and their Pydantic argument checks, the specialists and the orchestrator, verification, and the LangGraph `StateGraph`. |
| `llm.py` | The OpenAI-compatible HTTP client: typed outcomes, retries, fallback, budget, and a log entry per attempt. |
| `runtime.py` | Run modes, schema validation, the SQLite run store, the outbox, the mock records, traces and approval. |
| `dashboard.py` | The approval screen: a Flask page on the loopback address that uses the same approval service as the CLI. |
| `__main__.py` | `run`, `eval`, `approve`, `dashboard`, with exit codes 0/2/1. |
| `api.py`, `tasks.py` | Optional job path: FastAPI returns 202 and a task id; a Celery worker runs `Runtime.run` with a LangGraph SQLite checkpoint. See [async.md](async.md). |

The model never sees free text written by people (commit messages, change-note bodies, runbook prose,
allowlist notes). It sees only typed facts with a source tag. The deterministic policy decides from verified
evidence. A finding is accepted only when it matches the recomputed rule and cites only what its own tools
returned. The orchestrator's decision proposal is recorded as agreed or overruled, but it cannot change the
decision.
