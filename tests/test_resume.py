from types import SimpleNamespace

import pytest

from aqa.api.routers import projects
from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow, ProjectRow
from aqa.workflows import autopilot
from aqa.workflows.checkpoints import inputs_digest

pytest_plugins = ["tests.test_release_evidence"]


@pytest.fixture
def previous(release, monkeypatch):
    client, version, manifest, result = release

    async def dispatch(task_id):
        pass

    monkeypatch.setattr(projects, "dispatch_task", dispatch)
    monkeypatch.setattr(autopilot, "load_models", lambda: SimpleNamespace(model_for=lambda *args: "mock"))
    with session_scope() as db:
        row = AgentTaskRow(
            project_id="tqg",
            version_id=version.id,
            status="failed",
            workflow="full_auto",
            payload={"input_digest": inputs_digest(db, "tqg", version.id), "build_id": manifest.build_id},
            result={
                "manifest_id": manifest.id,
                "run_id": result.run_id,
                "stages": [
                    {"key": key, "label": label, "status": "completed" if i < 6 else "failed", "metrics": {}}
                    for i, (key, label) in enumerate(autopilot._AUTOPILOT_STAGE_DEFS)
                ],
            },
        )
        db.add(row)
        db.flush()
    return client, f"/api/v1/projects/tqg/autopilot/{row.id}/resume", row


@pytest.mark.asyncio
async def test_report_only_resume(previous):
    api, url, old = previous
    assert api.post(url, json={"from_stage": 6}).status_code == 409
    res = api.post(url, json={"from_stage": 7, "report_only": True})
    res.raise_for_status()
    tid = res.json()["task_id"]
    assert api.post(url, json={"from_stage": 7, "report_only": True}).status_code == 409
    with session_scope() as db:
        task = db.get(AgentTaskRow, tid)
    await autopilot.run_full_auto_pipeline(tid, "tqg", task.version_id, task.payload, None)
    with session_scope() as db:
        new = db.get(AgentTaskRow, tid)
        assert new.status == "completed", new.error
        assert new.result["report_id"] and not new.result["child_task_ids"]
        assert new.result["run_id"] == old.result["run_id"]
        assert new.result["manifest_id"] == old.result["manifest_id"]
        assert all(s["reused_from"] == old.id for s in new.result["stages"][:6])
        assert db.get(AgentTaskRow, old.id).result == old.result


def test_cannot_skip_failures_or_stale_input(previous):
    api, url, old = previous
    with session_scope() as db:
        parent = db.get(AgentTaskRow, old.id)
        stages = parent.result["stages"].copy()
        stages[3] = {**stages[3], "status": "failed"}
        parent.result = {**parent.result, "stages": stages}
    assert api.post(url, json={"from_stage": 5, "confirm_effects": True}).status_code == 409
    with session_scope() as db:
        db.get(ProjectRow, "tqg").description = "changed"
    assert api.post(url, json={"from_stage": 4, "confirm_effects": True}).status_code == 409
    assert api.post(url, json={"from_stage": 1, "confirm_effects": True}).status_code == 200
