"""Benchmark the job API: submit latency, status latency under load, and end-to-end throughput.

Not a test (pytest does not collect it). Point it at the compose stack running the scripted test double, so no
provider is called:

    $env:APP_LLM_FACTORY="tests.doubles:env_factory"; $env:FAKE_LLM_DELAY_MS="300"
    # before: the workflow runs inside the request (Celery eager mode), no workers
    $env:CELERY_TASK_ALWAYS_EAGER="1"; docker compose up -d --force-recreate api; docker compose stop worker
    python tests/bench_async.py --label before-inline
    # after: 202 + Celery workers
    $env:CELERY_TASK_ALWAYS_EAGER="0"; docker compose up -d --force-recreate --scale worker=4 api worker
    python tests/bench_async.py --label after-4-workers

Each run bursts --runs submissions from --clients threads (unique Idempotency-Key each), then polls every task
to a final state. A side thread probes GET /api/tasks/<id> every 200 ms to show how the API answers under load.
"""
from __future__ import annotations

import argparse
import json
import statistics
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

CODE = Path(__file__).resolve().parents[1]
FINAL = {"succeeded", "failed", "awaiting_approval", "rejected"}


def pct(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    s = sorted(values)
    return s[min(len(s) - 1, round(p / 100 * (len(s) - 1)))]


def ms(values: list[float]) -> dict[str, float]:
    return {k: round(v * 1000, 1) for k, v in
            {"p50": pct(values, 50), "p95": pct(values, 95), "p99": pct(values, 99), "max": max(values)}.items()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--label", required=True)
    ap.add_argument("--runs", type=int, default=48)
    ap.add_argument("--clients", type=int, default=32)
    ap.add_argument("--timeout", type=float, default=600)
    args = ap.parse_args()
    cases = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((CODE / "tests" / "cases").glob("*.json"))]
    client = httpx.Client(base_url=args.url, timeout=args.timeout,
                          limits=httpx.Limits(max_connections=args.clients + 8))
    health = client.get("/api/health").json()

    probe_ids: list[str] = []
    probe_lat: list[float] = []
    stop = threading.Event()

    def probe() -> None:
        while not stop.is_set():
            if probe_ids:
                t = time.perf_counter()
                client.get(f"/api/tasks/{probe_ids[0]}")
                probe_lat.append(time.perf_counter() - t)
            time.sleep(0.2)

    done: dict[str, tuple[float, str]] = {}

    def submit(i: int) -> tuple[float, float, int, str]:
        t0 = time.perf_counter()
        r = client.post("/api/runs", json={"case": cases[i % len(cases)], "mode": "auto"},
                        headers={"Idempotency-Key": uuid.uuid4().hex})
        lat = time.perf_counter() - t0
        tid = r.json().get("task_id", "")
        if tid and not probe_ids:
            probe_ids.append(tid)
        if tid and (state := client.get(f"/api/tasks/{tid}").json()["state"]) in FINAL:
            done[tid] = (t0 + lat, state)                  # inline mode: finished when the POST returned
        return t0, lat, r.status_code, tid

    prober = threading.Thread(target=probe, daemon=True)
    prober.start()
    wall0 = time.perf_counter()
    with ThreadPoolExecutor(args.clients) as pool:
        subs = list(pool.map(submit, range(args.runs)))
        submit_wall = time.perf_counter() - wall0
        started = {tid: t0 for t0, _, code, tid in subs if code == 202}
        while len(done) < len(started) and time.perf_counter() - wall0 < args.timeout:
            todo = [t for t in started if t not in done]
            states = pool.map(lambda t: (t, client.get(f"/api/tasks/{t}").json()["state"]), todo)
            now = time.perf_counter()
            for tid, state in states:
                if state in FINAL:
                    done[tid] = (now, state)
            time.sleep(0.05)
    stop.set()
    end = max((t for t, _ in done.values()), default=time.perf_counter())
    e2e = [done[t][0] - started[t] for t in done]
    report = {
        "label": args.label, "runs": args.runs, "clients": args.clients, "health": health,
        "submit_status_codes": sorted({code for _, _, code, _ in subs}),
        "submit_latency_ms": ms([lat for _, lat, _, _ in subs]),
        "submit_throughput_rps": round(args.runs / submit_wall, 1),
        "status_probe_latency_ms": ms(probe_lat) if probe_lat else None,
        "end_to_end_s": {k: round(v / 1000, 2) for k, v in ms(e2e).items()} if e2e else None,
        "completed": len(done), "final_states": {s: sum(1 for _, x in done.values() if x == s)
                                                 for s in {x for _, x in done.values()}},
        "runs_per_min": round(len(done) / (end - wall0) * 60, 1),
        "total_wall_s": round(end - wall0, 2),
    }
    out = CODE / "out" / "bench" / f"{args.label}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f"wrote {out}  (median of submit latencies: {statistics.median(l for _, l, _, _ in subs) * 1000:.0f} ms)")


if __name__ == "__main__":
    main()
