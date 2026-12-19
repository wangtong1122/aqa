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

        # 先证明原始证据能够放行，再逐项改变一个条件，确保阻断确实由这次变化触发。
        assert gate()["decision"] == "ALLOW"
        row = db.get(Result, result.id)
        if change == "case":
            db.get(Case, row.test_case_id).version += 1
        elif change == "assertion":
            # 故意使用非空字符串，防止把字符串的真值当成布尔类型的断言结果。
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


def test_wrong_version_or_build_never_falls_back_to_other_evidence(release):
    client, version, manifest, result = release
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


def archive(client, version):
    params = {"version_id": version.id}
    gate = client.get(PROJECT + "/evolution", params=params).raise_for_status().json()["current_gate"]
    response = client.post(
        PROJECT + "/evolution/release-check",
        json={**params, "manifest_id": gate["manifest_id"], "evidence_hash": gate["evidence_hash"]},
    )
    return gate, response.raise_for_status().json()


def approve(client, decision):
    return client.post(
        PROJECT + f"/decisions/{decision['id']}/sign", json={"approved": True, "comment": "验收通过"}
    )


def test_archive_and_approve_full_release(release):
    client, version, manifest, _ = release
    gate, decision = archive(client, version)
    assert gate["manifest_id"] == decision["manifest_id"] == manifest.id
    assert gate["decision"] == "ALLOW"
    matrix = client.get(f"{PROJECT}/versions/{version.id}/quality").raise_for_status().json()
    assert not matrix["decisions"][0]["approval_issue"]
    assert approve(client, decision).raise_for_status().json()["approved"]
    assert approve(client, decision).status_code == 409


@pytest.mark.parametrize("change", ["latest", "pool", "rerun", "incomplete", "source"])
def test_sign_rechecks_unchanged_full_execution(release, change):
    from aqa.db.tables import RunManifestRow, SourceSnapshotRow

    client, version, manifest, _ = release
    gate, decision = archive(client, version)
    assert gate["manifest_id"] == manifest.id
    with session_scope() as db:
        row = db.get(RunManifestRow, manifest.id)
        if change == "latest":
            create_run_manifest(db, project_id="tqg", version_id=version.id, cases=[], scope_level="partial")
        elif change == "pool":
            row.scope_type = "regression"
        elif change == "rerun":
            _make_run(db, version.id, manifest_id=row.id, build_id=row.build_id)
        elif change == "source":
            db.add(
                SourceSnapshotRow(
                    version_id=version.id,
                    name="web",
                    filename="order.zip",
                    file_count=1,
                    comparison={},
                    created_by="qa",
                )
            )
        else:
            row.status = "partial"
    assert approve(client, decision).status_code == 409

    matrix = client.get(f"{PROJECT}/versions/{version.id}/quality").raise_for_status().json()
    assert matrix["decisions"][0]["approval_issue"]
    body = {"version_id": version.id, "manifest_id": manifest.id, "evidence_hash": gate["evidence_hash"]}
    assert client.post(PROJECT + "/evolution/release-check", json=body).status_code == 409


def test_zip_coverage_requires_matching_version_index(release):
    import json

    from aqa.config import workspace_root
    from aqa.db.tables import SourceSnapshotRow
    from aqa.reports import collect_layered_coverage

    _, version, _, _ = release
    root = workspace_root() / "context_cache" / "tqg" / "code_map"
    for directory in ("_latest", version.id):
        folder = root / directory
        folder.mkdir(parents=True)
        (folder / "backend_apis.json").write_text(json.dumps([{"method": "GET", "path": "/" + directory}]))
    with session_scope() as db:
        db.add(
            SourceSnapshotRow(
                version_id=version.id,
                name="web",
                filename="app.zip",
                created_by="qa",
                file_count=1,
                comparison={"content_hash": "current"},
            )
        )
        db.flush()
        for stamp in ("older", "current"):
            (folder / "meta.json").write_text(json.dumps({"repos": [{"cache_key": "snapshot_" + stamp}]}))
            report = collect_layered_coverage(db, "tqg", version.id)
            assert report["code_map_loaded"] == (stamp == "current")
            assert report["api"]["total"] == int(stamp == "current")
