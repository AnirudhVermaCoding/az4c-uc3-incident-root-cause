"""Policy rules, one boundary per test, grouped by policy section."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from app import policy
from app.data import DataPack, fmt
from tests.doubles import REPO, T0, healthy, make_pack, minutes_before

PACK = DataPack(REPO)


def facts_for(alert_id: str) -> dict:
    return policy.gather_facts(PACK, PACK.alert(alert_id))


def usable(rows):
    return policy.usable_rows(rows)


# ---------------- IP2 ----------------

@pytest.mark.parametrize("n,proceeds", [(29, False), (30, True), (31, True)])
def test_ip2_needs_30_usable_minutes(tmp_path: Path, n: int, proceeds: bool):
    rows = [healthy(t, "svc-a") for t in minutes_before(T0, n)] + [healthy(T0, "svc-a")]
    pack = make_pack(tmp_path, services=["svc-a"], metrics=rows,
                     alerts=[("ALR-9001", fmt(T0), "svc-a", "error_rate_pct", 9.0, 5.0, "P1")])
    facts = policy.gather_facts(pack, pack.alert("ALR-9001"))
    assert facts["coverage"] == n
    decision = policy.decide(facts)
    assert (decision["policy"][0] != "IP2") is proceeds
    if not proceeds:
        assert decision["decision"] == "escalate" and decision["root_cause_service"] is None


def test_ip2_alert_minute_is_not_counted():
    rows = [healthy(T0, "svc-a")] + [healthy(t, "svc-a") for t in minutes_before(T0, 10)]
    assert policy.coverage(usable(rows), "svc-a", T0) == 10


def test_ip2_conflicting_duplicates_and_bad_values_are_unknown():
    t1, t2, t3, t4 = minutes_before(T0, 4)
    rows = [healthy(t1, "s"), healthy(t1, "s", error_rate_pct=9.0),          # conflicting duplicate
            healthy(t2, "s"), healthy(t2, "s"),                               # identical duplicate: one minute
            healthy(t3, "s", cpu_pct=-1.0),                                   # out of range
            healthy(t4, "s", mem_pct=None)]                                   # missing
    assert policy.coverage(usable(rows), "s", T0) == 1


# ---------------- IP3 ----------------

def test_ip3_statuses_are_normalised_and_maintenance_ignored():
    rows = [{"provider": p, "service_affected": "s", "start_at": "x", "end_at": "y", "status": st}
            for p, st in [("A", "Degraded"), ("B", "Partial_Outage"), ("C", "maintenance"), ("D", "investigating")]]
    counted, ignored = policy.split_providers(rows)
    assert [r["provider"] for r in counted] == ["A", "B"]
    assert [r["provider"] for r in ignored] == ["C", "D"]


def test_ip3_overlap_is_half_open(tmp_path: Path):
    T = T0
    providers = [("EndsAtWindowStart", "svc-a", fmt(T - timedelta(minutes=90)), fmt(T - timedelta(minutes=60)), "outage"),
                 ("StartsAtAlert", "svc-a", fmt(T), fmt(T + timedelta(minutes=30)), "outage"),
                 ("OneMinuteInside", "svc-a", fmt(T - timedelta(minutes=90)), fmt(T - timedelta(minutes=59)), "outage")]
    pack = make_pack(tmp_path, services=["svc-a"], providers=providers)
    rows = pack.provider_rows(["svc-a"], T - timedelta(minutes=60), T)
    assert [r["provider"] for r in rows] == ["OneMinuteInside"]


def test_ip3_provider_wins_over_a_supported_deploy_alr_0109():
    facts = facts_for("ALR-0109")
    assert [c["ref"] for c in facts["supported"]] == ["DEP-3005"]          # errors began 12 min after it
    d = policy.decide(facts)
    assert (d["decision"], d["reason_code"], d["root_cause_ref"]) == ("escalate", "EXTERNAL_PROVIDER",
                                                                    "TextRelay SMS gateway")
    assert d["root_cause_service"] == "notification-service" and d["fix_target"] is None
    assert d["other_reasons"] == ["DEPLOY_REGRESSION"]


# ---------------- IP4 ----------------

def test_ip4_lookback_edges(tmp_path: Path):
    T = T0
    deps = [("DEP-1", "svc-a", "v1", fmt(T - timedelta(minutes=61))), ("DEP-2", "svc-a", "v2", fmt(T - timedelta(minutes=60))),
            ("DEP-3", "svc-a", "v3", fmt(T - timedelta(minutes=1))), ("DEP-4", "svc-a", "v4", fmt(T))]
    pack = make_pack(tmp_path, services=["svc-a"], deployments=deps)
    assert [c["ref"] for c in pack.changes(["svc-a"], T - timedelta(minutes=60), T)] == ["DEP-2", "DEP-3"]


def test_ip4_dependency_closure_is_cycle_safe(tmp_path: Path):
    pack = make_pack(tmp_path, services=["a", "b", "c"], edges=[("a", "b"), ("b", "c"), ("c", "a"), ("b", "c")])
    assert pack.closure("a") == ["a", "b", "c"]


# ---------------- IP5 ----------------

def _episodes(onset: str, censored: bool = False) -> dict:
    return {"s": {"service": "s", "signals": {"error_rate_pct": onset}, "onset": onset, "left_censored": censored}}


@pytest.mark.parametrize("gap,supported", [(0, False), (1, True), (15, True), (16, False), (-3, False)])
def test_ip5_change_must_precede_onset_by_1_to_15_minutes(gap: int, supported: bool):
    onset = T0
    change = {"ref": "DEP-1", "kind": "deployment", "service": "s", "at": fmt(onset - timedelta(minutes=gap)),
              "version": "v1"}
    ok, rejected = policy.classify_changes([change], _episodes(fmt(onset)))
    assert bool(ok) is supported
    if not supported:
        assert rejected[0]["rule"] == "IP5"


def test_ip5_left_censored_episode_cannot_support_a_change():
    change = {"ref": "DEP-1", "kind": "deployment", "service": "s", "at": fmt(T0 - timedelta(minutes=5)), "version": "v"}
    ok, rejected = policy.classify_changes([change], _episodes(fmt(T0), censored=True))
    assert not ok and "healthy minute" in rejected[0]["why"]


def test_ip5_onset_is_the_union_of_signals_and_censoring_detected():
    rows = []
    for t in minutes_before(T0, 40):
        minute = int((T0 - t).total_seconds() // 60)
        rows.append(healthy(t, "s", p95_latency_ms=600 if minute <= 20 else 150,
                            error_rate_pct=9.0 if minute <= 12 else 0.5))
    ep = policy.episode(usable(rows), "s", T0, normal_p95=200)
    assert ep["signals"] == {"error_rate_pct": fmt(T0 - timedelta(minutes=12)),
                             "p95_latency_ms": fmt(T0 - timedelta(minutes=20))}
    assert ep["onset"] == fmt(T0 - timedelta(minutes=20)) and ep["left_censored"] is False
    gap = [r for r in rows if r["ts"] != fmt(T0 - timedelta(minutes=21))]       # the minute before onset is missing
    assert policy.episode(usable(gap), "s", T0, 200)["left_censored"] is True


# ---------------- IP6 ----------------

def test_ip6_s04_dependency_config_change():
    facts = facts_for("ALR-0131")
    d = policy.decide(facts)
    assert (d["decision"], d["root_cause_service"], d["fix_target"]) == ("revert_config", "inventory-service", "CHG-7021")
    assert facts["paths"]["inventory-service"] == ["checkout-api", "inventory-service"]
    assert "IP6" in d["policy"]


def test_ip6_transitive_chain_alr_0164():
    facts = facts_for("ALR-0164")
    ep = facts["episodes"]
    assert ep["payment-adapter"]["onset"] < ep["checkout-api"]["onset"] < ep["web-frontend"]["onset"]
    d = policy.decide(facts)
    assert (d["root_cause_service"], d["root_cause_ref"]) == ("payment-adapter", "DEP-3058")
    assert facts["paths"]["payment-adapter"] == ["web-frontend", "checkout-api", "payment-adapter"]


def test_ip6_tied_refs_are_ambiguous():
    eps = {"a": {"onset": "2026-10-20T11:50"}, "b": {"onset": "2026-10-20T11:40"}, "c": {"onset": "2026-10-20T11:40"}}
    supported = [{"ref": "DEP-1", "service": "b", "onset": "2026-10-20T11:40", "kind": "deployment"},
                 {"ref": "CHG-2", "service": "c", "onset": "2026-10-20T11:40", "kind": "config"}]
    assert policy.resolve_change("a", eps, supported)["status"] == "ambiguous"
    same_service = [{**supported[0]}, {**supported[1], "service": "b"}]
    assert policy.resolve_change("a", eps, same_service)["status"] == "ambiguous"


def test_ip6_competing_candidates_on_a_mini_pack_escalate(tmp_path: Path):
    rows = []
    for t in minutes_before(T0, 180):
        minute = int((T0 - t).total_seconds() // 60)
        rows.append(healthy(t, "app", error_rate_pct=8.0 if minute <= 10 else 0.5))
    deps = [("DEP-0001", "app", "v1", fmt(T0 - timedelta(minutes=14)))]
    cfgs = [("CHG-0002", "app", "pool", "10", "1", fmt(T0 - timedelta(minutes=12)))]
    pack = make_pack(tmp_path, services=["app"], metrics=rows + [healthy(T0, "app", error_rate_pct=8.0)],
                     deployments=deps, configs=cfgs, alerts=[("ALR-9002", fmt(T0), "app", "error_rate_pct", 8, 5, "P1")])
    d = policy.decide(policy.gather_facts(pack, pack.alert("ALR-9002")))
    assert (d["decision"], d["reason_code"]) == ("escalate", "INSUFFICIENT_EVIDENCE")


# ---------------- IP7 ----------------

def _memory_rows(values: list[float], current: float) -> dict:
    rows = [healthy(T0 - timedelta(minutes=120 - i), "s", mem_pct=v) for i, v in enumerate(values)]
    rows.append(healthy(T0, "s", mem_pct=current))
    return usable(rows)


def test_ip7_noisy_steady_growth_is_a_leak():
    values = [70 + i * 0.2 + (0.8 if i % 3 == 0 else -0.8) for i in range(120)]
    trend = policy.memory_trend(_memory_rows(values, 94.0), "s", T0)
    assert trend["leak"] and trend["rising_steps"] >= 6


def test_ip7_a_large_reversal_or_low_current_memory_is_not_a_leak():
    values = [70 + i * 0.2 for i in range(120)]
    values[60:75] = [v - 8 for v in values[60:75]]          # one bin drops ~5 points
    assert not policy.memory_trend(_memory_rows(values, 94.0), "s", T0)["leak"]
    assert not policy.memory_trend(_memory_rows([70 + i * 0.2 for i in range(120)], 89.9), "s", T0)["leak"]


def test_ip7_less_than_two_hours_of_history_is_not_enough():
    values = [70 + i * 0.25 for i in range(120)]
    rows = _memory_rows(values, 96.0)
    short = {k: v for k, v in rows.items() if k[1] >= fmt(T0 - timedelta(minutes=105))}   # first bin empty
    assert policy.memory_trend(rows, "s", T0)["leak"]
    assert not policy.memory_trend(short, "s", T0)["leak"]


@pytest.mark.parametrize("alert_id,service", [("ALR-0105", "order-service"), ("ALR-0127", "notification-service")])
def test_ip7_pack_leaks(alert_id: str, service: str):
    d = policy.decide(facts_for(alert_id))
    assert (d["decision"], d["fix_target"], d["root_cause_ref"]) == ("restart", service, None)


# ---------------- IP8 ----------------

@pytest.mark.parametrize("alert_id,low,high", [("ALR-0144", 1.9, 2.5), ("ALR-0154", 2.0, 2.6)])
def test_ip8_pack_load_patterns(alert_id: str, low: float, high: float):
    facts = facts_for(alert_id)
    assert facts["load"]["load"] and low <= facts["load"]["ratio"] <= high
    assert policy.decide(facts)["decision"] == "scale_up"


def test_ip8_scale_up_not_allowed_escalates_but_keeps_the_service():
    facts = facts_for("ALR-0154")
    facts["allowed"]["checkout-api"] = ["rollback", "revert_config", "restart"]
    d = policy.decide(facts)
    assert (d["decision"], d["reason_code"], d["root_cause_service"], d["other_reasons"]) == \
        ("escalate", "INSUFFICIENT_EVIDENCE", "checkout-api", ["LOAD_SATURATION"])


# ---------------- IP10 ----------------

def test_ip10_fix_must_be_allowed_for_the_service():
    facts = facts_for("ALR-0137")
    facts["allowed"]["checkout-api"] = ["restart"]
    d = policy.decide(facts)
    assert (d["decision"], d["fix_target"], d["other_reasons"]) == ("escalate", None, ["DEPLOY_REGRESSION"])


def test_ip10_revert_carries_the_recorded_old_value():
    facts = facts_for("ALR-0131")
    result = policy.build_result("c", "t", facts, policy.decide(facts))
    assert result["action"] == {"setting": "cache.ttl_s", "restore_value": "300", "current_value": "3"}


def test_s04_timeline_separates_the_earlier_inventory_failure_from_the_later_checkout_deploy():
    facts = facts_for("ALR-0131")
    result = policy.build_result("c", "t", facts, policy.decide(facts))
    assert [(e["at"][11:], e["type"], e.get("ref") or e["service"], e.get("status")) for e in result["timeline"]] == [
        ("02:17", "config_change", "CHG-7021", "supported"),
        ("02:20", "abnormal_onset", "inventory-service", None),
        ("02:25", "abnormal_onset", "checkout-api", None),
        ("02:28", "deployment", "DEP-3034", "rejected"),
        ("02:37", "alert", "ALR-0131", None)]
    assert result["timeline"][3]["why"] == "DEP-3034 02:28 is not before checkout-api onset 02:25"
    assert "DEP-3034" in result["citations"]


# ---------------- all labelled cases ----------------

LABELLED = [(p, REPO / "samples" / "expected" / p.name) for p in sorted((REPO / "samples").glob("*.json"))] + \
           [(p, REPO / "code" / "tests" / "expected" / p.name) for p in sorted((REPO / "code" / "tests" / "cases").glob("*.json"))]


@pytest.mark.parametrize("case,expected", LABELLED, ids=[p.stem for p, _ in LABELLED])
def test_policy_engine_matches_every_label(case: Path, expected: Path):
    c, e = json.loads(case.read_text()), json.loads(expected.read_text())
    d = policy.decide(facts_for(c["input"]["alert_id"]))
    assert d["decision"] == e["decision"] and d["reason_code"] in e["reason_code"]
    assert (d["root_cause_service"], d["root_cause_ref"]) == (e["root_cause_service"], e["root_cause_ref"])
