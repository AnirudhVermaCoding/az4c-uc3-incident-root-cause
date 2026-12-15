"""UC3 incident diagnosis CLI."""

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from .runtime import CODE_DIR, REPO_DIR, IncidentRuntime


def load_env_file(path: Path) -> None:
    """Load starter KEY=value settings without overriding the process environment."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


load_env_file(CODE_DIR / ".env")
DATA_DIR = Path(os.environ.get("DATA_DIR", REPO_DIR))


def run_case(case: dict[str, Any], auto_approve: bool, out_path: Path | None = None) -> dict[str, Any]:
    destination = out_path or CODE_DIR / "out" / "results" / f"{case.get('case_id', 'incident')}.json"
    runtime = IncidentRuntime(DATA_DIR)
    try:
        return runtime.start(case, destination, auto_approve)
    finally:
        runtime.close()


def approve(
    run_id: str,
    action: str,
    change: dict[str, Any] | None = None,
    expected_hash: str | None = None,
) -> dict[str, Any]:
    runtime = IncidentRuntime(DATA_DIR)
    try:
        return runtime.approve(run_id, action, change, expected_hash)
    finally:
        runtime.close()


def score_case(result: dict[str, Any], expected: dict[str, Any]) -> float:
    checks: list[bool] = []
    for field in ("decision", "needs_human", "root_cause_service", "root_cause_ref", "fix_target"):
        if field in expected:
            checks.append(result.get(field) == expected[field])
    if "reason_code" in expected:
        acceptable = expected["reason_code"]
        if not isinstance(acceptable, list):
            acceptable = [acceptable]
        checks.append(result.get("reason_code") in acceptable)
    if "amount" in expected:
        wanted = expected["amount"]
        actual = result.get("amount")
        if isinstance(wanted, dict) and "value" in wanted:
            tolerance = float(wanted.get("tolerance", expected.get("amount_tolerance", 0)))
            actual_number = (
                float(actual)
                if isinstance(actual, (float, int)) and not isinstance(actual, bool)
                else None
            )
            checks.append(
                actual_number is not None
                and abs(actual_number - float(wanted["value"])) <= tolerance
            )
        elif isinstance(wanted, (float, int)) and not isinstance(wanted, bool):
            tolerance = float(expected.get("amount_tolerance", 0))
            actual_number = (
                float(actual)
                if isinstance(actual, (float, int)) and not isinstance(actual, bool)
                else None
            )
            checks.append(
                actual_number is not None
                and abs(actual_number - float(wanted)) <= tolerance
            )
        else:
            checks.append(actual == wanted)
    required_cites = expected.get("must_cite", expected.get("cite_ids"))
    if required_cites is not None:
        checks.append(set(required_cites).issubset(set(result.get("citations", []))))
    if "citations" in expected:
        checks.append(result.get("citations") == expected["citations"])
    return sum(checks) / len(checks) if checks else 0.0


def cmd_run(args: argparse.Namespace) -> None:
    case = json.loads(Path(args.case).read_text(encoding="utf-8"))
    output = run_case(case, args.auto_approve, Path(args.out))
    print(json.dumps({
        "run_id": output.get("run_id"),
        "status": output.get("status", output.get("approval_status")),
        "proposal_hash": output.get("proposal_hash"),
        "out": str(Path(args.out).resolve()),
    }))


def cmd_approve(args: argparse.Namespace) -> None:
    change = None
    if args.change_file:
        change = json.loads(Path(args.change_file).read_text(encoding="utf-8"))
        if isinstance(change, dict) and isinstance(change.get("proposal"), dict):
            change = change["proposal"]
    output = approve(args.run_id, args.action, change, args.proposal_hash)
    print(json.dumps({
        "run_id": output.get("run_id"),
        "status": output.get("status", output.get("approval_status")),
        "proposal_hash": output.get("proposal_hash"),
    }))


def cmd_eval(args: argparse.Namespace) -> None:
    cases_dir = Path(args.cases).resolve()
    expected_dir = cases_dir / "expected"
    if not expected_dir.is_dir():
        expected_dir = cases_dir.parent / "expected"
    measured_scores: list[float] = []
    for case_path in sorted(cases_dir.glob("*.json")):
        case_id = case_path.stem
        try:
            case = json.loads(case_path.read_text(encoding="utf-8"))
            expected_path = expected_dir / case_path.name
            if not expected_path.is_file():
                raise FileNotFoundError(f"Expected answer not found: {expected_path}")
            expected = json.loads(expected_path.read_text(encoding="utf-8"))
            result = run_case(
                case,
                auto_approve=True,
                out_path=CODE_DIR / "out" / "results" / f"eval-{uuid.uuid4()}-{case_path.name}",
            )
            if result.get("status") == "pending":
                raise RuntimeError("auto-approved evaluation unexpectedly paused")
            score = score_case(result, expected)
            measured_scores.append(score)
            print(f"{case_id}  {score:.2f}")
        except Exception as exc:
            print(f"{case_id}  unmeasured: {type(exc).__name__}: {exc}", file=sys.stderr)
    total = round(100 * sum(measured_scores) / len(measured_scores), 1) if measured_scores else None
    print(f"Score: {total if total is not None else 'pending'} over {len(measured_scores)} measured cases")


def cmd_dashboard(args: argparse.Namespace) -> None:
    from .dashboard import create_app

    create_app(DATA_DIR).run(host="127.0.0.1", port=args.port, debug=False)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app", description="UC3 incident root-cause desk")
    sub = parser.add_subparsers(dest="command", required=True)

    command = sub.add_parser("run", help="diagnose an alert and write a proposal")
    command.add_argument("--case", required=True, help="case JSON file")
    command.add_argument(
        "--out",
        required=True,
        help="new final-result path; pending and rejected runs do not create it",
    )
    command.add_argument("--auto-approve", action="store_true", help="approve at the approval step")
    command.set_defaults(func=cmd_run)

    command = sub.add_parser("eval", help="evaluate cases against expected outputs")
    command.add_argument("--cases", required=True, help="folder containing case JSON files")
    command.set_defaults(func=cmd_eval)

    command = sub.add_parser("approve", help="resume a pending approval")
    command.add_argument("run_id")
    command.add_argument("--action", required=True, choices=["approve", "reject", "change"])
    command.add_argument("--change-file", help="bounded updated proposal JSON for --action change")
    command.add_argument("--proposal-hash", help="optional current proposal revision token")
    command.set_defaults(func=cmd_approve)

    command = sub.add_parser("dashboard", help="serve the loopback approval dashboard")
    command.add_argument("--port", type=int, default=8765)
    command.set_defaults(func=cmd_dashboard)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
