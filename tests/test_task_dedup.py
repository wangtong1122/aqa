"""真实 API 提交、队列记录和并发防重。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import select

from aqa.db.session import session_scope
from aqa.db.tables import AgentTaskRow, OutboxRow, RunManifestRow
from aqa.db.tables import TestRunRow as Run
from tests.test_trustworthy_quality_gates import (
    _make_case,
    _make_req,
    _make_script,
    _make_version,
    _setup_env,
)

PROJECT = "/api/v1/projects/tqg"


def test_script_generation_overlap_across_views_and_terminal_states(tmp_path, monkeypatch):
    client, headers = _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        baseline = _make_version(db, "基线", is_baseline=True).id
        vid = _make_version(db).id
        a, b, c = [_make_case(db, vid, code, code, baseline_regression=True).id for code in "ABC"]

    def generate(version, ids):
        kind = "regression_api" if version == baseline else "executable"
        return client.post(
            f"{PROJECT}/versions/{version}/scripts/generate",
            headers=headers,
            json={"case_ids": ids, "kind": kind},
        )

    def busy():
        return client.get(f"{PROJECT}/scripts/generating", headers=headers).json()

    first = generate(vid, [a, a, b]).json()["task_id"]
    assert busy() == sorted([a, b])
    with session_scope() as db:
        task = db.get(AgentTaskRow, first)
        assert task.payload["case_ids"] == [a, b]
        task.status = "running"
    for version in [vid, baseline]:
        response = generate(version, [c, b])
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["task_id"] == first and detail["status"] == "running"
    assert generate(baseline, [c]).status_code == 200
    with session_scope() as db:
        assert len(db.scalars(select(OutboxRow)).all()) == 2
    for status in ("completed", "cancelled", "failed"):
        with session_scope() as db:
            db.get(AgentTaskRow, first).status = status
        assert busy() == [c]
        first = generate(baseline, [b]).json()["task_id"]
        assert generate(vid, [b]).status_code == 409


def test_concurrent_generation_enqueues_once(tmp_path, monkeypatch):
    client, headers = _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        vid = _make_version(db).id
        cid = _make_case(db, vid, "A", "并发提交").id
    start = Barrier(4)

    def submit(_):
        start.wait(timeout=10)
        return client.post(
            f"{PROJECT}/versions/{vid}/scripts/generate", headers=headers, json={"case_ids": [cid]}
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(submit, range(4)))
    assert sorted(r.status_code for r in results) == [200, 409, 409, 409]
    with session_scope() as db:
        tid = db.scalars(select(AgentTaskRow.id)).one()
        assert db.scalars(select(OutboxRow.task_id)).one() == tid
    assert all(r.json()["detail"]["task_id"] == tid for r in results if r.status_code == 409)


def test_review_design_and_execution_respect_scope(tmp_path, monkeypatch):
    client, headers = _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        vid = _make_version(db).id
        req = _make_req(db, vid, "REQ-01", "结算")
        a = _make_case(db, vid, "A", "支付", requirement_id=req.id)
        b = _make_case(db, vid, "B", "搜索")
        _make_script(db, a)
        _make_script(db, b)

    def post(path, **payload):
        return client.post(f"{PROJECT}/versions/{vid}/{path}", headers=headers, json=payload)

    assert post("test-cases/generate", custom_prompt="支付").status_code == 200
    assert post("test-cases/generate", custom_prompt="支付").status_code == 409
    assert post("test-cases/generate", custom_prompt="支付", case_design_concurrency=4).status_code == 409
    assert post("test-cases/generate", custom_prompt="搜索", case_design_concurrency=5).status_code == 422
    assert post("test-cases/generate", custom_prompt="搜索").status_code == 200
    assert post("test-cases/review", requirement_id=req.id).status_code == 200
    assert post("test-cases/review", case_ids=[a.id]).status_code == 409
    assert post("test-cases/review", case_ids=[b.id]).status_code == 200
    assert post("runs", case_ids=[a.id]).status_code == 200
    assert post("runs", requirement_ids=[req.id]).status_code == 409
    assert post("runs", case_ids=[b.id, a.id]).status_code == 409
    with session_scope() as db:
        assert db.scalars(select(Run.manifest_id)).one() == db.scalars(select(RunManifestRow.id)).one()
    assert post("runs", case_ids=[b.id]).status_code == 200
    assert post("runs", case_ids=[a.id], environment="staging").status_code == 200
    assert post("runs", case_ids=[a.id], build_id="new").status_code == 200


def test_identical_requests_reuse_no_sessions_and_allow_distinct_scopes(tmp_path, monkeypatch):
    client, headers = _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        vid = _make_version(db).id
        _make_case(db, vid, "A", "待审", status="in_review")
        approved = _make_case(db, vid, "B", "已生效")
    version = f"{PROJECT}/versions/{vid}"
    for path, payload in (
        (f"{version}/explorations", {"title": "登录", "charter": "检查登录流程"}),
        (f"{version}/reports/generate?background=true", {"title": "发布报告"}),
        (f"{PROJECT}/knowledge/cold-start", {"version_id": vid}),
        (f"{version}/test-cases/review", {}),
    ):
        first = client.post(path, headers=headers, json=payload)
        assert first.status_code == 200, first.text
        duplicate = client.post(path, headers=headers, json=payload)
        assert (
            duplicate.status_code == 409 and duplicate.json()["detail"]["task_id"] == first.json()["task_id"]
        )
    # 默认评审只覆盖待审用例，仍可对另一条已生效用例单独发起评审。
    assert (
        client.post(
            f"{version}/test-cases/review", headers=headers, json={"case_ids": [approved.id]}
        ).status_code
        == 200
    )
    with session_scope() as db:
        from aqa.db.tables import ExplorationSessionRow

        assert len(db.scalars(select(ExplorationSessionRow.id)).all()) == 1
        assert len(db.scalars(select(OutboxRow)).all()) == 5
