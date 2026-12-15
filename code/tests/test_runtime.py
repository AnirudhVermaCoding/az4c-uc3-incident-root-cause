from __future__ import annotations

import copy
import json
import threading
from pathlib import Path

import pytest

from app import dashboard
from app.runtime import IncidentRuntime
from offline_doubles import ExplicitOfflineModel


ROOT = Path(__file__).resolve().parents[2]


def _case(case_id: str) -> dict:
    return json.loads(
        (ROOT / "samples" / f"{case_id}.json").read_text(encoding="utf-8")
    )


def _runtime(tmp_path: Path, model: ExplicitOfflineModel) -> IncidentRuntime:
    return IncidentRuntime(
        ROOT,
        model=model,
        out_dir=tmp_path / "workflow",
        mock_dir=tmp_path / "mock_system",
    )


def test_auto_approval_finalizes_proposal_and_preserves_human_gate_field(
    tmp_path: Path,
) -> None:
    model = ExplicitOfflineModel()
    runtime = _runtime(tmp_path, model)
    result_path = tmp_path / "results" / "UC3-S01.json"
    try:
        result = runtime.start(_case("UC3-S01"), result_path, auto_approve=True)
        assert result["status"] == "auto_approved"
        assert result["decision"] == "rollback"
        assert result["needs_human"] is True
        assert result["approval_status"] == "auto_approved"
        assert json.loads(result_path.read_text(encoding="utf-8"))["decision"] == "rollback"
        assert len(list((tmp_path / "mock_system").glob("*.jsonl"))) == 2
    finally:
        runtime.close()


def test_no_human_case_finalizes_without_approval(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, ExplicitOfflineModel())
    result_path = tmp_path / "results" / "UC3-S03.json"
    try:
        result = runtime.start(_case("UC3-S03"), result_path, auto_approve=False)
        assert result["status"] == "not_required"
        assert result["needs_human"] is False
        assert result["approval_status"] == "not_required"
        assert result_path.is_file()
    finally:
        runtime.close()


def test_pending_s04_resumes_in_fresh_runtime_without_model_calls_and_replay_is_idempotent(
    tmp_path: Path,
) -> None:
    model = ExplicitOfflineModel()
    first = _runtime(tmp_path, model)
    result_path = tmp_path / "results" / "UC3-S04.json"
    try:
        pending = first.start(_case("UC3-S04"), result_path, auto_approve=False)
        assert pending["status"] == "pending"
        assert pending["proposal"]["needs_human"] is True
        assert not result_path.exists()
        assert not list((tmp_path / "mock_system").glob("*.jsonl"))
        calls_before_resume = len(model.calls)
    finally:
        first.close()

    resumed = _runtime(tmp_path, model)
    try:
        result = resumed.approve(
            pending["run_id"],
            "approve",
        )
        assert len(model.calls) == calls_before_resume
        assert result["status"] == "approved"
        assert result["needs_human"] is True
        assert result_path.is_file()
        assert json.loads(result_path.read_text(encoding="utf-8"))["approval_status"] == "approved"
        mock_files = sorted((tmp_path / "mock_system").glob("*.jsonl"))
        before = {path.name: path.read_text(encoding="utf-8") for path in mock_files}
        resumed._replay_outbox()
        resumed._replay_outbox()
        assert {path.name: path.read_text(encoding="utf-8") for path in mock_files} == before
    finally:
        resumed.close()


def test_approve_rejects_noncanonical_run_id_before_creating_lock(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path, ExplicitOfflineModel())
    try:
        with pytest.raises(ValueError, match="canonical UUID"):
            runtime.approve("../invalid", "approve")
        assert not (runtime.out_dir / "invalid.resume.lock").exists()
    finally:
        runtime.close()


def test_rejection_creates_no_result_or_mock_events(tmp_path: Path) -> None:
    model = ExplicitOfflineModel()
    first = _runtime(tmp_path, model)
    result_path = tmp_path / "results" / "rejected.json"
    try:
        pending = first.start(_case("UC3-S04"), result_path, auto_approve=False)
    finally:
        first.close()

    resumed = _runtime(tmp_path, model)
    try:
        result = resumed.approve(
            pending["run_id"],
            "reject",
            expected_hash=pending["proposal_hash"],
        )
        assert result == {"run_id": pending["run_id"], "status": "rejected"}
        assert not result_path.exists()
        assert not list((tmp_path / "mock_system").glob("*.jsonl"))
    finally:
        resumed.close()


