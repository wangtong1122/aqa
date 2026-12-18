"""AQA-06 分层覆盖率与 AQA-07 缺陷修复验证闭环回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aqa.api.app import create_app
from aqa.config import workspace_root
from aqa.context.hub import build_coverage_ledger
from aqa.db.session import init_db, reset_engine, session_scope, storage_root
from aqa.db.tables import (
    DefectObservationRow,
    DefectRow,
    DefectVerificationRow,
    ExplorationSessionRow,
    ProjectRow,
    RequirementRow,
    TestCaseRow,
    TestResultRow,
    TestRunRow,
    TestScriptRow,
    VersionRow,
)
from aqa.quality_gates import compute_script_hash, effective_expected_hash
from aqa.reports import collect_layered_coverage, render_version_report
from aqa.workflows.defects import finalize_defect_verification, start_defect_verification
from tests.helpers import seed_demo_projects


def _boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, dict[str, str]]:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'tier1.db'}")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    monkeypatch.setenv("AQA_WEBHOOK_TOKEN", "test-hook-secret")
    reset_engine()
    init_db()
    with session_scope() as db:
        seed_demo_projects(db)
    client = TestClient(create_app())
    tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()["access_token"]
    return client, {"Authorization": f"Bearer {tok}"}


def _make_case(
    db,
    *,
    project_id: str,
    version_id: str,
    code: str,
    title: str,
    requirement_id: str | None = None,
    module: str = "order",
    status: str = "approved",
    in_regression: bool = False,
    api_endpoints: list[str] | None = None,
    version: int = 1,
) -> TestCaseRow:
    exps = [{"id": "E1", "check": "status", "text": "返回 200"}]
    tc = TestCaseRow(
        project_id=project_id,
        version_id=version_id,
        requirement_id=requirement_id,
        code=code,
        title=title,
        module=module,
        dimension="functional",
        priority="P0",
        kinds=["api"],
        surfaces=["api"],
        actor="user",
        actors=["user"],
        steps=["调用接口"],
        expectations=exps,
        trace={"api_endpoints": api_endpoints or []},
        status=status,
        in_regression=in_regression,
        version=version,
    )
    tc.locked_hash = effective_expected_hash(tc)
    db.add(tc)
    db.flush()
    return tc


def _attach_script(db, tc: TestCaseRow, *, stale: bool = False, verification_status: str = "passed") -> TestScriptRow:
    src = f"TEST_POINT_ID = {tc.code!r}\ndef test_ok():\n    assert True\n"
    sc = TestScriptRow(
        test_case_id=tc.id,
        version=1,
        test_case_version=(tc.version - 1) if stale else tc.version,
        kind="executable",
        filename=f"test_{tc.code.lower().replace('-', '_')}.py",
        source_code=src,
        expected_hash="stale-hash" if stale else effective_expected_hash(tc),
        script_hash=compute_script_hash(src),
        verification_status=verification_status,
    )
    db.add(sc)
    db.flush()
    return sc


def test_layered_coverage_4_tiers_and_unbounded_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AQA-06: 单列设计提及 / 真实访问 / 断言命中 / 断言通过，排除过期结果，无需求时标注范围未知。"""
    client, headers = _boot(tmp_path, monkeypatch)
    with session_scope() as db:
        p = ProjectRow(id="covproj", code="COV", name="覆盖率测试")
        db.add(p)
        v1 = VersionRow(project_id="covproj", name="v1.0", status="active", is_baseline=False)
        v2 = VersionRow(project_id="covproj", name="v2.0", status="active", is_baseline=False)
        db.add_all([v1, v2])
        db.flush()
        v1_id, v2_id = v1.id, v2.id

        # 写入缓存的 code_map（4 个接口）
        cm_dir = workspace_root() / "context_cache" / "covproj" / "code_map" / "_latest"
        cm_dir.mkdir(parents=True, exist_ok=True)
        (cm_dir / "backend_apis.json").write_text(
            json.dumps(
                [
                    {"method": "GET", "path": "/api/orders/{id}"},
                    {"method": "POST", "path": "/api/orders"},
                    {"method": "DELETE", "path": "/api/orders/{id}"},
                    {"method": "GET", "path": "/api/reports"},
                ]
            ),
            encoding="utf-8",
        )

        # v1 用例：设计提及 GET /api/orders/{id}, POST /api/orders, DELETE /api/orders/{id}
        c_pass = _make_case(db, project_id="covproj", version_id=v1_id, code="TP-COV-0001", title="查询订单", api_endpoints=["GET /api/orders/{id}"])
        c_fail = _make_case(db, project_id="covproj", version_id=v1_id, code="TP-COV-0002", title="创建订单", api_endpoints=["POST /api/orders"])
        c_stale = _make_case(db, project_id="covproj", version_id=v1_id, code="TP-COV-0003", title="删除订单", api_endpoints=["DELETE /api/orders/{id}"], version=2)
        # v2 用例不应混入 v1
        _make_case(db, project_id="covproj", version_id=v2_id, code="TP-COV-0004", title="跨版本报表", api_endpoints=["GET /api/reports"])

        run = TestRunRow(
            project_id="covproj",
            version_id=v1_id,
            build_id="b1",
            kind="requirement",
            scope={"exec_run_id": "RUN-COV-1"},
            status="completed",
        )
        db.add(run)
        db.flush()

        # 运行期 http.jsonl 只访问了 GET /api/orders/123
        hlog = workspace_root() / "covproj" / "runs" / "RUN-COV-1" / "evidence" / "http.jsonl"
        hlog.parent.mkdir(parents=True, exist_ok=True)
        hlog.write_text(
            json.dumps({"method": "GET", "url": "http://127.0.0.1/api/orders/999?x=1", "status": 200}) + "\n",
            encoding="utf-8",
        )
        # 探索会话访问了 POST /api/orders
        exp = ExplorationSessionRow(
            project_id="covproj",
            version_id=v1_id,
            title="探索",
            charter="check",
            pages_visited=["http://127.0.0.1/orders"],
            status="completed",
        )
        db.add(exp)
        db.flush()
        exp_hlog = storage_root() / "covproj" / v1_id / "explorations" / exp.id / "http.jsonl"
        exp_hlog.parent.mkdir(parents=True, exist_ok=True)
        exp_hlog.write_text(json.dumps({"method": "POST", "url": "/api/orders", "status": 500}) + "\n", encoding="utf-8")

        # 结果：c_pass 有效通过；c_fail 有效失败；c_stale 属于旧版本 v1（当前 v2）应被排除
        db.add_all(
            [
                TestResultRow(
                    run_id=run.id,
                    test_case_id=c_pass.id,
                    test_case_code=c_pass.code,
                    test_case_version=1,
                    locked_hash=c_pass.locked_hash,
                    outcome="passed",
                    is_valid_for_gate=True,
                    expectation_results=[{"id": "E1", "passed": True}],
                    evidence=["run:RUN-COV-1"],
                ),
                TestResultRow(
                    run_id=run.id,
                    test_case_id=c_fail.id,
                    test_case_code=c_fail.code,
                    test_case_version=1,
                    locked_hash=c_fail.locked_hash,
                    outcome="failed",
                    is_valid_for_gate=True,
                    expectation_results=[{"id": "E1", "passed": False}],
                ),
                TestResultRow(
                    run_id=run.id,
                    test_case_id=c_stale.id,
                    test_case_code=c_stale.code,
                    test_case_version=1,
                    locked_hash="old",
                    outcome="passed",
                    is_valid_for_gate=True,
                    expectation_results=[{"id": "E1", "passed": True}],
                ),
            ]
        )

    # API 校验
    resp = client.get(f"/api/v1/projects/covproj/versions/{v1_id}/coverage", headers=headers)
    assert resp.status_code == 200
    cov = resp.json()
    assert cov["is_unbounded_scope"] is True
    assert cov["unknown_scope_note"]
    assert cov["api"]["total"] == 4
    assert cov["api"]["design_mentioned"] == 3
    assert cov["api"]["runtime_visited"] == 2
    assert cov["api"]["assertion_hit"] == 2
    assert cov["api"]["assertion_passed"] == 1

    # 单独指定构建后，未绑定该构建的探索不能算作本次执行流量。
    with session_scope() as db:
        scoped = collect_layered_coverage(db, "covproj", v1_id, build_id="b1")
        assert scoped["api"]["runtime_visited"] == 1

    # 默认报告包含 4 层覆盖率表格与无需求提示
    with session_scope() as db:
        proj = db.get(ProjectRow, "covproj")
        ver = db.get(VersionRow, v1_id)
        md, _, _ = render_version_report(db, proj, ver)
        assert "接口分层覆盖率" in md
        assert "范围边界提示" in md
        assert "设计提及" in md and "断言通过" in md

    # 上传需求后 is_unbounded_scope 变为 False
    with session_scope() as db:
        db.add(RequirementRow(project_id="covproj", version_id=v1_id, code="REQ-1", title="订单需求", status="active"))
    with session_scope() as db:
        cov2 = collect_layered_coverage(db, "covproj", v1_id)
        assert cov2["is_unbounded_scope"] is False

    # 单元测试 build_coverage_ledger 向下兼容
    ledger = build_coverage_ledger(
        [{"method": "GET", "path": "/api/a"}],
        [],
        [],
        [{"title": "t", "steps": [], "trace": {"api_endpoints": ["GET /api/a"]}}],
        runtime_hits={("GET", "/api/a")},
        asserted_hits=set(),
        passed_hits=set(),
    )
    assert ledger["api_coverage_pct"] == 100.0
    assert ledger["layered_api_coverage"]["runtime_visited"] == 1
    assert ledger["layered_api_coverage"]["assertion_passed"] == 0


