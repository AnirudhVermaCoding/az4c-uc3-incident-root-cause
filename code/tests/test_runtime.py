"""Runtime, CLI and approval screen with the scripted model double and temporary out/mock folders."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.__main__ as cli
from app.dashboard import create_app
from app.data import DataPack
from app.runtime import InputError, Runtime
from tests.doubles import REPO, Oracle, factory

S01 = {"case_id": "UC3-S01", "input": {"alert_id": "ALR-0137"}}      # rollback DEP-3037 (needs_human)
S02 = {"case_id": "UC3-S02", "input": {"alert_id": "ALR-0143"}}      # revert CHG-7023 (needs_human)
S04 = {"case_id": "UC3-S04", "input": {"alert_id": "ALR-0131"}}      # revert CHG-7021 (needs_human)
S05 = {"case_id": "UC3-S05", "input": {"alert_id": "ALR-0121"}}      # IP2 escalation, ticket only


@pytest.fixture
def rt(tmp_path: Path) -> Runtime:
    return Runtime(REPO, out_dir=tmp_path / "out", mock_dir=tmp_path / "mock_system",
                   llm_factory=factory(Oracle(DataPack(REPO))), echo=lambda text: None)


def lines(rt: Runtime, name: str) -> list[dict]:
    path = rt.mock_dir / name
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


def test_plain_run_saves_result_and_mock_records_and_rerun_overwrites(rt: Runtime, tmp_path: Path):
    out = tmp_path / "res" / "S01.json"
    first = rt.run(S01, out)
    result = json.loads(out.read_text())
    assert result["decision"] == "rollback" and result["approval"] == {"required": True, "status": "not_collected"}
    assert result["trace_id"] == first["run_id"]
    assert (rt.out_dir / "traces" / f"{first['run_id']}.jsonl").exists()
    ticket, action = lines(rt, "itsm_incidents.jsonl")[0], lines(rt, "ops_actions.jsonl")[0]
    assert ticket["fix_target"] == "DEP-3037" and ticket["assignment"] == "on-call"
    assert action["action"] == "rollback" and action["executed"] is False and action["kind"] == "remediation"
    second = rt.run(S01, out)                                           # same path: overwritten, not refused
    assert json.loads(out.read_text())["trace_id"] == second["run_id"]
    assert len(lines(rt, "itsm_incidents.jsonl")) == 2


def test_insufficient_evidence_gets_a_ticket_only(rt: Runtime, tmp_path: Path):
    rt.run(S05, tmp_path / "S05.json")
    ticket = lines(rt, "itsm_incidents.jsonl")[0]
    assert ticket["assignment"].startswith("service team") and lines(rt, "ops_actions.jsonl") == []


def test_provider_escalation_records_only_an_administrative_action(rt: Runtime, tmp_path: Path):
    rt.run({"case_id": "P", "input": {"alert_id": "ALR-0128"}}, tmp_path / "P.json")
    action = lines(rt, "ops_actions.jsonl")[0]
    assert (action["kind"], action["action"]) == ("administrative", "vendor_escalation")
    assert lines(rt, "itsm_incidents.jsonl")[0]["vendor_follow_up"]["sent"] is False


def test_await_then_approve_writes_once(rt: Runtime, tmp_path: Path):
    out = tmp_path / "S04.json"
    status = rt.run(S04, out, mode="await")
    assert status["status"] == "pending" and not out.exists() and not rt.mock_dir.exists()
    pending = rt.pending()
    assert pending[0]["proposal"]["result"]["fix_target"] == "CHG-7021"
    assert rt.approve(status["run_id"], "approve", by="cli", reviewer="pat")["status"] == "approved"
    result = json.loads(out.read_text())
    assert result["approval"]["status"] == "approved" and result["approval"]["reviewer"] == "pat"
    assert len(lines(rt, "itsm_incidents.jsonl")) == 1 and len(lines(rt, "ops_actions.jsonl")) == 1
    assert lines(rt, "ops_actions.jsonl")[0]["target"]["restore_value"] == "300"
    with pytest.raises(InputError, match="already finalized"):
        rt.approve(status["run_id"], "approve")
    assert len(lines(rt, "itsm_incidents.jsonl")) == 1


def test_reject_writes_nothing_and_change_is_refused(rt: Runtime, tmp_path: Path):
    out = tmp_path / "S02.json"
    run_id = rt.run(S02, out, mode="await")["run_id"]
    with pytest.raises(InputError, match="Part B"):
        rt.approve(run_id, "change")
    assert rt.approve(run_id, "reject")["status"] == "rejected"
    assert not out.exists() and not rt.mock_dir.exists()
    with pytest.raises(InputError):
        rt.approve(run_id, "approve")
    with pytest.raises(InputError, match="unknown run"):
        rt.approve("run-nope", "approve")


def test_crash_between_outbox_and_jsonl_replays_once(rt: Runtime, tmp_path: Path, monkeypatch):
    def crash(self):
        raise RuntimeError("power cut")
    monkeypatch.setattr(Runtime, "replay_outbox", crash)
    with pytest.raises(RuntimeError):
        rt.run(S01, tmp_path / "S01.json")
    monkeypatch.undo()
    assert not rt.mock_dir.exists()
    again = Runtime(REPO, out_dir=rt.out_dir, mock_dir=rt.mock_dir, llm_factory=rt.llm_factory, echo=rt.echo)
    assert len(lines(again, "itsm_incidents.jsonl")) == 1 and len(lines(again, "ops_actions.jsonl")) == 1
    assert again.replay_outbox() == 0
    assert (tmp_path / "S01.json").exists()            # written under the commit lock: a committed run has its file


def test_dashboard_requires_json_and_current_hash(rt: Runtime, tmp_path: Path):
    run_id = rt.run(S04, tmp_path / "S04.json", mode="await")["run_id"]
    client = create_app(rt).test_client()
    assert "Brightcart incident approvals" in client.get("/").get_data(as_text=True)
    item = client.get("/api/pending").get_json()[0]
    url = f"/api/runs/{run_id}/decision"
    assert client.post(url, data={"action": "approve"}).status_code == 415
    assert client.post(url, json={"action": "approve", "proposal_hash": "0" * 64}).status_code == 409
    ok = client.post(url, json={"action": "approve", "proposal_hash": item["proposal_hash"], "reviewer": "sam"})
    assert ok.status_code == 200 and (tmp_path / "S04.json").exists()
    assert client.get("/api/recent").get_json()[0]["approval"]["by"] == "screen"
    assert client.post(url, json={"action": "approve", "proposal_hash": item["proposal_hash"]}).status_code == 409
    assert len(lines(rt, "itsm_incidents.jsonl")) == 1 and len(lines(rt, "ops_actions.jsonl")) == 1


def test_pending_run_has_no_final_output(rt: Runtime, tmp_path: Path):
    run_id = rt.run(S04, tmp_path / "S04.json", mode="await")["run_id"]
    assert [p["run_id"] for p in rt.pending()] == [run_id] and rt.recent() == []
    assert not (tmp_path / "S04.json").exists() and not rt.mock_dir.exists()


def test_dashboard_reject_writes_nothing_and_is_listed_with_its_proposal(rt: Runtime, tmp_path: Path):
    run_id = rt.run(S02, tmp_path / "S02.json", mode="await")["run_id"]
    client = create_app(rt).test_client()
    item = client.get("/api/pending").get_json()[0]
    res = client.post(f"/api/runs/{run_id}/decision", json={"action": "reject", "proposal_hash": item["proposal_hash"],
                                                            "comment": "not now"})
    assert res.status_code == 200 and res.get_json()["written"] == []
    assert not (tmp_path / "S02.json").exists() and not rt.mock_dir.exists()
    assert client.get("/api/pending").get_json() == []
    recent = client.get("/api/recent").get_json()[0]
    assert (recent["status"], recent["approval"]["status"], recent["approval"]["comment"]) == \
        ("rejected", "rejected", "not now")
    assert recent["result"]["fix_target"] == "CHG-7023" and "approval" not in recent["result"]


def test_approve_is_refused_when_the_evidence_changed(rt: Runtime, tmp_path: Path, monkeypatch):
    run_id = rt.run(S04, tmp_path / "S04.json", mode="await")["run_id"]
    monkeypatch.setattr("app.runtime.policy.fingerprint", lambda facts: "different")
    with pytest.raises(InputError, match="evidence changed"):
        rt.approve(run_id, "approve")
    assert [p["run_id"] for p in rt.pending()] == [run_id]                # back to pending, nothing written
    assert not (tmp_path / "S04.json").exists() and not rt.mock_dir.exists()


def test_dashboard_notice_is_escaped_and_empty_queue_serves(rt: Runtime):
    client = create_app(rt, notice="TEST FIXTURE <b>x</b>").test_client()
    page = client.get("/").get_data(as_text=True)
    assert "TEST FIXTURE &lt;b&gt;x&lt;/b&gt;" in page and "<b>x</b>" not in page
    assert client.get("/api/pending").get_json() == [] and client.get("/api/recent").get_json() == []
    assert "No incidents are waiting for approval." in page


def test_fixture_seeds_each_reviewer_state(tmp_path: Path):
    from tests.fixture_dashboard import build
    rt = build(tmp_path)
    assert [p["case_id"] for p in rt.pending()] == ["UC3-S04", "UC3-S01"]
    states = {r["case_id"]: r["approval"]["status"] for r in rt.recent()}
    assert states == {"UC3-S02": "rejected", "UC3-S05": "not_required"}
    s05 = next(r for r in rt.recent() if r["case_id"] == "UC3-S05")["result"]
    assert any(e["type"] == "evidence_gap" for e in s05["timeline"])
    assert len(lines(rt, "itsm_incidents.jsonl")) == 1 and lines(rt, "ops_actions.jsonl") == []


# ---------------- CLI ----------------

@pytest.fixture
def cli_env(rt: Runtime, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cli, "load_env", lambda path: None)
    monkeypatch.setattr(cli, "runtime", lambda: rt)
    monkeypatch.setattr(cli, "resolve_models", lambda: {})
    monkeypatch.setattr(cli, "CODE_DIR", tmp_path / "code")
    return tmp_path


def test_eval_scores_failed_cases_zero_and_writes_score_json(cli_env: Path, capsys):
    cases, expected = cli_env / "code" / "tests" / "cases", cli_env / "code" / "tests" / "expected"
    cases.mkdir(parents=True), expected.mkdir(parents=True)
    for name in ("UC3-S01", "UC3-S05"):
        (cases / f"{name}.json").write_text((REPO / "samples" / f"{name}.json").read_text())
        (expected / f"{name}.json").write_text((REPO / "samples" / "expected" / f"{name}.json").read_text())
    (cases / "BAD.json").write_text(json.dumps({"case_id": "BAD", "input": {"alert_id": "ALR-0000"}}))
    (expected / "BAD.json").write_text(json.dumps({"decision": "escalate"}))
    assert cli.main(["eval", "--cases", str(cases)]) == 0
    score = json.loads((cli_env / "code" / "tests" / "score.json").read_text())
    assert score["per_case"] == {"BAD": 0.0, "UC3-S01": 1.0, "UC3-S05": 1.0} and score["score"] == 66.7
    assert score["decision_path"] == {"BAD": "run failed", "UC3-S01": "verified evidence: orchestrator agreed",
                                      "UC3-S05": "IP2 coverage stop"}
    assert score["decision_paths"] == {"IP2 coverage stop": 1, "run failed": 1, "verified evidence": 1}
    assert score["orchestrator_first_try"] == {"agreed": 1, "overruled": 0}
    assert "run failed" in capsys.readouterr().err


def test_cli_exit_codes(cli_env: Path, monkeypatch):
    bad = cli_env / "bad.json"
    bad.write_text("{not json")
    assert cli.main(["run", "--case", str(bad), "--out", str(cli_env / "x.json")]) == 2
    unknown = cli_env / "unknown.json"
    unknown.write_text(json.dumps({"case_id": "X", "input": {"alert_id": "ALR-0000"}}))
    assert cli.main(["run", "--case", str(unknown), "--out", str(cli_env / "x.json")]) == 2
    assert cli.main(["approve", "run-missing", "--action", "approve"]) == 2
    case = cli_env / "s01.json"
    case.write_text(json.dumps(S01))
    assert cli.main(["run", "--case", str(case), "--out", str(cli_env / "s01-out.json"), "--auto-approve"]) == 0
    assert json.loads((cli_env / "s01-out.json").read_text())["approval"]["status"] == "auto_approved"


def test_missing_key_fails_before_any_work(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cli, "load_env", lambda path: None)
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "ORCHESTRATOR_MODEL", "SPECIALIST_MODEL", "FALLBACK_MODEL"):
        monkeypatch.delenv(var, raising=False)
    case = tmp_path / "s01.json"
    case.write_text(json.dumps(S01))
    assert cli.main(["run", "--case", str(case), "--out", str(tmp_path / "o.json")]) == 2
    assert not (tmp_path / "o.json").exists()
