"""The decide step. The verified evidence decides, through the policy engine; the orchestrator proposes once and
is overruled (not retried) when it disagrees or sends an invalid reply. Regression for UC3-PACK-0168, where
three invalid proposals in a row turned a verified config-change cause into an INSUFFICIENT_EVIDENCE escalation
with no root cause and needs_human false. All offline: scripted model double, no provider calls."""
from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import __main__ as cli
from app import policy
from app.agents import IncidentDesk, shape_feedback, unsupported
from app.data import DataPack, fmt
from app.domain import FIX_REASON, DecisionProposal
from app.llm import Budget, LLMError
from app.runtime import Runtime
from tests.doubles import (REPO, T0, Oracle, ScriptedLLM, factory, healthy, make_pack, minutes_before, payload,
                           perfect_finding, reply)

CODE = Path(__file__).resolve().parent.parent
PACK = DataPack(REPO)
KEY = ("decision", "reason_code", "root_cause_service", "root_cause_ref", "fix_target")
LABELLED = sorted([(p, CODE / "tests" / "expected" / p.name) for p in (CODE / "tests" / "cases").glob("*.json")]
                  + [(p, REPO / "samples" / "expected" / p.name) for p in (REPO / "samples").glob("UC3-*.json")])
SHAPES = ("reason code as decision", "policy id as reason code", "wrong change fix", "escalate with nulls",
          "not json")


def shapes(d: dict) -> dict:
    """The kinds of reply the live orchestrator sent in the 15 Dec traces, built around the right answer d."""
    good = {**{k: d[k] for k in KEY}, "policy": d["policy"], "other_reasons": d["other_reasons"], "rationale": "r"}
    other_fix = "revert_config" if d["decision"] == "rollback" else "rollback"
    ref = d["root_cause_ref"] or "DEP-0000"
    return {"reason code as decision": {**good, "decision": d["reason_code"]},
            "policy id as reason code": {**good, "reason_code": d["policy"][0]},
            "wrong change fix": {**good, "decision": other_fix, "reason_code": FIX_REASON[other_fix],
                                 "root_cause_ref": ref, "fix_target": ref},
            "escalate with nulls": {**good, "decision": "escalate", "reason_code": "INSUFFICIENT_EVIDENCE",
                                    "root_cause_service": None, "root_cause_ref": None, "fix_target": None},
            "not json": "The root cause is the most recent change."}


class Decider(Oracle):
    """Perfect specialists. The decide reply is `send` (a dict or text), the named shape, or the right answer."""

    def __init__(self, pack, shape: str | None = None, send=None):
        super().__init__(pack)
        self.shape, self.send, self.decide_messages = shape, send, []

    def decide(self, facts, messages):
        self.decide_messages.append(messages)
        if self.send is not None:
            if isinstance(self.send, Exception):
                raise self.send
            return reply(self.send)
        if self.shape:
            return reply(shapes(policy.decide(facts))[self.shape])
        return super().decide(facts, messages)


def run_desk(pack: DataPack, alert_id: str, responder, budget: Budget | None = None):
    events: list[dict] = []
    alert = pack.alert(alert_id)
    llm = ScriptedLLM(events.append, budget or Budget(), responder)
    state = IncidentDesk(pack, alert, policy.gather_facts(pack, alert), llm, events.append).run()
    return state, events, llm


def run_case(tmp_path: Path, case_file: Path, responder):
    """A whole case through the runtime, as the eval runs it; returns the saved result and the run's trace."""
    sink: list = []
    rt = Runtime(REPO, out_dir=tmp_path / "out", mock_dir=tmp_path / "mock_system",
                 llm_factory=factory(responder, sink), echo=lambda text: None)
    status = rt.run(json.loads(case_file.read_text()), tmp_path / "result.json", "plain")
    result = json.loads((tmp_path / "result.json").read_text())
    trace = rt.out_dir / "traces" / f"{status['run_id']}.jsonl"
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    return result, events, sum(llm.nodes.count("orchestrator.decide") for llm in sink), \
        cli.decision_path(rt, status["run_id"], result)[0]


def kinds(events, kind):
    return [e for e in events if e["kind"] == kind]


# ---------------- every labelled case x every observed bad reply ----------------

