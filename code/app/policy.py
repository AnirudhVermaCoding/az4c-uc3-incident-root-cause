"""Brightcart incident policy (docs/incident_policy.md) as small deterministic rules.

The agents classify; these functions are the ground truth their findings are verified against.
Conventions that the policy text leaves open are documented next to each rule and in README.md.
"""
from __future__ import annotations

import hashlib
from collections import Counter
import json
import math
import statistics
from datetime import datetime, timedelta
from typing import Any

from .data import DataPack, fmt, parse_minute
from .domain import Alert

ERROR_LIMIT = 3.0          # IP5: errors above 3 %
LATENCY_FACTOR = 2.0       # IP5: p95 above twice its normal level
MIN_USABLE = 30            # IP2: "most of that hour missing" -> fewer than 30 of 60 usable minutes
CHANGE_WINDOW = 15         # IP5: onset within 15 minutes after the change
MEMORY_LIMIT, CPU_LIMIT = 90.0, 90.0
COUNTED_STATUSES = {"degraded", "partial outage", "outage"}   # IP3: maintenance & unknown are ignored
RANGES = {"error_rate_pct": (0, 100), "p95_latency_ms": (0, math.inf), "cpu_pct": (0, 100),
          "mem_pct": (0, 100), "rps": (0, math.inf)}
SIGNALS = ("error_rate_pct", "p95_latency_ms")
NEEDS_HUMAN = {"rollback", "revert_config", "restart"}        # IP11


def minutes(a: str, b: str) -> int:
    return int((parse_minute(a) - parse_minute(b)).total_seconds() // 60)


# ---------- IP2: usable data ----------

def _valid(row: dict[str, Any]) -> bool:
    for key, (low, high) in RANGES.items():
        value = row.get(key)
        if value is None or isinstance(value, bool):
            return False
        try:
            number = float(value)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(number) and low <= number <= high):
            return False
    return True


