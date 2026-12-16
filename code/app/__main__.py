"""UC3 incident root-cause desk CLI.  Exit codes: 0 ok or pending, 2 bad input/config, 1 unexpected."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
import sys
from pathlib import Path
from typing import Any

from .llm import ConfigError, resolve_models
from .runtime import CODE_DIR, REPO_DIR, InputError, Runtime


def load_env(path: Path) -> None:
    """KEY=value lines from code/.env; the process environment wins."""
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key and not key.startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


def runtime() -> Runtime:
    resolve_models()                      # fail up front: no provider, no run
    return Runtime(Path(os.environ.get("DATA_DIR") or REPO_DIR))


def read_json(path: str) -> dict[str, Any]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise InputError(f"cannot read case {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise InputError(f"case {path} is not a JSON object")
    return value


def cmd_run(args: argparse.Namespace) -> int:
    mode = "await" if args.await_approval else "auto" if args.auto_approve else "plain"
    print(json.dumps(runtime().run(read_json(args.case), Path(args.out), mode)))
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    print(json.dumps(runtime().approve(args.run_id, args.action, by="cli", reviewer=args.reviewer,
                                       comment=args.comment)))
    return 0


def score_case(result: dict[str, Any], expected: dict[str, Any]) -> tuple[float, list[str]]:
    """Equal weight per scored field present in the expected file."""
    checks: dict[str, bool] = {}
    for key in ("decision", "needs_human", "root_cause_service", "root_cause_ref", "fix_target"):
        if key in expected:
            checks[key] = result.get(key) == expected[key]
    if "reason_code" in expected:
        accepted = expected["reason_code"] if isinstance(expected["reason_code"], list) else [expected["reason_code"]]
        checks["reason_code"] = result.get("reason_code") in accepted
    if "amount" in expected:
        want, got = expected["amount"], result.get("amount")
        if isinstance(want, dict):
            checks["amount"] = isinstance(got, (int, float)) and abs(got - want["value"]) <= want.get("tolerance", 0)
        else:
            checks["amount"] = got == want
    if "must_cite" in expected:
        checks["must_cite"] = set(expected["must_cite"]) <= set(result.get("citations", []))
    if "key_numbers" in expected:
        numbers = set(_numbers(result))
        checks["key_numbers"] = all(float(n) in numbers for n in expected["key_numbers"])
    return (sum(checks.values()) / len(checks) if checks else 0.0), [k for k, ok in checks.items() if not ok]


def _numbers(value: Any):
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        yield float(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _numbers(item)
    elif isinstance(value, list):
        for item in value:
            yield from _numbers(item)


def decision_path(rt, run_id: str, result: dict[str, Any]) -> tuple[str, int]:
    """How the run reached its decision (from its own trace) and how many calls the fallback model served."""
    trace = rt.out_dir / "traces" / f"{run_id}.jsonl"
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    fallback_calls = sum(e["kind"] == "model_fallback" for e in events)
    if result.get("escalated_because"):
        return f"technical fallback: {result['escalated_because']}", fallback_calls
    last = ([e for e in events if e["kind"] == "decision"] or [{}])[-1]
    if last.get("source") == "orchestrator":
        return "verified evidence: orchestrator agreed", fallback_calls
    if last.get("source") == "policy":
        return f"verified evidence: orchestrator overruled ({last['overruled'][0]})", fallback_calls
    return ("IP2 coverage stop" if last.get("rule") == "IP2" else "unknown"), fallback_calls


def cmd_eval(args: argparse.Namespace) -> int:
    cases_dir = Path(args.cases).resolve()
    expected_dir = cases_dir / "expected" if (cases_dir / "expected").is_dir() else cases_dir.parent / "expected"
    rt = runtime()
    scores: dict[str, float] = {}
    misses: dict[str, list[str]] = {}
    totals = {"model_calls": 0, "tokens": 0, "rate_limited": 0, "model_fallback_calls": 0}
    paths: dict[str, str] = {}
    for path in sorted(cases_dir.glob("*.json")):
        name = path.stem
        try:
            case = read_json(str(path))
            expected = read_json(str(expected_dir / path.name))
            status = rt.run(case, CODE_DIR / "out" / "eval" / path.name, mode="auto")
            for key in ("model_calls", "tokens", "rate_limited"):
                totals[key] += status.get(key, 0)
            result = json.loads((CODE_DIR / "out" / "eval" / path.name).read_text(encoding="utf-8"))
            scores[name], misses[name] = score_case(result, expected)
            paths[name], fallback_calls = decision_path(rt, status["run_id"], result)
            totals["model_fallback_calls"] += fallback_calls
        except Exception as exc:                     # a failed case scores 0 and the batch continues
            scores[name], misses[name] = 0.0, [f"run failed: {type(exc).__name__}: {exc}"]
            paths[name] = "run failed"
            if rt.last_budget:
                totals["model_calls"] += rt.last_budget.calls
                totals["tokens"] += rt.last_budget.tokens
                totals["rate_limited"] += rt.last_budget.rate_limited
            print(f"{name}: run failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"{name}  {scores[name]:.2f}  [{paths[name]}]" + (f"  missed: {', '.join(misses[name])}" if misses[name] else ""))
    total = round(100 * sum(scores.values()) / len(scores), 1) if scores else 0.0
    kinds = Counter(v.split(":")[0] for v in paths.values())
    # how often the orchestrator's single proposal matched the verified-evidence decision without help
    first_try = {"agreed": sum(v.endswith("orchestrator agreed") for v in paths.values()),
                 "overruled": sum("orchestrator overruled" in v for v in paths.values())}
    print(f"Score: {total} over {len(scores)} cases ({sum(s == 1.0 for s in scores.values())} fully correct) | "
          f"model calls {totals['model_calls']}, tokens {totals['tokens']}, 429s {totals['rate_limited']}, "
          f"fallback-model calls {totals['model_fallback_calls']}")
    print("Decision paths: " + ", ".join(f"{k} {n}" for k, n in sorted(kinds.items()))
          + f" | orchestrator agreed {first_try['agreed']}, overruled {first_try['overruled']}")
    if cases_dir.is_relative_to(CODE_DIR / "tests"):
        report = {"score": total, "cases": len(scores), "fully_correct": sum(s == 1.0 for s in scores.values()),
                  "per_case": scores, "missed": {k: v for k, v in misses.items() if v}, **totals,
                  "decision_paths": dict(sorted(kinds.items())), "decision_path": paths,
                  "orchestrator_first_try": first_try,
                  "models": {k: f"{v.provider}:{v.model}" for k, v in resolve_models().items()},
                  "weights": "equal weight per scored field present in each expected file"}
        (CODE_DIR / "tests" / "score.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {CODE_DIR / 'tests' / 'score.json'}")
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    from .dashboard import create_app
    # approving calls no model, so the screen does not need provider keys
    create_app(Runtime(Path(os.environ.get("DATA_DIR") or REPO_DIR))).run(host=args.host, port=args.port, debug=False)
    return 0


def main(argv: list[str] | None = None) -> int:
    load_env(CODE_DIR / ".env")
    parser = argparse.ArgumentParser(prog="python -m app", description="UC3 incident root-cause desk")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("run", help="diagnose one case and save the decision")
    p.add_argument("--case", required=True)
    p.add_argument("--out", required=True)
    gate = p.add_mutually_exclusive_group()
    gate.add_argument("--auto-approve", action="store_true", help="approve at the approval step")
    gate.add_argument("--await-approval", action="store_true",
                      help="pause rollback/revert/restart for a human (approve CLI or dashboard)")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("eval", help="run every case in a folder and score it against expected/")
    p.add_argument("--cases", required=True)
    p.set_defaults(func=cmd_eval)
    p = sub.add_parser("approve", help="approve or reject a pending run")
    p.add_argument("run_id")
    p.add_argument("--action", required=True, choices=["approve", "reject", "change"])
    p.add_argument("--reviewer")
    p.add_argument("--comment")
    p.set_defaults(func=cmd_approve)
    p = sub.add_parser("dashboard", help="serve the approval screen on 127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1", help="0.0.0.0 only inside a container published on loopback")
    p.set_defaults(func=cmd_dashboard)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (InputError, ConfigError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"unexpected error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