@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("case_file,label_file", LABELLED, ids=[c.stem for c, _ in LABELLED])
def test_a_bad_proposal_never_changes_a_labelled_outcome(tmp_path: Path, case_file, label_file, shape):
    result, events, decide_calls, path = run_case(tmp_path, case_file, Decider(PACK, shape))
    score, missed = cli.score_case(result, json.loads(label_file.read_text()))
    assert score == 1.0, missed
    assert not result.get("escalated_because")                     # never a technical fallback
    assert decide_calls <= 1                                         # one proposal, no retry loop (0: IP2 stop)
    alert_id = json.loads(case_file.read_text())["input"]["alert_id"]
    d = policy.decide(policy.gather_facts(PACK, PACK.alert(alert_id)))
    bad = shapes(d)[shape]
    if "IP2" in d["policy"]:
        assert decide_calls == 0 and path == "IP2 coverage stop"
    elif isinstance(bad, dict) and all(bad[k] == d[k] for k in KEY):  # the "mistake" happens to be right here
        assert kinds(events, "policy_check")[0]["result"] == "agreed"
        assert path == "verified evidence: orchestrator agreed"
    else:
        assert kinds(events, "policy_check")[0]["result"] == "overruled"
        assert path.startswith("verified evidence: orchestrator overruled (")


@pytest.mark.parametrize("case_file,label_file", LABELLED, ids=[c.stem for c, _ in LABELLED])
def test_every_engine_decision_is_a_valid_proposal(case_file, label_file):
    """The cross-field rules describe the engine's own decisions, so a model that copies the policy passes."""
    d = policy.decide(policy.gather_facts(PACK, PACK.alert(json.loads(case_file.read_text())["input"]["alert_id"])))
    DecisionProposal.model_validate({**{k: d[k] for k in KEY}, "policy": d["policy"],
                                     "other_reasons": d["other_reasons"], "rationale": "r"})


# ---------------- UC3-PACK-0168 replay ----------------

CHG_7041 = {"root_cause_service": "auth-service", "root_cause_ref": "CHG-7041", "fix_target": "CHG-7041",
            "policy": ["IP4", "IP5"], "other_reasons": [], "rationale": "r"}


@pytest.mark.parametrize("sent", [
    {**CHG_7041, "decision": "DEPLOY_REGRESSION", "reason_code": "IP5"},          # attempt 1 (its reason_code was
    {**CHG_7041, "decision": "revert_config", "reason_code": "IP4"},              #   cut from the log; IP5 stands in)
    {**CHG_7041, "decision": "rollback", "reason_code": "DEPLOY_REGRESSION"},     # attempt 3: wrong fix for a config
], ids=["attempt1-reason-as-decision", "attempt2-policy-as-reason", "attempt3-rollback-for-config"])
def test_uc3_pack_0168_a_verified_config_change_is_reverted_whatever_the_orchestrator_sends(tmp_path: Path, sent):
    case = CODE / "tests" / "cases" / "UC3-PACK-0168.json"
    result, events, decide_calls, path = run_case(tmp_path, case, Decider(PACK, send=sent))
    assert {k: result[k] for k in KEY} == {"decision": "revert_config", "reason_code": "CONFIG_CHANGE",
                                           "root_cause_service": "auth-service", "root_cause_ref": "CHG-7041",
                                           "fix_target": "CHG-7041"}
    assert result["needs_human"] is True and not result.get("escalated_because")
    assert cli.score_case(result, json.loads((CODE / "tests" / "expected" / case.name).read_text()))[0] == 1.0
    assert decide_calls == 1 and path.startswith("verified evidence: orchestrator overruled")
    change = [e["finding"] for e in kinds(events, "finding") if e["agent"] == "change"]
    assert change[0]["target"] == {"service": "auth-service", "ref": "CHG-7041", "path": ["auth-service"],
                                   "kind": "config"}


# ---------------- escalation is preserved ----------------

def test_competing_changes_still_escalate_when_the_orchestrator_is_confident(tmp_path: Path):
    rows = [healthy(t, "app", error_rate_pct=8.0 if (T0 - t) <= timedelta(minutes=10) else 0.5)
            for t in minutes_before(T0, 180)]
    pack = make_pack(tmp_path, services=["app"], metrics=rows + [healthy(T0, "app", error_rate_pct=8.0)],
                     deployments=[("DEP-0001", "app", "v1", fmt(T0 - timedelta(minutes=14)))],
                     configs=[("CHG-0002", "app", "pool", "10", "1", fmt(T0 - timedelta(minutes=12)))],
                     alerts=[("ALR-9002", fmt(T0), "app", "error_rate_pct", 8, 5, "P1")])
    confident = {"decision": "revert_config", "reason_code": "CONFIG_CHANGE", "root_cause_service": "app",
                 "root_cause_ref": "CHG-0002", "fix_target": "CHG-0002", "policy": ["IP5"], "other_reasons": [],
                 "rationale": "CHG-0002 is the newest change"}
    state, events, _ = run_desk(pack, "ALR-9002", Decider(pack, send=confident))
    p = state["proposal"]
    assert (p["decision"], p["reason_code"], p["fix_target"]) == ("escalate", "INSUFFICIENT_EVIDENCE", None)
    assert kinds(events, "policy_check")[0]["result"] == "overruled"