def usable_rows(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """(service, ts) -> row. Invalid rows and conflicting duplicates count as unknown, never as healthy."""
    seen: dict[tuple[str, str], dict[str, Any] | None] = {}
    for row in rows:
        key = (row["service"], row["ts"])
        clean = {**row, **{k: float(row[k]) for k in RANGES}} if _valid(row) else None
        if key not in seen:
            seen[key] = clean
        elif seen[key] is not None and (clean is None or any(seen[key][k] != clean[k] for k in RANGES)):
            seen[key] = None              # invalid or conflicting duplicate -> unknown
    return {k: v for k, v in seen.items() if v is not None}


def coverage(usable: dict, service: str, alert_time: datetime) -> int:
    """Distinct usable minutes in [T-60, T). The alert-minute sample is excluded from the count."""
    return sum((service, fmt(alert_time - timedelta(minutes=m))) in usable for m in range(1, 61))


# ---------- IP5: abnormal episodes ----------

def _abnormal(row: dict[str, Any], signal: str, normal_p95: float) -> bool:
    if signal == "error_rate_pct":
        return row["error_rate_pct"] > ERROR_LIMIT
    return row["p95_latency_ms"] > LATENCY_FACTOR * normal_p95


def episode(usable: dict, service: str, alert_time: datetime, normal_p95: float) -> dict[str, Any]:
    """Active abnormal run(s) ending at T-1 for one service.

    onset = earliest start among active signals. left_censored = the minute before onset is missing,
    unusable or still abnormal on any signal, so the true start is unknown and cannot support a change.
    """
    signals: dict[str, str] = {}
    for signal in SIGNALS:
        cursor = alert_time - timedelta(minutes=1)
        row = usable.get((service, fmt(cursor)))
        if row is None or not _abnormal(row, signal, normal_p95):
            continue
        while (prev := usable.get((service, fmt(cursor - timedelta(minutes=1))))) is not None \
                and _abnormal(prev, signal, normal_p95):
            cursor -= timedelta(minutes=1)
        signals[signal] = fmt(cursor)
    if not signals:
        return {"service": service, "signals": {}, "onset": None, "left_censored": False}
    onset = min(signals.values())
    before = usable.get((service, fmt(parse_minute(onset) - timedelta(minutes=1))))
    censored = before is None or any(_abnormal(before, s, normal_p95) for s in SIGNALS)
    return {"service": service, "signals": signals, "onset": onset, "left_censored": censored,
            "healthy_before": None if censored else fmt(parse_minute(onset) - timedelta(minutes=1))}


# ---------- IP3: providers ----------

def split_providers(rows: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
    counted, ignored = [], []
    for row in rows:
        status = " ".join(str(row["status"]).strip().lower().replace("_", " ").split())
        (counted if status in COUNTED_STATUSES else ignored).append({**row, "status": status})
    return counted, ignored


# ---------- IP4-IP6: changes ----------

def classify_changes(changes: list[dict], episodes: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    supported, rejected = [], []
    for change in changes:
        ep = episodes.get(change["service"]) or {}
        ref, at, svc = change["ref"], change["at"], change["service"]
        if not ep.get("onset"):
            rejected.append({"ref": ref, "rule": "IP5", "why": f"{svc} has no active error/latency episode"})
            continue
        onset = ep["onset"]
        if ep["left_censored"]:
            rejected.append({"ref": ref, "rule": "IP5",
                             "why": f"{svc} episode from {onset[11:]} has no healthy minute before it"})
            continue
        gap = minutes(onset, at)
        if gap <= 0:
            rejected.append({"ref": ref, "rule": "IP5",
                             "why": f"{ref} {at[11:]} is not before {svc} onset {onset[11:]}"})
        elif gap > CHANGE_WINDOW:
            rejected.append({"ref": ref, "rule": "IP5",
                             "why": f"{ref} {at[11:]} is {gap} min before {svc} onset {onset[11:]} (>15)"})
        else:
            supported.append({**change, "onset": onset, "gap_min": gap})
    return supported, rejected


def resolve_change(alert_service: str, episodes: dict[str, dict], supported: list[dict]) -> dict[str, Any]:
    """IP6: an earlier-failing dependency with a supported change wins; otherwise the alerting service's own.
    Different refs tied at the same onset, or two supported refs on one service, are ambiguous -> escalate."""
    alert_onset = (episodes.get(alert_service) or {}).get("onset")
    deps = [c for c in supported if c["service"] != alert_service
            and (alert_onset is None or c["onset"] < alert_onset)]
    pool = deps or [c for c in supported if c["service"] == alert_service]
    if not pool:
        late = [c["ref"] for c in supported if c["service"] != alert_service]
        return {"status": "none", "late_dependency_changes": late}
    first = min(c["onset"] for c in pool)
    winners = [c for c in pool if c["onset"] == first]
    if len({c["ref"] for c in winners}) > 1:
        return {"status": "ambiguous", "refs": sorted(c["ref"] for c in winners)}
    return {"status": "cause", "change": winners[0]}


# ---------- IP7: memory ----------

def memory_trend(usable: dict, service: str, alert_time: datetime) -> dict[str, Any]:
    start = alert_time - timedelta(minutes=120)
    bins: list[list[float]] = [[] for _ in range(8)]
    for m in range(120):
        row = usable.get((service, fmt(start + timedelta(minutes=m))))
        if row is not None:
            bins[m // 15].append(row["mem_pct"])
    now = usable.get((service, fmt(alert_time))) or usable.get((service, fmt(alert_time - timedelta(minutes=1))))
    current = now["mem_pct"] if now else None
    counts = [len(b) for b in bins]
    medians = [round(statistics.median(b), 2) if b else None for b in bins]
    out = {"service": service, "window": f"{fmt(start)}..{fmt(alert_time)}", "bin_counts": counts,
           "bin_medians": medians, "current_mem_pct": current}
    if min(counts) < 12 or current is None:
        return {**out, "leak": False, "why": "fewer than 12 usable samples in a 15-minute bin"}
    steps = [round(b - a, 2) for a, b in zip(medians, medians[1:])]
    rising, net, worst = sum(s > 0 for s in steps), round(medians[-1] - medians[0], 2), min(steps)
    leak = rising >= 6 and net >= 5 and worst >= -2 and current > MEMORY_LIMIT
    return {**out, "rising_steps": rising, "net_rise": net, "largest_drop": worst, "leak": leak}


# ---------- IP8: load ----------

def _healthy(row: dict[str, Any], normal_p95: float) -> bool:
    return row["cpu_pct"] < CPU_LIMIT and row["error_rate_pct"] <= ERROR_LIMIT \
        and row["p95_latency_ms"] <= LATENCY_FACTOR * normal_p95


def _mad(values: list[float]) -> tuple[float, float]:
    centre = statistics.median(values)
    return centre, statistics.median(abs(v - centre) for v in values)


def load_profile(usable: dict, baseline_rows: list[dict], service: str, alert_time: datetime,
                 normal_p95: float) -> dict[str, Any]:
    recent = [usable[(service, fmt(alert_time - timedelta(minutes=m)))] for m in range(1, 61)
              if (service, fmt(alert_time - timedelta(minutes=m))) in usable][:5]
    out: dict[str, Any] = {"service": service, "load": False}
    if len(recent) < 5:
        return {**out, "why": "fewer than 5 usable minutes before the alert"}
    cpu = [r["cpu_pct"] for r in recent]
    rps = statistics.median(r["rps"] for r in recent)
    out.update(last5_from=recent[-1]["ts"], last5_cpu=cpu, current_rps=rps)
    healthy = [r for r in usable_rows(baseline_rows).values() if _healthy(r, normal_p95)]
    per_day = Counter(r["day"] for r in healthy) if healthy else {}
    days = [d for d, n in per_day.items() if n >= 10]        # a day counts with >= 10 healthy minutes
    healthy = [r for r in healthy if r["day"] in days]
    if len(days) >= 3:
        values, source = [r["rps"] for r in healthy], f"same time of day +-15 min, {len(days)} previous days"
    else:
        local = [usable[(service, fmt(alert_time - timedelta(minutes=m)))] for m in range(61, 121)
                 if (service, fmt(alert_time - timedelta(minutes=m))) in usable]
        values = [r["rps"] for r in local if _healthy(r, normal_p95)]
        source = f"healthy minutes {fmt(alert_time - timedelta(minutes=120))}..{fmt(alert_time - timedelta(minutes=60))}"
        if len(values) < 30:
            return {**out, "why": "no baseline: <3 matching previous days and <30 healthy local minutes"}
    base, mad = _mad(values)
    ratio = round(rps / base, 2) if base else None
    cut = base + 3 * 1.4826 * mad
    load = all(c > CPU_LIMIT for c in cpu) and base > 0 and rps > 1.5 * base and rps > cut
    return {**out, "baseline_rps": base, "baseline_mad": round(mad, 2), "baseline_source": source,
            "ratio": ratio, "robust_cut": round(cut, 1), "load": load}


# ---------- facts and the full decision ----------

def gather_facts(pack: DataPack, alert: Alert) -> dict[str, Any]:
    """Everything the policy needs, computed once from the data pack (no model involved)."""
    T = parse_minute(alert.fired_at)
    closure = pack.closure(alert.service)
    normal = {s: pack.normal_p95(s) for s in closure}
    usable = usable_rows(pack.metrics(closure, T - timedelta(minutes=180), T + timedelta(minutes=1)))
    episodes = {s: episode(usable, s, T, normal[s]) for s in closure}
    counted, ignored = split_providers(pack.provider_rows(closure, T - timedelta(minutes=60), T))
    changes = pack.changes(closure, T - timedelta(minutes=60), T)
    supported, rejected = classify_changes(changes, episodes)
    resolution = resolve_change(alert.service, episodes, supported)
    alert_onset = episodes[alert.service]["onset"]
    memory_services = [alert.service] + [s for s in closure[1:] if episodes[s]["onset"]
                                         and (alert_onset is None or episodes[s]["onset"] < alert_onset)]
    return {
        "alert": alert.model_dump(),
        "closure": closure,
        "coverage": coverage(usable, alert.service, T),
        "episodes": episodes,
        "providers": counted,
        "providers_ignored": ignored,
        "changes": changes,
        "notes": {c["ref"]: pack.change_note(c["ref"]) for c in changes if c["kind"] == "config"},
        "supported": supported,
        "rejected": rejected,
        "resolution": resolution,
        "memory": {s: memory_trend(usable, s, T) for s in memory_services},
        "load": load_profile(usable, pack.baseline_metrics(alert.service, T), alert.service, T,
                             normal[alert.service]),
        "allowed": {s: pack.allowed_fixes(s) for s in closure},
        "normal_p95": normal,
        "paths": {c["service"]: pack.path(alert.service, c["service"]) for c in supported},
    }


def fingerprint(facts: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()


def _escalate(reason: str, policy: list[str], **extra: Any) -> dict[str, Any]:
    return {"decision": "escalate", "reason_code": reason, "root_cause_service": None, "root_cause_ref": None,
            "fix_target": None, "policy": policy, "other_reasons": [], **extra}


def decide(facts: dict[str, Any]) -> dict[str, Any]:
    """IP2 -> IP3 -> IP4-6 -> IP7 -> IP8 -> IP9, with IP10 fix checks. Returns the expected decision."""
    service = facts["alert"]["service"]
    allowed = facts["allowed"]
    if facts["coverage"] < MIN_USABLE:
        return _escalate("INSUFFICIENT_EVIDENCE", ["IP2", "IP9"])
    resolution = facts["resolution"]
    cause = resolution.get("change")
    if facts["providers"]:
        first = facts["providers"][0]
        other = ["DEPLOY_REGRESSION" if cause["kind"] == "deployment" else "CONFIG_CHANGE"] if cause else []
        return {**_escalate("EXTERNAL_PROVIDER", ["IP3"]), "root_cause_service": first["service_affected"],
                "root_cause_ref": first["provider"], "other_reasons": other}
    if resolution["status"] == "ambiguous":
        return _escalate("INSUFFICIENT_EVIDENCE", ["IP5", "IP6", "IP9"])
    if cause:
        fix, reason = ("rollback", "DEPLOY_REGRESSION") if cause["kind"] == "deployment" \
            else ("revert_config", "CONFIG_CHANGE")
        if fix not in allowed[cause["service"]]:
            return {**_escalate("INSUFFICIENT_EVIDENCE", ["IP10", "IP9"]), "other_reasons": [reason]}
        policy = ["IP4", "IP5"] + (["IP6"] if cause["service"] != service else [])
        return {"decision": fix, "reason_code": reason, "root_cause_service": cause["service"],
                "root_cause_ref": cause["ref"], "fix_target": cause["ref"], "policy": policy, "other_reasons": []}
    leaking = [s for s, m in facts["memory"].items() if m["leak"]]
    if len(leaking) > 1:
        return {**_escalate("INSUFFICIENT_EVIDENCE", ["IP7", "IP9"]), "other_reasons": ["MEMORY_LEAK"]}
    if leaking:
        target = leaking[0]
        if "restart" not in allowed[target]:
            return {**_escalate("INSUFFICIENT_EVIDENCE", ["IP7", "IP10"]), "other_reasons": ["MEMORY_LEAK"]}
        return {"decision": "restart", "reason_code": "MEMORY_LEAK", "root_cause_service": target,
                "root_cause_ref": None, "fix_target": target, "policy": ["IP7"], "other_reasons": []}
    if facts["load"]["load"]:
        if "scale_up" not in allowed[service]:
            return {**_escalate("INSUFFICIENT_EVIDENCE", ["IP8", "IP10"]), "root_cause_service": service,
                    "other_reasons": ["LOAD_SATURATION"]}
        return {"decision": "scale_up", "reason_code": "LOAD_SATURATION", "root_cause_service": service,
                "root_cause_ref": None, "fix_target": service, "policy": ["IP8"], "other_reasons": []}
    return _escalate("INSUFFICIENT_EVIDENCE", ["IP9"])


def required_specialists(facts: dict[str, Any], findings: dict[str, Any]) -> dict[str, str]:
    """Deterministic coverage gate: specialist -> why it is required (given what is known so far)."""
    metric = facts["alert"]["metric"]
    need: dict[str, str] = {}
    if facts["providers"] or facts["providers_ignored"]:
        need["provider"] = "a provider status row overlaps the hour before the alert (IP3)"
    if facts["changes"]:
        need["change"] = f"{len(facts['changes'])} candidate change(s) in the 60-minute look-back (IP4)"
    if metric in ("error_rate_pct", "p95_latency_ms") or "change" in need:
        need["telemetry"] = "onsets are needed to judge timing (IP5)"
    change = findings.get("change")
    no_supported_change = not facts["changes"] or (change is not None and not (change.get("target") or {}).get("ref"))
    if metric in ("mem_pct", "cpu_pct") or (no_supported_change and not facts["providers"]):
        need["resource"] = "no change explains the alert yet; memory and load must be checked (IP7, IP8)"
    return need


# ---------- result: timeline and citations from verified facts ----------

def _change_event(c: dict, status: str, why: str | None = None) -> dict:
    event = {"at": c["at"], "type": "deployment" if c["kind"] == "deployment" else "config_change",
             "ref": c["ref"], "service": c["service"], "status": status}
    if c["kind"] == "deployment":
        event["version"] = c["version"]
    else:
        event.update(setting=c["key"], old_value=c["old_value"], new_value=c["new_value"])
    if why:
        event["why"] = why
    return event


def build_result(case_id: str, trace_id: str, facts: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
    alert = facts["alert"]
    svc, T = alert["service"], alert["fired_at"]
    window = f"{fmt(parse_minute(T) - timedelta(minutes=60))}..{T}"
    timeline: list[dict] = [{"at": T, "type": "alert", "ref": alert["alert_id"], "service": svc,
                             "metric": alert["metric"], "value": alert["value"], "threshold": alert["threshold"]}]
    cites = [alert["alert_id"]]
    reason, decision = d["reason_code"], d["decision"]
    cause = facts["resolution"].get("change")
    rejected = {r["ref"]: r["why"] for r in facts["rejected"]}

    def onset(service: str) -> None:
        ep = facts["episodes"].get(service) or {}
        if ep.get("onset") and not any(e.get("type") == "abnormal_onset" and e["service"] == service for e in timeline):
            timeline.append({"at": ep["onset"], "type": "abnormal_onset", "service": service,
                             "signals": ep["signals"], "left_censored": ep["left_censored"]})
            cites.append(f"METRICS:{service}:{window}")

    if facts["coverage"] < MIN_USABLE:
        timeline.append({"at": fmt(parse_minute(T) - timedelta(minutes=60)), "type": "evidence_gap", "service": svc,
                         "usable_minutes": facts["coverage"], "required": MIN_USABLE,
                         "ask": "service team to restore monitoring"})
        cites.append(f"METRICS:{svc}:{window}")
    elif reason == "EXTERNAL_PROVIDER":
        for row in facts["providers"]:
            end_key = "reported_end" if row["end_at"] > T else "end"
            timeline.append({"at": row["start_at"], "type": "provider_incident", "ref": row["provider"],
                             "service": row["service_affected"], "status": row["status"], end_key: row["end_at"]})
            cites += [row["provider"], f"RUNBOOK:{row['service_affected']}"]
        if cause:
            timeline.append(_change_event(cause, "supported but superseded by the provider incident (IP3)"))
            onset(cause["service"])
            cites.append(cause["ref"])
    elif decision in ("rollback", "revert_config") and cause:
        timeline.append(_change_event(cause, "supported"))
        cites += [cause["ref"], f"RUNBOOK:{cause['service']}"]
        if cause["kind"] == "config" and (facts["notes"].get(cause["ref"]) or {}).get("source"):
            cites.append(facts["notes"][cause["ref"]]["source"])
        path = facts.get("paths", {}).get(cause["service"]) or [svc, cause["service"]]
        for service in path:
            onset(service)
        if cause["service"] != svc:
            timeline[-1]["dependency_path"] = path
        for c in facts["changes"]:                    # IP9: show what was ruled out, not only the winner
            if c["ref"] != cause["ref"]:
                timeline.append(_change_event(c, "rejected" if c["ref"] in rejected else "supported, not chosen (IP6)",
                                              rejected.get(c["ref"])))
                cites.append(c["ref"])
    elif reason == "MEMORY_LEAK" or "MEMORY_LEAK" in d.get("other_reasons", []):
        for service, m in facts["memory"].items():
            if m["leak"]:
                start = m["window"].split("..")[0]
                timeline += [{"at": start, "type": "memory_trend_start", "service": service,
                              "median_mem_pct": m["bin_medians"][0]},
                             {"at": T, "type": "memory_now", "service": service, "mem_pct": m["current_mem_pct"],
                              "net_rise": m["net_rise"], "rising_steps": m["rising_steps"]}]
                cites += [f"METRICS:{service}:{m['window']}", f"RUNBOOK:{service}"]
    elif reason == "LOAD_SATURATION" or "LOAD_SATURATION" in d.get("other_reasons", []):
        load = facts["load"]
        timeline.append({"at": load["last5_from"], "type": "load_saturation", "service": svc,
                         "cpu_pct": load["last5_cpu"], "rps": load["current_rps"], "baseline_rps": load["baseline_rps"],
                         "ratio": load["ratio"], "baseline": load["baseline_source"]})
        cites.append(f"METRICS:{svc}:{load['last5_from']}..{T}")
    if decision == "escalate" and reason == "INSUFFICIENT_EVIDENCE" and facts["coverage"] >= MIN_USABLE:
        for c in facts["changes"]:
            timeline.append(_change_event(c, "rejected" if c["ref"] in rejected else "supported",
                                          rejected.get(c["ref"])))
            cites.append(c["ref"])
        onset(svc)
    cites += [f"RUNBOOK:{svc}", *d["policy"]]
    timeline.sort(key=lambda e: (e["at"], e["type"] != "alert"))
    result = {"case_id": case_id, "decision": decision, "reason_code": reason, "amount": None,
              "citations": list(dict.fromkeys(cites)), "needs_human": decision in NEEDS_HUMAN,
              "trace_id": trace_id, "root_cause_service": d["root_cause_service"],
              "root_cause_ref": d["root_cause_ref"], "fix_target": d["fix_target"], "timeline": timeline,
              "other_reasons": list(d.get("other_reasons", [])), "policy": list(d["policy"])}
    if decision == "revert_config" and cause:
        result["action"] = {"setting": cause["key"], "restore_value": cause["old_value"],
                            "current_value": cause["new_value"]}
    elif decision == "rollback" and cause:
        result["action"] = {"deployment": cause["ref"], "deployed_version": cause["version"]}
    if d.get("escalated_because"):
        result["escalated_because"] = d["escalated_because"]
    return result
