# How I used AI tools

This is a timeline reconciled against the Claude Code session transcripts on my machine and the Git history.
The AZ4C hooks record Claude Code, Cursor and Copilot sessions opened on this repository (or `code/`); I added
no events by hand. Times are IST.

## Tools at a glance

| Tool | What I used it for | In the AZ4C activity log? |
| --- | --- | --- |
| **Claude Code** (Claude Opus 5.5), my primary assistant | Planning and implementation from 15 Dec: code changes, debugging, tests, the approval screen, the FastAPI/Celery/Redis job path, live and offline verification, and submission preparation. | Yes, except one planning session on 15 Dec (below). |
| **GitHub Copilot CLI** | The first implementation on 14 Dec: it made the source edits under `code/`. | Yes (its hooks were in place). |
| **Codex** | Understanding the database, the codebase and its architectural decisions. | No: it is not one of the recorded tools. |
| **ChatGPT (Work Mode)** | Analysing the brief and the data packs, comparing use cases, discussing architecture and failure cases, drafting the longer implementation and QA prompts I then gave Claude Code, and understanding the recording and submission rules. | No: it is not one of the recorded tools. |

These are coding assistants. They are separate from the models **inside the application**: the agents call Groq
(`openai/gpt-oss-120b` for the orchestrator, `openai/gpt-oss-20b` for the specialists, `qwen/qwen3.8-27b` as a
fallback that was never needed in the live runs). The Gemini path is supported but was never run live: the key
I tried on 15 Dec got HTTP 403 (a billing-account problem).

## 14 Dec: first implementation (ChatGPT/Codex + GitHub Copilot CLI)

- ChatGPT and Codex helped with planning, inspected the pack, and ran an independent local QA pass of the
  offline tests.
- GitHub Copilot CLI made the source edits under `code/`. Its hooks recorded this activity: the AZ4C snapshot
  for this repository was last written by Copilot on 14 Dec at 17:10:47.
- That build was never run against a live model. Its defects (summarised in the 15 Dec plan): a run paused by
  default; it refused to overwrite `--out`; `eval` dropped failed cases and wrote no `score.json`; the code
  overrode the model's team choice; an invalid model reply raised an error instead of being retried; there was
  no Retry-After handling or per-run budget; and startup re-created old result files. Parts of its data access
  and policy code were kept and refactored on 15 Dec.

## 15 Dec, 12:00–12:21: planning session (Claude Code), **not recorded**

- A Claude Code session reviewed the 14 Dec build, the data and the policy. It ran an independent read-only
  check of all 23 authored labels, read Groq's free-tier limits, and wrote the plan this build follows. I chose
  the scope in that session: Part A plus the approval screen.
- **It was opened on the parent folder `...\A4ZC`, which has no `.claude/` hooks, so the AZ4C hooks did not run
  and that session is not in the activity log.** I disclose it here instead of reconstructing it; no events
  were faked. Every later Claude Code session was opened on this repository or one of its Git worktrees.

## 15 Dec, 12:27–15:05: implementation (Claude Code), recorded

A short session at 12:27 and the implementation session from 12:32 were opened on the repository root, and
`py check_setup.py` reported ALL SET in both. The snapshot file was rewritten as prompts arrived, and `seen-*`
events were queued and sent during the session.

1. **Prerequisites.** Installed Python 3.12.10 (`py install 3.12`) to clear the checker's 3.12 note.
2. **Baseline and key.** Made a local baseline commit of the starter plus the 14 Dec work (`core.autocrlf=false`).
   Wrote the Groq key into `code/.env` without printing it.
3. **Live provider check.** Checked the three role models (JSON mode, tool calls, `reasoning_effort`,
   rate-limit headers).
4. **Rebuild.** An orchestrator and four tool-using specialists in a LangGraph `StateGraph`, with deterministic
   verification, gates, retries and a budget; the policy as testable rules; the runtime, CLI, outbox, mock
   records and approval screen. The `change` edit flow was dropped.
5. **Offline tests** with explicit test doubles (90 at that point), and the label evidence in
   `tests/LABELS.md`, re-derived by a throwaway SQL script that does not import `app/`.