def test_budget_running_out_at_decide_still_escalates_and_names_what_was_verified():
    _, _, llm = run_desk(PACK, "ALR-0137", Oracle(PACK))
    state, events, _ = run_desk(PACK, "ALR-0137", Oracle(PACK),
                                Budget(max_calls=llm.nodes.index("orchestrator.decide")))
    p = state["proposal"]
    assert (p["decision"], p["policy"], p["root_cause_ref"], p["fix_target"]) == ("escalate", ["IP9"], None, None)
    assert "budget" in p["escalated_because"]
    assert "verified so far: change DEP-3037 on checkout-api" in p["escalated_because"]


def test_a_rate_limited_decide_call_escalates_as_before():
    state, events, _ = run_desk(PACK, "ALR-0137", Decider(PACK, send=LLMError("rate_limited", "retry-after 30s")))
    assert state["proposal"]["policy"] == ["IP9"] and "rate_limited" in state["proposal"]["escalated_because"]
    assert kinds(events, "agent_failure")[-1]["node"] == "decide"


def test_an_auth_error_at_decide_still_fails_the_run():
    with pytest.raises(LLMError):
        run_desk(PACK, "ALR-0137", Decider(PACK, send=LLMError("auth", "rejected the API key")))


def test_a_reply_the_provider_rejects_is_overruled_not_escalated():
    state, events, _ = run_desk(PACK, "ALR-0137", Decider(PACK, send=LLMError("malformed", "not a completion")))
    assert state["proposal"]["fix_target"] == "DEP-3037"
    assert "provider rejected the reply (malformed)" in kinds(events, "policy_check")[0]["issues"][0]


@pytest.mark.parametrize("expected,findings,ok", [
    ({"decision": "revert_config", "reason_code": "CONFIG_CHANGE", "root_cause_ref": "CHG-1", "fix_target": "CHG-1"},
     {"change": {"target": {"ref": "CHG-1"}}}, True),
    ({"decision": "revert_config", "reason_code": "CONFIG_CHANGE", "root_cause_ref": "CHG-1", "fix_target": "CHG-1"},
     {"change": {"target": {"ref": "CHG-2"}}}, False),
    ({"decision": "rollback", "reason_code": "DEPLOY_REGRESSION", "root_cause_ref": "DEP-1", "fix_target": "DEP-1"},
     {}, False),
    ({"decision": "restart", "reason_code": "MEMORY_LEAK", "root_cause_ref": None, "fix_target": "svc"},
     {"resource": {"memory_leak": ["svc"], "load": False}}, True),
    ({"decision": "restart", "reason_code": "MEMORY_LEAK", "root_cause_ref": None, "fix_target": "svc"},
     {"resource": {"memory_leak": [], "load": False}}, False),
    ({"decision": "scale_up", "reason_code": "LOAD_SATURATION", "root_cause_ref": None, "fix_target": "svc"},
     {"resource": {"memory_leak": [], "load": False}}, False),
    ({"decision": "escalate", "reason_code": "EXTERNAL_PROVIDER", "root_cause_ref": "PayCo", "fix_target": None},
     {"provider": {"overlapping": ["PayCo"]}}, True),
    ({"decision": "escalate", "reason_code": "EXTERNAL_PROVIDER", "root_cause_ref": "PayCo", "fix_target": None},
     {"provider": {"overlapping": []}}, False),
    ({"decision": "escalate", "reason_code": "INSUFFICIENT_EVIDENCE", "root_cause_ref": None, "fix_target": None},
     {}, True),
])
def test_an_action_the_verified_findings_do_not_support_is_not_taken(expected, findings, ok):
    assert (unsupported(expected, findings) is None) is ok


