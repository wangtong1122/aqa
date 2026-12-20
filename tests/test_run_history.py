"""执行记录应按项目、版本和用例隔离，两个详情入口共用同一条结果。"""

from aqa.db.session import session_scope
from aqa.db.tables import TestResultRow as Result
from tests.test_trustworthy_quality_gates import _make_case, _make_run, _make_version, _setup_env


def test_case_history_and_project_runs(tmp_path, monkeypatch):
    client, headers = _setup_env(tmp_path, monkeypatch)
    client.headers.update(headers)
    base = "/api/v1/projects/tqg"
    with session_scope() as db:
        version = _make_version(db)
        other = _make_version(db, "v2")
        baseline = _make_version(db, "all", is_baseline=True)
        case = _make_case(db, version.id, "A", "满减")
        sibling = _make_case(db, version.id, "B", "其他")
        run = _make_run(db, version.id)
        run.scope = {"exec_run_id": "RUN-1"}
        run.artifacts_meta = {"videos": [{"rel_path": "videos/other.webm"}]}
        db.add_all(
            [
                Result(
                    run_id=run.id,
                    test_case_id=case.id,
                    test_case_code=case.code,
                    outcome="failed",
                    evidence=[
                        "evidence/a/shot.png",
                        "/tmp/runs/RUN-1/videos/a.webm",
                        "run:RETRY/videos/retry.webm",
                        "evidence/../bad.png",
                    ],
                    diagnosis_reasoning="边界错误",
                    error_message="日志",
                ),
                Result(
                    run_id=run.id, test_case_id=sibling.id, outcome="passed", evidence=["videos/other.webm"]
                ),
            ]
        )
        for _ in range(7):
            _make_run(db, other.id)

    history = client.get(f"{base}/versions/{baseline.id}/test-cases/{case.id}/runs").json()
    assert history["total"] == len(history["items"]) == 1
    result = history["items"][0]["result"]
    assert result["test_case_title"] == "满减"
    assert result["artifacts"] == [
        {"source": "RUN-1", "path": "evidence/a/shot.png"},
        {"source": "RUN-1", "path": "videos/a.webm"},
    ]
    batch = client.get(f"{base}/versions/{version.id}/runs/{run.id}").json()
    assert len(batch["results"]) == 2
    assert result == next(r for r in batch["results"] if r["test_case_id"] == case.id)
    assert client.get(f"{base}/versions/{other.id}/test-cases/{case.id}/runs").status_code == 404

    page = client.get(f"{base}/run-history?page_size=5&page=2").json()
    assert page["total"] == 8
    assert len(page["items"]) == 3
    filtered = client.get(f"{base}/run-history?version_id={version.id}").json()
    assert filtered["total"] == 1
    assert filtered["items"][0]["id"] == run.id
    assert "artifacts_meta" not in filtered["items"][0]
    assert client.get(f"{base}/run-history?page_size=101").status_code == 422

    # 基线回归也会执行子版本中的用例，在子版本下仍应能找到对应结果。
    with session_scope() as db:
        regression = _make_run(db, baseline.id, kind="regression")
        db.add(Result(run_id=regression.id, test_case_id=case.id, outcome="error"))
    url = f"{base}/versions/{version.id}/test-cases/{case.id}/runs?page_size=1"
    latest = client.get(url).json()
    assert latest["total"] == 2
    assert latest["items"][0]["kind"] == "regression"
    assert latest["items"][0]["result"]["outcome"] == "error"
    assert client.get(url + "&page=2").json()["items"][0]["result"] == result