6. **Live runs and fixes.** The approval path ran live (S04 approved on the screen, S02 rejected, a repeat
   approve refused). The authored eval exposed three defects (429 attempts counted toward the call cap,
   revisions named tools that don't exist, a change finding could not have a null target); all three were fixed
   and covered by offline tests.
7. **Final live evals (14:27–14:37).** The first Groq key's daily quota was spent, so I added a second Groq key,
   `GROQ_API_KEY_SECOND`. A throwaway runner set `GROQ_API_KEY` from it inside the process; the key was never
   printed or passed on a command line, and the app was unchanged. Samples 100.0 (5/5), authored 96.9 (22/23).
   These are the numbers in `README.md` and `tests/score.json`; they measured the code committed as `fa3958b`.
8. **Publication.** A read-only submission audit, then the first push of the starter (unchanged) plus `code/`
   at 15:04.

## 16 Dec, 14:07–22:00: approval screen, job path, decide change (Claude Code, Git worktree), recorded

The session ran in a Git worktree of this repository. It checked recording first, ran `check_setup.py`
(ALL SET) several times, and its hook events were written to this repository's activity snapshot.

- A reviewer-first approval screen and an S04 timeline fix (`2842a89`).
- The optional FastAPI + Celery + Redis job path, its QA with a zero provider budget (test doubles, a sealed
  Docker network), and a fix for the worker-lost crash loop (`c7a7c8b`, `15a62ef`).
- An investigation of the one live miss (ALR-0168) and the change that lets verified evidence decide while the
  orchestrator proposes once (`49c4ebc`). That change was verified offline (`tests/test_decide.py`) and by one
  live S04 run (20:49, 4 Groq calls, orchestrator agreed). No live eval has been run since.
- Pushed to the public `main` at 22:00.

## 16 Dec, 22:01–22:30 and 17 Dec: demo preparation and final audit (Claude Code, Git worktrees)

- 16 Dec: a short session explained the architecture and wrote a demo recording guide (kept local, not
  committed). Its hooks were configured as in the other worktree sessions, but I did not check its recording
  separately. Afterwards, outside any Claude Code session, S04 ran live at 23:13 and 23:29 and both runs were
  approved on the screen.
- 17 Dec: this final submission audit. `check_setup.py` reported ALL SET before and after it, and its hook events
  were queued and sent during the session. It made no provider calls.

Recording checked successfully: the 15 Dec sessions from 12:27, the 16 Dec session from 14:07, and the 17 Dec
audit. Not recorded: the 15 Dec planning session on the parent folder. Not separately checked: the 16 Dec
demo-preparation session.

## How the AI-written work was verified

- **Offline tests with explicit test doubles.** `tests/doubles.py` holds a scripted model (`ScriptedLLM`) and an
  `Oracle` that answers from the deterministic facts, with hooks to inject bad replies and faults.
  `tests/conftest.py` refuses every real HTTP request, so the suite cannot reach a provider. `python -m app`
  never loads a test double; only the job path does, when `APP_LLM_FACTORY` names one.
- **Integration tests** for the job path run in Docker with blank keys, the test double and an internal network
  with no route out (`docker-compose.qa.yml`).
- **Live evaluations** on Groq on 15 Dec (above). They are single runs at temperature 0 on hosted models, so a
  re-run can differ by a case or two, and they predate the 16 Dec decide change.
- **Independent checks.** The labels were re-derived without importing `app/`; the starter files were checked
  against `pack.json` and the recording files against the baseline commit.

## What I reviewed

*To be confirmed by me before submission (records cannot establish these):*

- [ ] I understand every part of the code in `code/` and can walk through it and change it live.
- [ ] The label table in `tests/LABELS.md` (sign-off at the bottom)
- [ ] The policy conventions in `README.md` (thresholds that the policy text leaves open)
- [ ] One full trace (`out/traces/<run_id>.jsonl`) and the mock records of an approved run
- [ ] The demo in `docs/demo.md`, run end to end, and the recorded video
