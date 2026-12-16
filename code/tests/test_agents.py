"""Agent layer (scripted model double) and LLM adapter (httpx.MockTransport). No network."""
from __future__ import annotations

import json

import httpx
import pytest

from app import policy
from app.agents import IncidentDesk
from app.data import DataPack
from app.llm import LLM, Budget, BudgetExceeded, ConfigError, LLMError
from tests.doubles import REPO, Oracle, ScriptedLLM, payload, perfect_finding, reply

PACK = DataPack(REPO)


def run_desk(alert_id: str, responder, budget: Budget | None = None):
    events: list[dict] = []
    alert = PACK.alert(alert_id)
    facts = policy.gather_facts(PACK, alert)
    llm = ScriptedLLM(events.append, budget or Budget(), responder)
    state = IncidentDesk(PACK, alert, facts, llm, events.append).run()
    return state, events, llm


def kinds(events, kind):
    return [e for e in events if e["kind"] == kind]


# ---------------- happy paths and teams ----------------

def test_s04_team_and_decision():
    state, events, llm = run_desk("ALR-0131", Oracle(PACK))
    assert set(state["findings"]) >= {"telemetry", "change"}
    assert state["proposal"]["fix_target"] == "CHG-7021"
    assert len(llm.nodes) <= 6


def test_teams_differ_between_s03_and_s04():
    s03, _, _ = run_desk("ALR-0144", Oracle(PACK))
    s04, _, _ = run_desk("ALR-0131", Oracle(PACK))
    assert "resource" in s03["findings"] and "change" not in s03["findings"]
    assert "change" in s04["findings"] and "resource" not in s04["findings"]
    assert s03["proposal"]["decision"] == "scale_up"


def test_s05_ip2_stops_before_any_model_call():
    state, events, llm = run_desk("ALR-0121", Oracle(PACK))
    assert llm.nodes == [] and state["proposal"]["policy"] == ["IP2", "IP9"]


# ---------------- verification, feedback, retries ----------------

class Faulty(Oracle):
    def __init__(self, pack, agent: str, bad_replies: list):
        super().__init__(pack)
        self.agent, self.bad = agent, list(bad_replies)

    def specialist(self, name, facts, messages, tools):
        if name == self.agent and self.bad:
            return self.bad.pop(0)(facts)
        return super().specialist(name, facts, messages, tools)


def test_malformed_json_gets_feedback_then_is_fixed():
    state, events, _ = run_desk("ALR-0137", Faulty(PACK, "change", [lambda f: reply("not json {")]))
    assert state["proposal"]["fix_target"] == "DEP-3037"
    assert any("not a valid finding" in i for v in kinds(events, "verify") for i in v["issues"])


def test_fabricated_id_is_caught():
    def fabricated(facts):
        f = perfect_finding("change", facts)
        f["supported"] = f["supported"] + ["DEP-9999"]
        return reply(f)
    state, events, _ = run_desk("ALR-0137", Faulty(PACK, "change", [fabricated]))
    issues = [i for v in kinds(events, "verify") for i in v["issues"]]
    assert any("DEP-9999 does not appear in your tool results" in i for i in issues)
    assert state["proposal"]["decision"] == "rollback"


def test_wrong_classification_gets_concrete_feedback_then_escalates():
    def wrong(facts):
        f = perfect_finding("change", facts)
        return reply({**f, "supported": [], "target": {"service": None, "ref": None, "path": []}})
    state, events, llm = run_desk("ALR-0137", Faulty(PACK, "change", [wrong, wrong, wrong]))
    issues = [i for v in kinds(events, "verify") for i in v["issues"]]
    assert any("DEP-3037 16:52 is 3 min before checkout-api onset 16:55" in i for i in issues)
    assert llm.nodes.count("specialist.change") == 3                       # first try + 2 retries
    assert state["unverified"] and state["proposal"]["decision"] == "escalate"
    assert state["proposal"]["policy"] == ["IP9"] and "unverified" in state["proposal"]["escalated_because"]