def test_stale_and_concurrent_approvals_cannot_resume_same_revision(
    tmp_path: Path,
) -> None:
    model = ExplicitOfflineModel()
    setup = _runtime(tmp_path, model)
    result_path = tmp_path / "results" / "concurrent.json"
    try:
        pending = setup.start(_case("UC3-S04"), result_path, auto_approve=False)
    finally:
        setup.close()

    stale = _runtime(tmp_path, model)
    try:
        with pytest.raises(ValueError, match="Stale"):
            stale.approve(
                pending["run_id"], "approve", expected_hash="stale-revision"
            )
    finally:
        stale.close()

    runtimes = [_runtime(tmp_path, model), _runtime(tmp_path, model)]
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def resume(runtime: IncidentRuntime) -> None:
        barrier.wait()
        try:
            runtime.approve(
                pending["run_id"],
                "approve",
                expected_hash=pending["proposal_hash"],
            )
            outcomes.append("approved")
        except ValueError:
            outcomes.append("rejected")

    threads = [
        threading.Thread(target=resume, args=(runtime,)) for runtime in runtimes
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        assert all(not thread.is_alive() for thread in threads)
        assert sorted(outcomes) == ["approved", "rejected"]
        assert result_path.is_file()
        assert all(
            len(path.read_text(encoding="utf-8").splitlines()) == 1
            for path in (tmp_path / "mock_system").glob("*.jsonl")
        )
    finally:
        for runtime in runtimes:
            runtime.close()


def test_dashboard_change_refreshes_revision_before_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = ExplicitOfflineModel()
    runtime = _runtime(tmp_path, model)
    result_path = tmp_path / "results" / "dashboard-change.json"
    try:
        pending = runtime.start(_case("UC3-S04"), result_path, auto_approve=False)
        assert pending["status"] == "pending"
        assert not result_path.exists()
        assert not list((tmp_path / "mock_system").glob("*.jsonl"))

        original = pending["proposal"]
        required_resource = {
            "restart": "memory",
            "scale_up": "load",
        }.get(original["decision"])
        removable = next(
            (
                item
                for item in original["timeline"]
                if item.get("type") != "alert"
                and item.get("ref") != original.get("root_cause_ref")
                and item.get("type") != required_resource
            ),
            None,
        )
        changed = copy.deepcopy(original)
        if removable is not None:
            changed["timeline"].remove(removable)
        else:
            changed["timeline"].append(copy.deepcopy(changed["timeline"][-1]))
    finally:
        runtime.close()

    monkeypatch.setattr(
        dashboard,
        "IncidentRuntime",
        lambda _: _runtime(tmp_path, model),
    )
    client = dashboard.create_app(ROOT).test_client()
    response = client.post(
        f"/api/runs/{pending['run_id']}/decision",
        json={
            "action": "change",
            "change": changed,
            "proposal_hash": pending["proposal_hash"],
        },
    )
    assert response.status_code == 200
    revision = response.get_json()
    assert revision["status"] == "pending"
    assert revision["proposal"] == changed
    assert revision["proposal_hash"] != pending["proposal_hash"]
    assert not result_path.exists()
    assert not list((tmp_path / "mock_system").glob("*.jsonl"))

    stale = client.post(
        f"/api/runs/{pending['run_id']}/decision",
        json={"action": "approve", "proposal_hash": pending["proposal_hash"]},
    )
    assert stale.status_code == 409
    assert not result_path.exists()
    assert not list((tmp_path / "mock_system").glob("*.jsonl"))

    approved = client.post(
        f"/api/runs/{pending['run_id']}/decision",
        json={"action": "approve", "proposal_hash": revision["proposal_hash"]},
    )
    assert approved.status_code == 200
    assert approved.get_json()["status"] == "approved"
    assert result_path.is_file()
    mock_files = list((tmp_path / "mock_system").glob("*.jsonl"))
    assert len(mock_files) == 2
    assert all(
        len(path.read_text(encoding="utf-8").splitlines()) == 1
        for path in mock_files
    )


def test_existing_and_protected_output_paths_are_rejected(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, ExplicitOfflineModel())
    existing = tmp_path / "existing.json"
    existing.write_text("starter input", encoding="utf-8")
    try:
        with pytest.raises(FileExistsError, match="overwrite"):
            runtime.start(_case("UC3-S03"), existing, auto_approve=True)
        with pytest.raises(ValueError, match="reserved for runtime state"):
            runtime.start(
                _case("UC3-S03"),
                ROOT / "code" / "out" / "workflow.sqlite",
                auto_approve=True,
            )
        for protected in (
            runtime.db_path,
            runtime.db_path.with_name("workflow.sqlite-wal"),
            runtime.db_path.with_name("workflow.sqlite-shm"),
            runtime.db_path.with_name("workflow.sqlite-journal"),
            runtime.out_dir / "outbox-replay.lock",
            runtime.out_dir / "runs" / "example.json",
            ROOT / "code" / "out" / "workflow.sqlite-wal",
            ROOT / "code" / "out" / "workflow.sqlite-shm",
            ROOT / "code" / "out" / "workflow.sqlite-journal",
            ROOT / "code" / "out" / "outbox-replay.lock",
            ROOT / "code" / "out" / "runs" / "example.json",
        ):
            with pytest.raises(ValueError, match="reserved for runtime state"):
                runtime._validate_output_path(protected)
        assert runtime._validate_output_path(
            ROOT / "code" / "out" / "UC3-S01.json"
        ) == (ROOT / "code" / "out" / "UC3-S01.json").resolve()
    finally:
        runtime.close()
