from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from .data import parse_time
from .domain import Alert, IncidentResult


ERROR_LIMIT = 3.0
MEMORY_LIMIT = 90.0
CPU_LIMIT = 90.0
MIN_HOURLY_MINUTES = 30


def _number(row: dict[str, Any], key: str) -> float | None:
    value = row.get(key)
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _valid_metrics(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: dict[tuple[str, datetime], dict[str, Any]] = {}
    required = ("error_rate_pct", "p95_latency_ms", "cpu_pct", "mem_pct", "rps")
    for row in rows:
        try:
            stamp = parse_time(row["ts"])
        except (KeyError, ValueError, TypeError):
            continue
        if all(_number(row, key) is not None for key in required):
            result[(row["service"], stamp)] = {**row, "_time": stamp}
    return sorted(result.values(), key=lambda row: (row["service"], row["_time"]))


def valid_prior_minute_count(rows: list[dict[str, Any]], alert: Alert) -> int:
    alert_time = parse_time(alert.fired_at)
    window_start = alert_time - timedelta(minutes=60)
    return len({
        row["_time"]
        for row in _valid_metrics(rows)
        if row["service"] == alert.service
        and window_start <= row["_time"] < alert_time
    })


def _signal_runs(
    rows: list[dict[str, Any]], alert_time: datetime, normal_p95: dict[str, float]
) -> dict[str, dict[str, tuple[datetime, datetime]]]:
    by_service_time = {(r["service"], r["_time"]): r for r in rows}
    services = {r["service"] for r in rows}
    result: dict[str, dict[str, tuple[datetime, datetime]]] = {}
    signals = {
        "error_rate_pct": lambda value, service: value > ERROR_LIMIT,
        "p95_latency_ms": lambda value, service: value > 2 * normal_p95[service],
    }
    for service in services:
        for field, abnormal in signals.items():
            end = alert_time - timedelta(minutes=1)
            row = by_service_time.get((service, end))
            if row is None or not abnormal(_number(row, field), service):
                continue
            start = end
            while True:
                previous = start - timedelta(minutes=1)
                previous_row = by_service_time.get((service, previous))
                if previous_row is None or not abnormal(_number(previous_row, field), service):
                    break
                start = previous
            prior = by_service_time.get((service, start - timedelta(minutes=1)))
            if prior is None or abnormal(_number(prior, field), service):
                continue
            result.setdefault(service, {})[field] = (start, end)
    return result


def _supported_changes(
    runs: dict[str, dict[str, tuple[datetime, datetime]]],
    deployments: list[dict[str, Any]],
    configs: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    causes_by_service: dict[str, list[dict[str, Any]]] = defaultdict(list)
    changes = [
        {
            "kind": "deployment",
            "ref": row["deploy_id"],
            "service": row["service"],
            "at": parse_time(row["deployed_at"]),
            "row": row,
        }
        for row in deployments
    ] + [
        {
            "kind": "config",
            "ref": row["change_id"],
            "service": row["service"],
            "at": parse_time(row["changed_at"]),
            "row": row,
        }
        for row in configs
    ]
    for change in changes:
        for signal, (abnormal_start, _) in runs.get(change["service"], {}).items():
            delay = int((abnormal_start - change["at"]).total_seconds() // 60)
            if 1 <= delay <= 15:
                causes_by_service[change["service"]].append({
                    **change,
                    "signal": signal,
                    "episode_start": abnormal_start,
                })
    for service, causes in causes_by_service.items():
        unique = {(cause["kind"], cause["ref"]) for cause in causes}
        if len(unique) > 1:
            causes_by_service[service] = [{
                "kind": "ambiguous",
                "service": service,
                "episode_start": min(cause["episode_start"] for cause in causes),
            }]
        else:
            causes_by_service[service] = [min(causes, key=lambda c: c["episode_start"])]
    return causes_by_service


def _memory_leak(
    rows: list[dict[str, Any]], service: str, alert_time: datetime
) -> bool:
    start = alert_time - timedelta(minutes=120)
    bins: list[list[float]] = [[] for _ in range(8)]
    for row in rows:
        if row["service"] != service or not start <= row["_time"] < alert_time:
            continue
        index = int((row["_time"] - start).total_seconds() // 900)
        if 0 <= index < 8:
            bins[index].append(_number(row, "mem_pct"))
    if any(len(values) < 12 for values in bins):
        return False
    medians = [statistics.median(values) for values in bins]
    latest = [
        row for row in rows
        if row["service"] == service and row["_time"] == alert_time - timedelta(minutes=1)
    ]
    if not latest or _number(latest[0], "mem_pct") <= MEMORY_LIMIT:
        return False
    upward = sum(right > left for left, right in zip(medians, medians[1:]))
    net_gain = medians[-1] - medians[0]
    no_large_reversal = all(right - left >= -2 for left, right in zip(medians, medians[1:]))
    return upward >= 6 and net_gain >= 5 and no_large_reversal


def _load_saturation(
    rows: list[dict[str, Any]],
    baseline_rows: list[dict[str, Any]],
    service: str,
    alert_time: datetime,
    normal_p95: float,
) -> bool:
    current_times = [alert_time - timedelta(minutes=offset) for offset in range(5, 0, -1)]
    by_time = {
        row["_time"]: row for row in rows
        if row["service"] == service
    }
    current = [by_time.get(stamp) for stamp in current_times]
    if any(row is None for row in current):
        return False
    latest = by_time.get(alert_time - timedelta(minutes=1))
    if latest is None or _number(latest, "cpu_pct") <= CPU_LIMIT:
        return False
    healthy = [
        row for row in baseline_rows
        if row["service"] == service
        and _number(row, "cpu_pct") < CPU_LIMIT
        and _number(row, "error_rate_pct") <= ERROR_LIMIT
        and _number(row, "p95_latency_ms") <= 2 * normal_p95
    ]
    traffic = [_number(row, "rps") for row in current]
    if len(healthy) < 12:
        pre_spike = [
            row for row in rows
            if row["service"] == service
            and row["_time"] < current_times[0]
            and _number(row, "cpu_pct") < CPU_LIMIT
            and _number(row, "error_rate_pct") <= ERROR_LIMIT
            and _number(row, "p95_latency_ms") <= 2 * normal_p95
        ]
        healthy = pre_spike
    if len(healthy) < 12:
        return False
    normal_traffic = statistics.median(_number(row, "rps") for row in healthy)
    mad = statistics.median(
        abs(_number(row, "rps") - normal_traffic) for row in healthy
    )
    threshold = normal_traffic + max(0.25 * normal_traffic, 3 * 1.4826 * mad)
    return all(value > threshold for value in traffic)


def diagnose(
    case_id: str,
    trace_id: str,
    alert: Alert,
    evidence: dict[str, Any],
    trace: list[dict[str, Any]],
) -> tuple[IncidentResult, dict[str, Any]]:
    alert_time = parse_time(alert.fired_at)
    window_start = alert_time - timedelta(minutes=60)
    valid = _valid_metrics(evidence["metrics"])
    hourly = [
        row for row in valid
        if row["service"] == alert.service and window_start <= row["_time"] < alert_time
    ]
    hourly_minutes = len({row["_time"] for row in hourly})
    runbooks = {row["service"]: row for row in evidence["runbooks"]}
    normal = {service: float(row["normal_p95_ms"]) for service, row in runbooks.items()}
    providers = evidence["providers"]
    runs = _signal_runs(valid, alert_time, normal)
    supported = _supported_changes(
        runs, evidence["deployments"], evidence["config_changes"]
    )
    cause: dict[str, Any] | None = None
    ambiguous_change = False
    decision = "escalate"
    reason = "INSUFFICIENT_EVIDENCE"
    policy_cites = ["IP2"]
    if hourly_minutes < MIN_HOURLY_MINUTES:
        cause = None
        trace.append({
            "kind": "policy",
            "rule": "IP2",
            "valid_prior_hour_minutes": hourly_minutes,
            "required": MIN_HOURLY_MINUTES,
        })
    elif providers:
        provider = providers[0]
        cause = {
            "kind": "provider",
            "service": provider["service_affected"],
            "ref": provider["provider"],
            "provider": provider,
        }
        reason = "EXTERNAL_PROVIDER"
        policy_cites = ["IP3"]
    else:
        alert_runs = runs.get(alert.service, {})
        alert_start = min((value[0] for value in alert_runs.values()), default=None)
        dependency_causes: list[dict[str, Any]] = []
        for service, causes in supported.items():
            if service == alert.service:
                continue
            for candidate in causes:
                if alert_start is None or candidate["episode_start"] < alert_start:
                    dependency_causes.append(candidate)
        own_causes = supported.get(alert.service, [])
        if dependency_causes:
            earliest = min(c["episode_start"] for c in dependency_causes)
            earliest_causes = [c for c in dependency_causes if c["episode_start"] == earliest]
            if any(c["kind"] == "ambiguous" for c in earliest_causes):
                cause = {"kind": "ambiguous", "service": alert.service}
            elif len({c["ref"] for c in earliest_causes}) == 1:
                cause = earliest_causes[0]
            else:
                cause = {"kind": "ambiguous", "service": alert.service}
        elif own_causes:
            cause = own_causes[0]
        if cause and cause.get("kind") == "ambiguous":
            ambiguous_change = True
            policy_cites = ["IP5", "IP9"]
            trace.append({
                "kind": "policy",
                "rule": "IP5",
                "result": "ambiguous supported changes rejected",
                "service": cause.get("service"),
            })
            cause = None
        if cause:
            policy_cites = ["IP4", "IP5", "IP6"]
            if cause["kind"] == "deployment":
                decision, reason = "rollback", "DEPLOY_REGRESSION"
            else:
                decision, reason = "revert_config", "CONFIG_CHANGE"
        elif not ambiguous_change:
            memory_services = [
                service for service in evidence["affected_services"]
                if _memory_leak(valid, service, alert_time)
            ]
            if len(memory_services) == 1:
                cause = {"kind": "memory", "service": memory_services[0], "ref": None}
                decision, reason = "restart", "MEMORY_LEAK"
                policy_cites = ["IP7"]
            elif len(memory_services) > 1:
                policy_cites = ["IP7", "IP9"]
                trace.append({
                    "kind": "policy",
                    "rule": "IP7",
                    "result": "multiple qualifying memory services; escalate",
                    "services": memory_services,
                })
            elif _load_saturation(
                valid,
                _valid_metrics(evidence["time_matched_baseline"]),
                alert.service,
                alert_time,
                normal[alert.service],
            ):
                cause = {"kind": "load", "service": alert.service, "ref": None}
                decision, reason = "scale_up", "LOAD_SATURATION"
                policy_cites = ["IP8"]
    if decision == "escalate" and reason == "INSUFFICIENT_EVIDENCE" and "IP9" not in policy_cites:
        policy_cites.append("IP9")

    service = cause["service"] if cause else None
    cause_ref = cause.get("ref") if cause else None
    if decision not in {"escalate"} and service is not None:
        allowed = evidence["allowed_fixes"].get(service, [])
        if decision not in {row["fix"] for row in allowed}:
            trace.append({
                "kind": "policy",
                "rule": "IP10",
                "result": "fix not allowed; escalated",
                "service": service,
                "fix": decision,
            })
            cause = None
            service = None
            cause_ref = None
            decision = "escalate"
            reason = "INSUFFICIENT_EVIDENCE"
            policy_cites = ["IP9", "IP10"]
    details: dict[str, Any] = {
        "decision": decision,
        "target_service": service,
        "cause_kind": cause.get("kind") if cause else None,
    }
    if cause and cause.get("kind") == "config":
        config = cause["row"]
        details.update({
            "target_id": cause_ref,
            "setting": config["key"],
            "restore_value": config["old_value"],
        })
        doc = evidence["change_documents"].get(cause_ref)
        if doc and (
            doc["service"] != config["service"]
            or doc["key"] != config["key"]
            or doc["old_value"] != str(config["old_value"])
            or doc["new_value"] != str(config["new_value"])
        ):
            decision, reason = "escalate", "INSUFFICIENT_EVIDENCE"
            service = None
            cause_ref = None
            policy_cites = ["IP9", "IP10"]
            details = {"decision": decision, "target_service": None}
            cause = None
    elif cause and cause.get("kind") == "deployment":
        details.update({
            "target_id": cause_ref,
            "target_version": cause["row"]["version"],
        })
    citations = [alert.alert_id, runbooks[alert.service]["citation"], *policy_cites]
    if cause and cause.get("service") in runbooks:
        citations.append(runbooks[cause["service"]]["citation"])
    timeline: list[dict[str, Any]] = []
    if cause and cause.get("kind") in {"deployment", "config"}:
        event_row = cause["row"]
        event_time = event_row.get("deployed_at", event_row.get("changed_at"))
        timeline.append({
            "at": event_time,
            "type": cause["kind"],
            "ref": cause_ref,
            "service": service,
        })
        citations.append(cause_ref)
        episode = cause.get("episode_start")
        if episode:
            timeline.append({
                "at": episode.strftime("%Y-%m-%dT%H:%M"),
                "type": "abnormal_episode_start",
                "service": service,
                "signals": [cause.get("signal")],
            })
            citations.append(
                f"METRICS:{service}:{episode.strftime('%Y-%m-%dT%H:%M')}"
            )
    elif cause and cause.get("kind") == "provider":
        row = cause["provider"]
        citations.append(row["provider"])
        timeline.append({
            "at": row["start_at"],
            "type": "provider_incident",
            "provider": row["provider"],
            "service": row["service_affected"],
            "end_at": row["end_at"],
            "status": row["status"],
        })
    elif cause and cause.get("kind") in {"memory", "load"}:
        timeline.append({
            "at": (alert_time - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M"),
            "type": cause["kind"],
            "service": service,
        })
        citations.append(
            f"METRICS:{service}:{(alert_time - timedelta(minutes=120)).strftime('%Y-%m-%dT%H:%M')}"
            f"..{alert_time.strftime('%Y-%m-%dT%H:%M')}"
        )
        if cause.get("kind") == "load":
            baseline_start = alert_time - timedelta(days=1, minutes=15)
            baseline_end = alert_time - timedelta(days=1) + timedelta(minutes=15)
            citations.append(
                f"METRICS_BASELINE:{service}:{baseline_start.strftime('%Y-%m-%dT%H:%M')}"
                f"..{baseline_end.strftime('%Y-%m-%dT%H:%M')}"
            )
    elif not cause and reason == "INSUFFICIENT_EVIDENCE":
        timeline.append({
            "at": alert.fired_at,
            "type": "evidence_gap",
            "valid_prior_hour_minutes": hourly_minutes,
        })
        citations.append(
            f"METRICS:{alert.service}:{window_start.strftime('%Y-%m-%dT%H:%M')}"
            f"..{alert_time.strftime('%Y-%m-%dT%H:%M')}"
        )
    timeline.append({
        "at": alert.fired_at,
        "type": "alert",
        "ref": alert.alert_id,
        "service": alert.service,
    })
    timeline.sort(key=lambda event: parse_time(event["at"]))
    if cause_ref and cause_ref not in citations:
        citations.append(cause_ref)
    unique_citations = list(dict.fromkeys(citations))
    policy_cites = list(dict.fromkeys(policy_cites))
    needs_human = decision in {"rollback", "revert_config", "restart"}
    result = IncidentResult(
        case_id=case_id,
        decision=decision,
        reason_code=reason,
        amount=None,
        citations=unique_citations,
        needs_human=needs_human,
        trace_id=trace_id,
        root_cause_service=service,
        root_cause_ref=cause_ref,
        fix_target=(
            cause_ref if cause and cause.get("kind") in {"deployment", "config"}
            else service if cause else None
        ),
        timeline=timeline,
        other_reasons=[],
        action_details=details,
        valid_prior_hour_minutes=hourly_minutes,
        evidence_window={
            "start_inclusive": window_start.strftime("%Y-%m-%dT%H:%M"),
            "end_exclusive": alert.fired_at,
        },
    )
    trace.append({
        "kind": "diagnosis",
        "decision": decision,
        "reason_code": reason,
        "cause_service": service,
        "cause_ref": cause_ref,
        "valid_prior_hour_minutes": hourly_minutes,
        "policy": policy_cites,
    })
    return result, details