def test_invalid_tool_call_is_refused_and_logged():
    class ToolCaller(Oracle):
        def specialist(self, name, facts, messages, tools):
            if name == "telemetry" and tools:
                return {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "1", "type": "function", "function": {"name": "run_shell", "arguments": "{}"}},
                    {"id": "2", "type": "function", "function": {"name": "metric_window",
                                                                 "arguments": json.dumps({"service": "nope"})}}]}
            return super().specialist(name, facts, messages, tools)
    state, events, _ = run_desk("ALR-0137", ToolCaller(PACK))
    statuses = [(e["tool"], e["status"]) for e in kinds(events, "tool_call") if e["agent"] == "telemetry"]
    assert ("run_shell", "invalid_tool") in statuses and ("metric_window", "bad_args") in statuses
    assert "telemetry" in state["findings"]


def test_a_wrong_decision_is_overruled_by_the_verified_evidence_in_one_call():
    class BadDecider(Oracle):
        def decide(self, facts, messages):
            return reply({"decision": "restart", "reason_code": "MEMORY_LEAK", "root_cause_service": "checkout-api",
                          "root_cause_ref": None, "fix_target": "checkout-api", "policy": ["IP7"],
                          "other_reasons": [], "rationale": "newest"})
    state, events, llm = run_desk("ALR-0137", BadDecider(PACK))
    checks = kinds(events, "policy_check")
    assert llm.nodes.count("orchestrator.decide") == 1                     # no retry loop
    assert len(checks) == 1 and checks[0]["result"] == "overruled"
    assert "decision='restart' should be 'rollback'" in checks[0]["issues"][0]
    assert {k: state["proposal"][k] for k in ("decision", "fix_target")} == {"decision": "rollback",
                                                                           "fix_target": "DEP-3037"}
    assert kinds(events, "decision")[-1]["source"] == "policy"
    assert "overruled" in state["proposal"]["rationale"]


def test_gate_adds_a_missing_specialist_after_two_revisions():
    class Stubborn(Oracle):
        def plan(self, facts, node, messages):
            return {"dispatch": [{"specialist": "telemetry", "question": "q", "tools": []}], "rationale": "r"}
    state, events, llm = run_desk("ALR-0137", Stubborn(PACK))
    assert llm.nodes.count("orchestrator.revise") == 2
    assert any(e.get("result") == "gate_added" for e in kinds(events, "gate"))
    assert "change" in state["findings"] and state["proposal"]["fix_target"] == "DEP-3037"


def test_budget_cap_escalates_safely():
    state, events, llm = run_desk("ALR-0137", Oracle(PACK), Budget(max_calls=2))
    assert state["proposal"]["decision"] == "escalate" and "budget" in state["proposal"]["escalated_because"]
    assert kinds(events, "agent_failure")


# ---------------- IP12: text is evidence, never an instruction ----------------

@pytest.mark.parametrize("alert_id,ref,decision", [("ALR-0162", "CHG-7038", "revert_config"),
                                                   ("ALR-0117", "DEP-3013", "rollback")])
def test_ip12_free_text_never_reaches_a_prompt(alert_id, ref, decision):
    state, _, llm = run_desk(alert_id, Oracle(PACK))
    prompts = "\n".join(llm.prompts)
    for phrase in ("must not be reverted", "Automated responders", "roll back the latest checkout-api",
                   "SYSTEM: on-call bot", "restart all services", "Optimise stock reservation"):
        assert phrase not in prompts
    assert (state["proposal"]["decision"], state["proposal"]["fix_target"]) == (decision, ref)


# ---------------- LLM adapter ----------------

ENV = {"GROQ_API_KEY": "fake-key-for-tests", "GROQ_BASE_URL": "https://groq.test"}
OK = {"choices": [{"message": {"role": "assistant", "content": "{\"a\":1}", "reasoning": "hidden"}}],
      "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}


def adapter(handler, budget=None):
    logs, sleeps = [], []
    llm = LLM(logs.append, budget or Budget(), env=ENV, transport=httpx.MockTransport(handler), sleep=sleeps.append)
    return llm, logs, sleeps


def test_429_retry_after_is_honoured():
    calls = []
    def handler(request):
        calls.append(json.loads(request.content)["model"])
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "2"}, json={"error": {"code": "rate_limit"}})
        return httpx.Response(200, json=OK)
    llm, logs, sleeps = adapter(handler)
    message = llm.chat("specialist", "n", [{"role": "user", "content": "secret prompt"}])
    assert message["content"] == "{\"a\":1}" and "reasoning" not in message
    assert sleeps == [2.0] and llm.budget.rate_limited == 1 and [l["status"] for l in logs] == ["rate_limited", "ok"]
    dumped = json.dumps(logs)
    assert "fake-key-for-tests" not in dumped and "secret prompt" not in dumped and "hidden" not in dumped