def test_unsupported_engine_decision_escalates_at_the_desk(monkeypatch):
    real = policy.decide
    monkeypatch.setattr(policy, "decide", lambda facts: {**real(facts), "root_cause_ref": "DEP-0000",
                                                         "fix_target": "DEP-0000"})
    state, events, llm = run_desk(PACK, "ALR-0137", Oracle(PACK))
    assert state["proposal"]["decision"] == "escalate" and "do not support" in state["proposal"]["escalated_because"]
    assert "orchestrator.decide" not in llm.nodes


# ---------------- change kind, feedback, contract ----------------

@pytest.mark.parametrize("alert_id,ref,kind", [("ALR-0131", "CHG-7021", "config"), ("ALR-0137", "DEP-3037", "deployment"),
                                               ("ALR-0168", "CHG-7041", "config")])
def test_the_verified_change_target_carries_its_kind_into_the_decide_prompt(alert_id, ref, kind):
    oracle = Decider(PACK)
    state, _, _ = run_desk(PACK, alert_id, oracle)
    assert (state["findings"]["change"]["target"]["ref"], state["findings"]["change"]["target"]["kind"]) == (ref, kind)
    assert payload(oracle.decide_messages[0])["verified_findings"]["change"]["target"]["kind"] == kind


def test_a_wrong_change_kind_is_caught_and_fed_back():
    class WrongKind(Oracle):
        sent = False

        def specialist(self, name, facts, messages, tools):
            if name == "change" and not self.sent:
                self.sent = True
                f = perfect_finding("change", facts)
                return reply({**f, "target": {**f["target"], "kind": "deployment"}})
            return super().specialist(name, facts, messages, tools)
    state, events, _ = run_desk(PACK, "ALR-0168", WrongKind(PACK))
    issues = [i for v in kinds(events, "verify") for i in v["issues"]]
    assert "CHG-7041 is a config change per candidate_changes, not deployment" in issues
    assert state["proposal"]["decision"] == "revert_config"


def test_shape_feedback_names_every_bad_field_with_what_was_sent():
    with pytest.raises(ValidationError) as err:
        DecisionProposal.model_validate({**CHG_7041, "decision": "DEPLOY_REGRESSION", "reason_code": "IP4"})
    text = shape_feedback(err.value)
    assert text.startswith("decision: ") and '(got "DEPLOY_REGRESSION")' in text
    assert "reason_code: " in text and '(got "IP4")' in text                # the second error is not cut off
    assert "'revert_config'" in text and "'CONFIG_CHANGE'" in text          # allowed values are listed
    assert "http" not in text


def test_finding_feedback_uses_the_same_formatter():
    class BadField(Oracle):
        sent = False

        def specialist(self, name, facts, messages, tools):
            if name == "change" and not self.sent:
                self.sent = True
                return reply({**perfect_finding("change", facts), "supported": "DEP-3037"})
            return super().specialist(name, facts, messages, tools)
    state, events, _ = run_desk(PACK, "ALR-0137", BadField(PACK))
    issues = [i for v in kinds(events, "verify") for i in v["issues"]]
    assert 'reply is not a valid finding: supported: Input should be a valid list (got "DEP-3037")' in issues
    assert state["proposal"]["fix_target"] == "DEP-3037"


GOOD = {"decision": "revert_config", "reason_code": "CONFIG_CHANGE", **{k: CHG_7041[k] for k in CHG_7041
                                                                       if k not in ("decision", "reason_code")}}


@pytest.mark.parametrize("change,problem", [
    ({"reason_code": "DEPLOY_REGRESSION"}, "decision revert_config goes with reason_code CONFIG_CHANGE"),
    ({"fix_target": "auth-service"}, "revert_config needs fix_target = root_cause_ref"),
    ({"decision": "escalate", "reason_code": "INSUFFICIENT_EVIDENCE"}, "an escalation has fix_target null"),
    ({"decision": "escalate", "reason_code": "CONFIG_CHANGE", "fix_target": None},
     "decision escalate goes with EXTERNAL_PROVIDER or INSUFFICIENT_EVIDENCE"),
    ({"decision": "restart", "reason_code": "MEMORY_LEAK", "root_cause_ref": None},
     "restart needs fix_target = root_cause_service"),
])
def test_a_proposal_whose_fields_describe_different_actions_is_invalid(change, problem):
    DecisionProposal.model_validate(GOOD)
    with pytest.raises(ValidationError, match=re.escape(problem)):
        DecisionProposal.model_validate({**GOOD, **change})
