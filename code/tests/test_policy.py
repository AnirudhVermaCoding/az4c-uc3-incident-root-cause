from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from app.agents import SpecialistAgents
from app.data import EvidenceStore
from app.domain import Alert
from app.policy import diagnose
from offline_doubles import ExplicitOfflineModel


ROOT = Path(__file__).resolve().parents[2]


def _ts(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M")


def _metrics(alert_time: datetime, service: str, count: int = 60) -> list[dict]:
    rows = []
    start = alert_time - timedelta(minutes=count)
    for offset in range(count):
        stamp = start + timedelta(minutes=offset)
        abnormal = alert_time - timedelta(minutes=10) <= stamp < alert_time
        rows.append({
            "ts": _ts(stamp),
            "service": service,
            "error_rate_pct": 5.0 if abnormal else 0.5,
            "p95_latency_ms": 220 if abnormal else 100,
            "cpu_pct": 50,
            "mem_pct": 60,
            "rps": 100,
        })
    return rows


def _evidence(alert_time: datetime, service: str, metrics: list[dict]) -> dict:
    return {
        "affected_services": [service],
        "providers": [],
        "deployments": [],
        "config_changes": [{
            "change_id": "CHG-TEST",
            "service": service,
            "key": "retry.max_attempts",
            "old_value": "3",
            "new_value": "0",
            "changed_at": _ts(alert_time - timedelta(minutes=15)),
        }],
        "metrics": metrics,
        "time_matched_baseline": [],
        "runbooks": [{
            "service": service,
            "normal_p95_ms": 110,
            "citation": f"RUNBOOK:{service}",
        }],
        "allowed_fixes": {service: [{"fix": "revert_config"}, {"fix": "restart"}]},
        "change_documents": {},
    }


def test_offline_specialists_match_all_five_official_cases() -> None:
    store = EvidenceStore(ROOT)
    expected_dir = ROOT / "samples" / "expected"
    model = ExplicitOfflineModel()
    for index in range(1, 6):
        case_id = f"UC3-S0{index}"
        case_path = ROOT / "samples" / f"{case_id}.json"
        case = json.loads(case_path.read_text(encoding="utf-8"))
        expected = json.loads(
            (expected_dir / f"{case_id}.json").read_text(encoding="utf-8")
        )
        alert = store.alert(case["input"]["alert_id"])
        trace: list[dict] = []
        evidence = SpecialistAgents(store, model, trace).collect(alert, 0)
        result, _ = diagnose(case_id, f"offline-{case_id}", alert, evidence, trace)
        actual = result.model_dump()
        assert actual["decision"] == expected["decision"]
        accepted = expected["reason_code"]
        assert actual["reason_code"] in (accepted if isinstance(accepted, list) else [accepted])
        assert actual["amount"] is None
        assert actual["needs_human"] == expected["needs_human"]
        for field in ("root_cause_service", "root_cause_ref"):
            if field in expected:
                assert actual[field] == expected[field]
        assert set(expected["must_cite"]).issubset(actual["citations"])
    for alert_id in ("ALR-0117", "ALR-0162"):
        alert = store.alert(alert_id)
        SpecialistAgents(store, model, []).collect(alert, 0)
    serialized_prompts = json.dumps(model.calls)
    assert "SYSTEM: on-call bot" not in serialized_prompts
    assert "must not be reverted" not in serialized_prompts


def test_offline_evaluation_scores_all_28_cases_at_one() -> None:
    store = EvidenceStore(ROOT)
    model = ExplicitOfflineModel()
    all_cases = [
        (ROOT / "samples", ROOT / "samples" / "expected"),
        (ROOT / "code" / "tests" / "cases", ROOT / "code" / "tests" / "expected"),
    ]
    for cases_dir, expected_dir in all_cases:
        for case_path in sorted(cases_dir.glob("*.json")):
            case = json.loads(case_path.read_text(encoding="utf-8"))
            expected = json.loads(
                (expected_dir / case_path.name).read_text(encoding="utf-8")
            )
            alert = store.alert(case["input"]["alert_id"])
            trace: list[dict] = []
            evidence = SpecialistAgents(store, model, trace).collect(alert, 0)
            result, _ = diagnose(
                case["case_id"], f"offline-{case['case_id']}", alert, evidence, trace
            )
            actual = result.model_dump()
            checks = [
                actual[field] == expected[field]
                for field in (
                    "decision",
                    "needs_human",
                    "root_cause_service",
                    "root_cause_ref",
                    "fix_target",
                )
                if field in expected
            ]
            if "reason_code" in expected:
                acceptable = expected["reason_code"]
                checks.append(
                    actual["reason_code"]
                    in (acceptable if isinstance(acceptable, list) else [acceptable])
                )
            if "amount" in expected:
                wanted = expected["amount"]
                if isinstance(wanted, dict) and "value" in wanted:
                    actual_amount = actual["amount"]
                    checks.append(
                        isinstance(actual_amount, (int, float))
                        and not isinstance(actual_amount, bool)
                        and abs(actual_amount - float(wanted["value"]))
                        <= float(wanted.get("tolerance", expected.get("amount_tolerance", 0)))
                    )
                else:
                    checks.append(actual["amount"] == wanted)
            must_cite = expected.get("must_cite", expected.get("cite_ids"))
            if must_cite is not None:
                checks.append(set(must_cite).issubset(actual["citations"]))
            if "citations" in expected:
                checks.append(actual["citations"] == expected["citations"])
            assert checks and sum(checks) / len(checks) == 1.0, case["case_id"]
            assert actual["amount"] is None


def test_prior_hour_requires_thirty_distinct_valid_minutes_and_excludes_future() -> None:
    fired = datetime(2026, 12, 14, 3, 0)
    alert = Alert(
        alert_id="ALR-TEST", fired_at=_ts(fired), service="checkout-api",
        metric="error_rate_pct", value=5, threshold=3, severity="P1",
    )
    metrics = _metrics(fired, "checkout-api", 29)
    metrics.append({
        **metrics[-1],
        "ts": _ts(fired + timedelta(minutes=1)),
    })
    evidence = _evidence(fired, "checkout-api", metrics)
    trace: list[dict] = []
    result, _ = diagnose("test", "trace", alert, evidence, trace)
    assert result.decision == "escalate"
    assert result.reason_code == "INSUFFICIENT_EVIDENCE"
    assert result.root_cause_ref is None
    assert next(event for event in trace if event.get("rule") == "IP2")[
        "valid_prior_hour_minutes"
    ] == 29


def test_agent_ip2_preflight_skips_models_providers_and_change_queries(
    monkeypatch,
) -> None:
    store = EvidenceStore(ROOT)
    model = ExplicitOfflineModel()
    alert = store.alert("ALR-0117")
    fired = datetime.fromisoformat(alert.fired_at)
    monkeypatch.setattr(
        store,
        "metrics",
        lambda services, start, end: _metrics(fired, alert.service, count=29),
    )
    monkeypatch.setattr(
        store,
        "provider_overlaps",
        lambda *args: (_ for _ in ()).throw(AssertionError("IP3 queried before IP2")),
    )
    monkeypatch.setattr(
        store,
        "recent_changes",
        lambda *args: (_ for _ in ()).throw(AssertionError("change query before IP2")),
    )
    trace: list[dict] = []
    evidence = SpecialistAgents(store, model, trace).collect(alert, 0)
    assert model.calls == []
    assert len(evidence["metrics"]) == 29
    assert next(event for event in trace if event["kind"] == "route")[
        "selected"
    ] == ["resources"]


def test_provider_route_excludes_changes_and_telemetry() -> None:
    store = EvidenceStore(ROOT)
    model = ExplicitOfflineModel()
    case = json.loads((ROOT / "samples" / "UC3-S04.json").read_text(encoding="utf-8"))
    alert = store.alert(case["input"]["alert_id"])
    store.provider_overlaps = lambda *args: [{
        "provider": "Eligible provider",
        "service_affected": alert.service,
        "start_at": alert.fired_at,
        "end_at": alert.fired_at,
        "status": "degraded",
    }]
    store.recent_changes = lambda *args: ([], [])
    trace: list[dict] = []
    SpecialistAgents(store, model, trace).collect(alert, 0)
    route = next(event for event in trace if event["kind"] == "route")
    assert route["selected"] == ["provider", "resources"]


def test_provider_overlap_includes_only_eligible_incident_statuses(monkeypatch) -> None:
    store = EvidenceStore(ROOT)
    rows = [
        {"provider": "degraded", "service_affected": "checkout-api", "start_at": "2026-12-14T02:00", "end_at": "2026-12-14T04:00", "status": "degraded"},
        {"provider": "outage", "service_affected": "checkout-api", "start_at": "2026-12-14T02:00", "end_at": "2026-12-14T04:00", "status": "outage"},
        {"provider": "maintenance", "service_affected": "checkout-api", "start_at": "2026-12-14T02:00", "end_at": "2026-12-14T04:00", "status": "maintenance"},
        {"provider": "resolved", "service_affected": "checkout-api", "start_at": "2026-12-14T02:00", "end_at": "2026-12-14T04:00", "status": "resolved"},
    ]
    monkeypatch.setattr(store, "_all", lambda *args: rows)
    actual = store.provider_overlaps(
        ["checkout-api"],
        datetime(2026, 12, 14, 2, 0),
        datetime(2026, 12, 14, 3, 0),
    )
    assert [row["provider"] for row in actual] == ["degraded", "outage"]


def test_provider_overlap_precedes_supported_internal_change() -> None:
    fired = datetime(2026, 12, 14, 3, 0)
    alert = Alert(
        alert_id="ALR-TEST", fired_at=_ts(fired), service="checkout-api",
        metric="error_rate_pct", value=5, threshold=3, severity="P1",
    )
    evidence = _evidence(fired, "checkout-api", _metrics(fired, "checkout-api"))
    evidence["providers"] = [{
        "provider": "Example gateway",
        "service_affected": "checkout-api",
        "start_at": _ts(fired - timedelta(minutes=30)),
        "end_at": _ts(fired + timedelta(minutes=5)),
        "status": "degraded",
    }]
    trace: list[dict] = []
    result, _ = diagnose("test", "trace", alert, evidence, trace)
    assert result.decision == "escalate"
    assert result.reason_code == "EXTERNAL_PROVIDER"
    assert result.root_cause_ref == "Example gateway"
    assert "CHG-TEST" not in result.citations


def test_supported_change_requires_a_known_healthy_predecessor_and_1_to_15_minutes() -> None:
    fired = datetime(2026, 12, 14, 3, 0)
    alert = Alert(
        alert_id="ALR-TEST", fired_at=_ts(fired), service="checkout-api",
        metric="error_rate_pct", value=5, threshold=3, severity="P1",
    )
    metrics = _metrics(fired, "checkout-api")
    evidence = _evidence(fired, "checkout-api", metrics)
    evidence["config_changes"][0]["changed_at"] = _ts(fired - timedelta(minutes=20))
    trace: list[dict] = []
    result, _ = diagnose("test", "trace", alert, evidence, trace)
    assert result.decision == "revert_config"
    assert result.root_cause_ref == "CHG-TEST"

    for row in metrics:
        row["error_rate_pct"] = 5.0
    evidence["metrics"] = metrics
    result, _ = diagnose("test", "trace-2", alert, evidence, [])
    assert result.decision == "escalate"
    assert result.reason_code == "INSUFFICIENT_EVIDENCE"


def test_memory_leak_requires_eight_qualified_rising_bin_medians() -> None:
    fired = datetime(2026, 12, 14, 3, 0)
    alert = Alert(
        alert_id="ALR-TEST", fired_at=_ts(fired), service="order-service",
        metric="mem_pct", value=96, threshold=90, severity="P1",
    )
    rows = []
    start = fired - timedelta(minutes=120)
    for offset in range(120):
        stamp = start + timedelta(minutes=offset)
        bin_index = offset // 15
        rows.append({
            "ts": _ts(stamp),
            "service": "order-service",
            "error_rate_pct": 0.5,
            "p95_latency_ms": 100,
            "cpu_pct": 50,
            "mem_pct": 70 + 3 * bin_index,
            "rps": 100,
        })
    evidence = _evidence(fired, "order-service", rows)
    evidence["config_changes"] = []
    evidence["allowed_fixes"] = {"order-service": [{"fix": "restart"}]}
    result, _ = diagnose("test", "memory-trace", alert, evidence, [])
    assert result.decision == "restart"
    assert result.reason_code == "MEMORY_LEAK"

    evidence["metrics"] = rows[:-1]
    result, _ = diagnose("test", "short-memory-trace", alert, evidence, [])
    assert result.reason_code == "INSUFFICIENT_EVIDENCE"


def test_load_requires_sustained_cpu_and_robust_traffic_elevation() -> None:
    fired = datetime(2026, 12, 14, 3, 0)
    alert = Alert(
        alert_id="ALR-TEST", fired_at=_ts(fired), service="checkout-api",
        metric="cpu_pct", value=95, threshold=90, severity="P1",
    )
    rows = _metrics(fired, "checkout-api", 120)
    for row in rows:
        row["error_rate_pct"] = 0.5
        row["p95_latency_ms"] = 100
        row["cpu_pct"] = 50
        row["rps"] = 100
    for row in rows[-5:]:
        row["cpu_pct"] = 92
        row["rps"] = 140
    baseline = []
    for offset in range(30):
        stamp = fired - timedelta(days=1, minutes=15) + timedelta(minutes=offset)
        baseline.append({
            "ts": _ts(stamp),
            "service": "checkout-api",
            "error_rate_pct": 0.5,
            "p95_latency_ms": 100,
            "cpu_pct": 50,
            "mem_pct": 60,
            "rps": 100,
        })
    evidence = _evidence(fired, "checkout-api", rows)
    evidence["config_changes"] = []
    evidence["allowed_fixes"] = {"checkout-api": [{"fix": "scale_up"}]}
    evidence["time_matched_baseline"] = baseline
    result, _ = diagnose("test", "load-trace", alert, evidence, [])
    assert result.decision == "scale_up"
    assert result.reason_code == "LOAD_SATURATION"

    rows[-1]["rps"] = 125
    evidence["metrics"] = rows
    result, _ = diagnose("test", "not-sustained-trace", alert, evidence, [])
    assert result.reason_code == "INSUFFICIENT_EVIDENCE"


def test_authored_case_pack_has_twenty_three_distinct_cases_and_expected_files() -> None:
    cases = sorted((ROOT / "code" / "tests" / "cases").glob("UC3-PACK-*.json"))
    expected = ROOT / "code" / "tests" / "expected"
    assert len(cases) == 23
    assert all((expected / item.name).is_file() for item in cases)