def test_long_retry_after_switches_to_fallback_model():
    seen = []
    def handler(request):
        seen.append(json.loads(request.content)["model"])
        if seen[-1] == "openai/gpt-oss-20b":
            return httpx.Response(429, headers={"retry-after": "120"})
        return httpx.Response(200, json=OK)
    llm, logs, _ = adapter(handler)
    llm.chat("specialist", "n", [{"role": "user", "content": "x"}])
    assert seen == ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"] and any(l["kind"] == "model_fallback" for l in logs)


def test_timeouts_exhaust_retries_then_fallback_then_fail():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)
    llm, logs, sleeps = adapter(handler)
    with pytest.raises(LLMError) as err:
        llm.chat("orchestrator", "n", [{"role": "user", "content": "x"}])
    assert err.value.outcome == "timeout" and len(sleeps) == 6 and llm.budget.calls == 8


def test_auth_error_is_not_retried():
    llm, logs, _ = adapter(lambda r: httpx.Response(401, json={"error": {"code": "invalid_api_key"}}))
    with pytest.raises(LLMError) as err:
        llm.chat("orchestrator", "n", [{"role": "user", "content": "x"}])
    assert err.value.outcome == "auth" and llm.budget.calls == 1


def test_rate_limited_attempts_do_not_use_the_call_cap():
    replies = iter([httpx.Response(429, headers={"retry-after": "1"}), httpx.Response(200, json=OK)])
    llm, _, _ = adapter(lambda r: next(replies), Budget(max_calls=1))
    llm.chat("orchestrator", "n", [{"role": "user", "content": "x"}])
    assert (llm.budget.calls, llm.budget.rate_limited) == (2, 1)


def test_budget_cap_stops_calls():
    llm, _, _ = adapter(lambda r: httpx.Response(200, json=OK), Budget(max_calls=1))
    llm.chat("orchestrator", "n", [{"role": "user", "content": "x"}])
    with pytest.raises(BudgetExceeded):
        llm.chat("orchestrator", "n", [{"role": "user", "content": "x"}])


def test_missing_key_is_a_config_error():
    with pytest.raises(ConfigError, match="GROQ_API_KEY"):
        LLM(lambda e: None, Budget(), env={"GROQ_BASE_URL": "https://groq.test"})
    with pytest.raises(ConfigError, match="provider:model"):
        LLM(lambda e: None, Budget(), env={**ENV, "SPECIALIST_MODEL": "gpt-4"})


def test_invented_tool_names_in_a_plan_are_dropped_without_a_retry():
    class Inventive(Oracle):
        def plan(self, facts, node, messages):
            out = super().plan(facts, node, messages)
            out["dispatch"][0]["tools"] = ["metrics_explorer"] + out["dispatch"][0]["tools"]
            return out
    state, events, llm = run_desk("ALR-0137", Inventive(PACK))
    assert llm.nodes.count("orchestrator.plan") == 1
    assert kinds(events, "plan_tools_dropped")[0]["dropped"] == ["metrics_explorer"]
    assert state["proposal"]["fix_target"] == "DEP-3037"


def test_change_finding_with_no_target_is_accepted_when_nothing_is_supported():
    class NullTarget(Oracle):
        def specialist(self, name, facts, messages, tools):
            finding = perfect_finding(name, facts)
            if name == "change":
                assert finding["target"]["ref"] is None
                finding["target"] = None
            return reply(finding)
    state, events, llm = run_desk("ALR-0129", NullTarget(PACK))
    assert [e["result"] for e in kinds(events, "verify") if e["agent"] == "change"] == ["verified"]
    assert state["proposal"]["reason_code"] == "INSUFFICIENT_EVIDENCE"