def test_fix_verification_loop_blocked_reopen_healed_pass_and_manual_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AQA-07: 缺脚本阻塞不关单、失败自动重开、自愈阻塞不关单、通过自动关单入回归、手动例外关闭必填原因。"""
    client, headers = _boot(tmp_path, monkeypatch)
    # 屏蔽真实后台执行
    monkeypatch.setattr("aqa.api.routers.runs_defects.dispatch_task", lambda *_a, **_k: _noop())
    monkeypatch.setattr("aqa.api.routers.cockpit_evolution.dispatch_task", lambda *_a, **_k: _noop())

    with session_scope() as db:
        p = ProjectRow(id="fvproj", code="FV", name="复测项目")
        db.add(p)
        v = VersionRow(project_id="fvproj", name="v1.0", status="active", is_baseline=False)
        db.add(v)
        db.flush()
        vid = v.id

        req = RequirementRow(project_id="fvproj", version_id=vid, code="REQ-1", title="核心", status="active")
        db.add(req)
        db.flush()

        tc_main = _make_case(db, project_id="fvproj", version_id=vid, requirement_id=req.id, code="TP-FV-0001", title="主用例")
        tc_reg = _make_case(db, project_id="fvproj", version_id=vid, requirement_id=req.id, code="TP-FV-0002", title="回归用例", in_regression=True)
        _attach_script(db, tc_reg)

        d = DefectRow(
            code="DEF-0001",
            project_id="fvproj",
            version_id=vid,
            requirement_id=req.id,
            test_case_id=tc_main.id,
            title="金额计算偏差",
            severity="major",
            defect_type="数据不一致",
            status="open",
            build_id="build-old",
        )
        db.add(d)
        db.flush()
        did, main_id, reg_id = d.id, tc_main.id, tc_reg.id

    # 1. 手动关闭未复测缺陷且无关闭原因 -> 400
    r_bad = client.patch(
        f"/api/v1/projects/fvproj/versions/{vid}/defects/{did}",
        headers=headers,
        json={"status": "closed"},
    )
    assert r_bad.status_code == 400

    # 2. 主用例无脚本 -> verify-fix 返回 blocked，不关单
    r_blk = client.post(
        f"/api/v1/projects/fvproj/versions/{vid}/defects/{did}/verify-fix",
        headers=headers,
        json={"fix_build_id": "build-fix-1"},
    )
    assert r_blk.status_code == 200
    assert r_blk.json()["status"] == "blocked"
    assert r_blk.json()["defect"]["status"] == "open"
    assert r_blk.json()["defect"]["verification_status"] == "blocked"

    # 挂上主用例脚本
    with session_scope() as db:
        tc_m = db.get(TestCaseRow, main_id)
        assert tc_m is not None
        _attach_script(db, tc_m)

    # 3. 主用例复测失败 -> 自动重开 + reopen_count += 1 + 新增观察记录
    with session_scope() as db:
        d_row = db.get(DefectRow, did)
        assert d_row is not None
        ver1, run1, _t1, _ = start_defect_verification(db, d_row, fix_build_id="build-fix-2", triggered_by="qa")
        assert run1 is not None and ver1.status == "running"
        db.add(
            TestResultRow(
                run_id=run1.id,
                test_case_id=main_id,
                test_case_code="TP-FV-0001",
                outcome="failed",
                is_valid_for_gate=True,
                expectation_results=[{"id": "E1", "passed": False}],
                error_message="AssertionError: expected 100 got 99",
            )
        )
        db.flush()
        fin1 = finalize_defect_verification(db, run1.id)
        assert fin1 is not None and fin1.status == "failed"
        assert d_row.status == "open"
        assert d_row.verification_status == "reopened"
        assert d_row.reopen_count == 1
        obs_rows = db.query(DefectObservationRow).filter_by(defect_id=did).all()
        assert any(o.build_id == "build-fix-2" and o.outcome == "failed" for o in obs_rows)

    # 4. 触发脚本自愈 -> blocked 不关单（禁止将脚本自愈算作业务修复）
    with session_scope() as db:
        d_row = db.get(DefectRow, did)
        assert d_row is not None
        _ver2, run2, _t2, _ = start_defect_verification(db, d_row, fix_build_id="build-fix-3", triggered_by="qa")
        assert run2 is not None
        db.add(
            TestResultRow(
                run_id=run2.id,
                test_case_id=main_id,
                test_case_code="TP-FV-0001",
                outcome="passed",
                is_valid_for_gate=True,
                healed_script_version=2,
            )
        )
        db.flush()
        fin2 = finalize_defect_verification(db, run2.id, healed_case_ids={main_id})
        assert fin2 is not None and fin2.status == "blocked"
        assert d_row.status == "open"

    # 5. 主用例 + 相邻回归全部有效通过 -> 自动关单、记录 verified_build_id、主用例自动入回归
    with session_scope() as db:
        d_row = db.get(DefectRow, did)
        assert d_row is not None
        _ver3, run3, _t3, _ = start_defect_verification(db, d_row, fix_build_id="build-fix-4", triggered_by="qa")
        assert run3 is not None
        db.add_all(
            [
                TestResultRow(run_id=run3.id, test_case_id=main_id, test_case_code="TP-FV-0001", outcome="passed", is_valid_for_gate=True),
                TestResultRow(run_id=run3.id, test_case_id=reg_id, test_case_code="TP-FV-0002", outcome="passed", is_valid_for_gate=True),
            ]
        )
        db.flush()
        fin3 = finalize_defect_verification(db, run3.id)
        assert fin3 is not None and fin3.status == "passed"
        assert d_row.status == "closed"
        assert d_row.closed_by == "auto_verify_fix"
        assert d_row.verification_status == "verified"
        assert d_row.verified_build_id == "build-fix-4"
        tc_m = db.get(TestCaseRow, main_id)
        assert tc_m is not None and tc_m.in_regression is True

    # 6. 复测历史查询 & Webhook verify_defect_ids & 例外关闭
    r_hist = client.get(f"/api/v1/projects/fvproj/versions/{vid}/defects/{did}/verifications", headers=headers)
    assert r_hist.status_code == 200
    assert len(r_hist.json()["items"]) == 4

    with session_scope() as db:
        d2 = DefectRow(
            code="DEF-0002",
            project_id="fvproj",
            version_id=vid,
            test_case_id=main_id,
            title="另一个缺陷",
            status="open",
        )
        db.add(d2)
        db.flush()
        d2_id = d2.id

    r_hook = client.post(
        "/api/v1/webhooks/trigger",
        headers={"X-AQA-Webhook-Token": "test-hook-secret"},
        json={"project_id": "fvproj", "version_id": vid, "build_id": "build-ci-9", "verify_defect_ids": [d2_id]},
    )
    assert r_hook.status_code == 200
    assert r_hook.json()["verifications"][0]["status"] == "running"

    r_exc = client.patch(
        f"/api/v1/projects/fvproj/versions/{vid}/defects/{d2_id}",
        headers=headers,
        json={"status": "closed", "close_reason": "产品确认延期处理"},
    )
    assert r_exc.status_code == 200
    assert r_exc.json()["verification_status"] == "exception_closed"
    assert r_exc.json()["close_reason"] == "产品确认延期处理"

    with session_scope() as db:
        assert db.query(DefectVerificationRow).filter_by(defect_id=d2_id).count() == 1


async def _noop() -> None:
    return None
