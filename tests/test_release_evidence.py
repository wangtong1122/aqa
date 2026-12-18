"""从执行证据到人工签核的端到端检查。"""

import pytest

from aqa.db.session import session_scope
from aqa.db.tables import TestCaseRow as Case
from aqa.db.tables import TestResultRow as Result
from aqa.quality_gates import create_run_manifest, finalize_manifest
from aqa.reports import collect_version_stats
from tests.test_trustworthy_quality_gates import (
    _make_case,
    _make_run,
    _make_script,
    _make_version,
    _setup_env,
)

PROJECT = "/api/v1/projects/tqg"


@pytest.fixture
def release(tmp_path, monkeypatch):
    client, headers = _setup_env(tmp_path, monkeypatch)
    client.headers.update(headers)
    with session_scope() as db:
        version = _make_version(db)
        tc = _make_case(db, version.id, "A", "优惠金额")
        script = _make_script(db, tc)
        manifest, (item,) = create_run_manifest(
            db,
            project_id="tqg",
            version_id=version.id,
            cases=[tc],
            build_id="build-2",
        )
        run = _make_run(db, version.id, manifest_id=manifest.id, build_id="build-2")
        result = Result(
            run_id=run.id,
            manifest_item_id=item.id,
            test_case_id=tc.id,
            test_case_version=tc.version,
            script_hash=script.script_hash,
            locked_hash=tc.locked_hash,
            outcome="passed",
            expectation_results=[{"id": "E1", "passed": True}],
        )
        db.add(result)
        item.execution_status = "passed"
        db.flush()
        finalize_manifest(db, manifest)
    return client, version, manifest, result


@pytest.mark.parametrize("change", ["case", "assertion", "outcome", "script", "new_p0"])
def test_full_manifest_needs_current_proof(release, change):
    _, version, manifest, result = release
    with session_scope() as db:

        def gate():
            db.flush()
            return collect_version_stats(db, "tqg", version.id, manifest_id=manifest.id)["gate"]

        assert gate()["decision"] == "ALLOW"
        row = db.get(Result, result.id)
        if change == "case":
            db.get(Case, row.test_case_id).version += 1
        elif change == "assertion":
            row.expectation_results = [{"id": "E1", "passed": "false"}]
        elif change == "outcome":
            row.outcome = "unknown"
        elif change == "script":
            row.script_hash = "other"
        else:
            _make_case(db, version.id, "B", "新增必测项")
        assert gate()["decision"] == "BLOCK"


@pytest.mark.parametrize("outcome,expected", [("error", "UNASSESSED"), ("failed", "WARN")])
def test_non_regression_failure_is_never_green(release, outcome, expected):
    _, version, _, result = release
    with session_scope() as db:
        row = db.get(Result, result.id)
        db.get(Case, row.test_case_id).priority = "P1"
        row.outcome = outcome
        db.flush()
        assert collect_version_stats(db, "tqg", version.id)["gate"]["decision"] == expected


def test_wrong_version_or_build_never_falls_back_to_other_evidence(release, monkeypatch):
    client, version, manifest, result = release
    monkeypatch.setenv("AQA_QUEUE", "mysql")
    with session_scope() as db:
        other = _make_version(db, "v2")
    base = f"{PROJECT}/versions/{other.id}"
    wrong = {"manifest_id": manifest.id}
    assert client.get(base + "/coverage", params=wrong).status_code == 404
    assert client.get(PROJECT + "/cockpit", params={"version_id": "absent"}).status_code == 404
    assert client.get(PROJECT + "/cockpit", params={**wrong, "version_id": other.id}).status_code == 404
    assert client.post(base + "/reports/generate?background=true", json=wrong).status_code == 404
    assert client.post(base + "/runs", json={"case_ids": [result.test_case_id]}).status_code == 422
    path = PROJECT + "/evolution/release-check"
    assert client.post(path, json={**wrong, "version_id": other.id}).status_code == 404
    for key in ("build_id", "environment"):
        body = {**wrong, "version_id": version.id, key: "wrong"}
        assert client.post(path, json=body).status_code == 409
    assert (
        client.post(f"{PROJECT}/versions/{version.id}/runs", json={**wrong, "build_id": "wrong"}).status_code
        == 409
    )
