# How AI coding tools were used

This is a truthful timeline. The AZ4C hooks record sessions opened on this repository folder (or `code/`);
this log adds no events by hand.

## 14 Dec: first implementation (ChatGPT/Codex + GitHub Copilot CLI)

- ChatGPT/Codex helped with planning, inspected the pack, and ran independent local QA of the offline tests.
- GitHub Copilot CLI made the source edits under `code/`. Its hooks recorded this activity: the AZ4C snapshot
  for this repository was last written by Copilot on 14 Dec at 17:10:47.
- That build was never run against a live model. Its defects (summarised in the 15 Dec plan): a run paused
  by default; it refused to overwrite `--out`; `eval` dropped failed cases and wrote no `score.json`; the code
  overrode the model's team choice; an invalid model reply raised an error instead of being retried; there was
  no Retry-After handling or per-run budget; and startup re-created old result files.

## 15 Dec, morning: planning session (Claude Code), **not recorded**

- A Claude Code planning session reviewed the 14 Dec build, the data and the policy. It ran an independent
  read-only check of all 23 authored labels, read Groq's free-tier limits, and wrote the plan this build
  follows.
- **It was opened on the parent folder `...\A4ZC`, which has no `.claude/` hooks, so the AZ4C hooks did not run
  and that session is not in the activity log.** It is disclosed here rather than reconstructed; no events
  were faked.

## 15 Dec, from 12:32 IST: implementation session (Claude Code, Claude Opus 5.5), recorded

Opened on the repository root, so the project hooks ran. `py check_setup.py` reported ALL SET. The snapshot
file was rewritten at 12:32:16 and again at 12:37:02 as prompts arrived, and `seen-*` events kept being
queued and sent during the session. Work done in this session:

1. **Recording and prerequisites.** Proved recording, then installed Python 3.12.10 from python.org
   (`py install 3.12`) to clear the checker's 3.12 note.
2. **Baseline and key.** Made a local baseline commit of the starter plus the 14 Dec work (`core.autocrlf=false`,
   no push). Wrote the Groq key into `code/.env` without printing it.
3. **Live provider check.** Checked the three role models (JSON mode, tool calls, `reasoning_effort`, rate-limit
   headers).
4. **Rebuild.** Rebuilt the agent layer: an orchestrator and four tool-using specialists in a LangGraph
   `StateGraph`, with deterministic verification, gates, retries and a budget. Rewrote the policy as testable
   rules, plus the runtime, CLI, outbox, mock records and approval screen. Dropped the LangGraph
   checkpoint/interrupt recovery and the `change` edit flow.
5. **Offline tests.** Wrote 90 offline tests with explicit test doubles.
6. **Labels.** Re-derived the label evidence (`tests/LABELS.md`) with a throwaway SQL script that does not
   import `app/`.
7. **Live runs.** Ran the approval path live: S04 approved on the screen, S02 rejected, a repeat approve
   refused. Ran the sample and authored evals against Groq.
8. **Fixes from the live eval.** The authored eval exposed three defects: 429 attempts counted toward the
   call cap, orchestrator revisions named tools that don't exist, and a change finding could not have a null
   target. All three were fixed and are covered by offline tests.
9. **Final live verification (14:27–14:37 IST).** The first Groq key's daily quota was spent, and a Gemini key
   got HTTP 403 (a billing-account problem), so the candidate added a second Groq key, `GROQ_API_KEY_SECOND`.
   A throwaway runner set `GROQ_API_KEY` from it inside the process; the key was never printed or passed on a
   command line, and the app was unchanged. Results: samples 100.0 (5/5) and authored 96.9 (22/23), with
   21 verified-evidence decisions, 1 IP2 stop and 1 technical fallback (ALR-0168). The fallback model was never
   used. Details are in `README.md` and `tests/score.json`.

The scores, model calls, tokens and 429 counts in `README.md` and `tests/score.json` come from those live runs.

## What the candidate reviewed

*To be completed by the candidate before submission:*

- [ ] The label table in `tests/LABELS.md` (sign-off at the bottom)
- [ ] The policy conventions in `README.md` (thresholds that the policy text leaves open)
- [ ] One full trace (`out/traces/<run_id>.jsonl`) and the mock records of an approved run
- [ ] The demo in `docs/demo.md`, run end to end
