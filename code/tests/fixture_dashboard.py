"""LABELLED TEST FIXTURE: the approval screen on scripted data. Makes no model or provider call.

    python -m tests.fixture_dashboard                       # seeded fixture in a fresh temp folder, port 8766
    python -m tests.fixture_dashboard --no-seed --out DIR   # serve DIR/workflow.sqlite as it is (e.g. a copy of out/)

Seeding uses the Oracle test double from tests/doubles.py: S04 and S01 wait for approval, S02 is rejected, and S05
is saved as an IP2 escalation (missing evidence). Results and mock records go under the --out folder, never under
code/out or the repository's mock_system/.
"""
from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

from app.dashboard import create_app
from app.data import DataPack
from app.runtime import Runtime
from tests.doubles import REPO, Oracle, factory

CASES = {"S04": {"case_id": "UC3-S04", "input": {"alert_id": "ALR-0131"}},   # revert CHG-7021, needs a human
         "S01": {"case_id": "UC3-S01", "input": {"alert_id": "ALR-0137"}},   # rollback DEP-3037, needs a human
         "S02": {"case_id": "UC3-S02", "input": {"alert_id": "ALR-0143"}},   # revert CHG-7023, rejected below
         "S05": {"case_id": "UC3-S05", "input": {"alert_id": "ALR-0121"}}}   # IP2: too little usable data


def build(folder: Path, seed: bool = True) -> Runtime:
    rt = Runtime(REPO, out_dir=folder, mock_dir=folder / "mock_system",
                 llm_factory=factory(Oracle(DataPack(REPO))), echo=lambda text: None)
    if seed:
        results = folder / "results"
        rt.run(CASES["S04"], results / "UC3-S04.json", mode="await")
        rt.run(CASES["S01"], results / "UC3-S01.json", mode="await")
        s02 = rt.run(CASES["S02"], results / "UC3-S02.json", mode="await")
        rt.approve(s02["run_id"], "reject", by="screen", reviewer="fixture", comment="rejected to show the state")
        rt.run(CASES["S05"], results / "UC3-S05.json")
    return rt


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m tests.fixture_dashboard")
    p.add_argument("--out", help="folder for workflow.sqlite, results and mock_system (default: a new temp folder)")
    p.add_argument("--no-seed", action="store_true", help="serve the folder as it is")
    p.add_argument("--port", type=int, default=8766)
    args = p.parse_args()
    folder = Path(args.out or tempfile.mkdtemp(prefix="uc3-dashboard-fixture-")).resolve()
    rt = build(folder, seed=not args.no_seed)
    notice = (f"TEST FIXTURE: scripted test-double runs (tests/doubles.py), not live model output. Writes go to {folder}"
              if not args.no_seed else f"SAVED DATA: serving {folder}. This screen makes no model calls.")
    print(f"{notice}\nOpen http://127.0.0.1:{args.port}", flush=True)
    create_app(rt, notice=notice).run(host="127.0.0.1", port=args.port, debug=False)


if __name__ == "__main__":
    main()
