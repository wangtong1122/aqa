"""AQA-01 至 AQA-05 可信质量门禁、范围隔离、脚本绑定、独立复现与指纹去重拆分回归测试。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aqa.db.seed import ensure_defaults
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    DefectCaseLinkRow,
    DefectObservationRow,
    DefectRow,
    ProjectRow,
    RequirementRow,
    RunManifestItemRow,
    VersionRow,
)
from aqa.db.tables import (
    TestCaseRow as CaseRow,
)
from aqa.db.tables import (
    TestResultRow as ResultRow,
)
from aqa.db.tables import (
    TestRunRow as RunRow,
)
from aqa.db.tables import (
    TestScriptRow as ScriptRow,
)
from aqa.models import TestOutcome
from aqa.quality_gates import (
    compute_expected_hash,
    compute_script_hash,
    create_run_manifest,
    effective_expected_hash,
    select_executable_scripts,
)
from aqa.reports import collect_version_stats, render_version_report
from aqa.workflows import autopilot as wf_autopilot
from aqa.workflows import execution as wf_execution
from aqa.workflows.defects import (
    _merge_into_existing_defect,
    _upsert_case_defect,
    recompute_defect_repro,
    record_defect_observation,
)
from aqa.workflows.review import _make_submit_review_tool


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, dict[str, str]]:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'tqg.db'}")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    monkeypatch.setenv("AQA_WEBHOOK_TOKEN", "secret-hook-tok")
    monkeypatch.setattr(wf_autopilot, "load_models", lambda: SimpleNamespace(model_for=lambda *a, **k: "mock-model"))
    reset_engine()
    init_db()
    with session_scope() as db:
        ensure_defaults(db)
        proj = ProjectRow(
            id="tqg",
            code="TQG",
            name="可信门禁测试项目",
            description="用于验证 AQA-01..05",
            allowed_hosts=["127.0.0.1", "localhost"],
            auto_confirm_repro_defect=True,
        )
        db.add(proj)
        db.flush()
    from aqa.api.app import create_app

    client = TestClient(create_app())
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"})
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    return client, headers


def _make_version(db: Any, name: str = "v1.0.0", *, is_baseline: bool = False) -> VersionRow:
    v = VersionRow(project_id="tqg", name=name, status="active", is_baseline=is_baseline)
    db.add(v)
    db.flush()
    return v


def _make_req(db: Any, version_id: str, code: str, title: str) -> RequirementRow:
    r = RequirementRow(project_id="tqg", version_id=version_id, code=code, title=title, status="active")
    db.add(r)
    db.flush()
    return r


_CASE_SEQ = 0


def _make_case(
    db: Any,
    version_id: str,
    code: str,
    title: str,
    *,
    requirement_id: str | None = None,
    priority: str = "P0",
    status: str = "approved",
    in_regression: bool = False,
    baseline_regression: bool = False,
    version: int = 1,
    expectations: list[dict[str, Any]] | None = None,
) -> CaseRow:
    global _CASE_SEQ
    _CASE_SEQ += 1
    norm_code = code if code.startswith("TP-") else f"TP-TQG-{_CASE_SEQ:04d}"
    exps = expectations if expectations is not None else [{"id": "E1", "check": "api", "text": "返回 200"}]
    tc = CaseRow(
        code=norm_code,
        project_id="tqg",
        version_id=version_id,
        requirement_id=requirement_id,
        title=title,
        module="核心模块",
        dimension="functional",
        priority=priority,
        kinds=["api"],
        surfaces=["api"],
        steps=["调用接口"],
        expectations=exps,
        status=status,
        in_regression=in_regression,
        baseline_regression=baseline_regression,
        version=version,
        locked_hash=compute_expected_hash(exps) if status == "approved" else None,
    )
    db.add(tc)
    db.flush()
    return tc


def _make_script(
    db: Any,
    tc: CaseRow,
    *,
    version: int = 1,
    tc_version: int | None = None,
    expected_hash: str | None = None,
    kind: str = "executable",
    verification_status: str = "passed",
    source_code: str | None = None,
) -> ScriptRow:
    # 仅在参数未提供时补默认值。空源码和空摘要都是需要单独覆盖的历史数据形态。
    src = source_code if source_code is not None else f"def test_{tc.code.lower().replace('-', '_')}():\n    assert True\n"
    sc = ScriptRow(
        test_case_id=tc.id,
        test_case_version=tc.version if tc_version is None else tc_version,
        expected_hash=effective_expected_hash(tc) if expected_hash is None else expected_hash,
        script_hash=compute_script_hash(src),
        kind=kind,
        version=version,
        filename=f"test_{tc.code.lower().replace('-', '_')}.py",
        source_code=src,
        verification_status=verification_status,
        verification_note="ok",
    )
    db.add(sc)
    db.flush()
    return sc


def _make_run(
    db: Any,
    version_id: str,
    *,
    manifest_id: str | None = None,
    build_id: str = "",
    environment: str = "default",
    kind: str = "requirement",
) -> RunRow:
    run = RunRow(
        project_id="tqg",
        version_id=version_id,
        manifest_id=manifest_id,
        build_id=build_id,
        environment=environment,
        kind=kind,
        status="completed",
    )
    db.add(run)
    db.flush()
    return run


# ====================================================================
# AQA-01: 不可变必测清单、门禁口径、UNASSESSED、可空评分与多参数保留
# ====================================================================


def test_aqa01_gate_empty_partial_stale_and_multiparam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, headers = _setup_env(tmp_path, monkeypatch)

    with session_scope() as db:
        proj = db.get(ProjectRow, "tqg")
        assert proj is not None
        v_empty = _make_version(db, "v0.0.1")
        ctx_empty = collect_version_stats(db, "tqg", v_empty.id)
        assert ctx_empty["gate"]["decision"] == "UNASSESSED"
        assert ctx_empty["gate"]["quality_score"] is None
        md, _, _ = render_version_report(db, proj, v_empty)
        assert "未评估" in md and "None" not in md

        # 10 条 P0，0 执行 -> BLOCK + score None
        v1 = _make_version(db, "v1.0.0")
        req_a = _make_req(db, v1.id, "REQ-A", "需求 A")
        req_b = _make_req(db, v1.id, "REQ-B", "需求 B")
        p0_cases = [_make_case(db, v1.id, f"TC-{i}", f"P0用例{i}", requirement_id=req_a.id if i <= 2 else req_b.id) for i in range(1, 11)]
        for tc in p0_cases:
            _make_script(db, tc)
        ctx_0 = collect_version_stats(db, "tqg", v1.id)
        assert ctx_0["gate"]["decision"] == "BLOCK"
        assert ctx_0["gate"]["quality_score"] is None
        assert len(ctx_0["gate"]["unexecuted_p0"]) == 10

        # 10 条 P0 只跑 1 条且通过 -> BLOCK + score None，执行覆盖 1/10 与通过率 100.0% (1/1) 分开
        r1 = _make_run(db, v1.id, build_id="b1")
        db.add(
            ResultRow(
                run_id=r1.id,
                test_case_id=p0_cases[0].id,
                test_case_code=p0_cases[0].code,
                test_case_version=1,
                locked_hash=effective_expected_hash(p0_cases[0]),
                outcome="passed",
                expectation_results=[{"expectation_id": "E1", "passed": True}],
                is_valid_for_gate=True,
            )
        )
        db.flush()
        ctx_1 = collect_version_stats(db, "tqg", v1.id)
        assert ctx_1["gate"]["decision"] == "BLOCK"
        assert ctx_1["gate"]["quality_score"] is None
        assert ctx_1["stats"]["exec_coverage"] == "已执行 1/10"
        assert ctx_1["stats"]["exec_pass_rate"] == "100.0% (1/1)"
        assert len(ctx_1["gate"]["unexecuted_p0"]) == 9

        # 补跑其余 9 条全部通过 -> ALLOW + 100.0
        for tc in p0_cases[1:]:
            db.add(
                ResultRow(
                    run_id=r1.id,
                    test_case_id=tc.id,
                    test_case_code=tc.code,
                    test_case_version=1,
                    locked_hash=effective_expected_hash(tc),
                    outcome="passed",
                    expectation_results=[{"expectation_id": "E1", "passed": True}],
                    is_valid_for_gate=True,
                )
            )
        db.flush()
        ctx_all = collect_version_stats(db, "tqg", v1.id)
        assert ctx_all["gate"]["decision"] == "ALLOW"
        assert ctx_all["gate"]["quality_score"] == 100.0

        # 修改其中 1 条 P0 升级到 v2 -> 旧结果 stale -> BLOCK + score None
        p0_cases[0].version = 2
        p0_cases[0].expectations = [{"id": "E1", "check": "api", "text": "返回 201"}]
        p0_cases[0].locked_hash = compute_expected_hash(p0_cases[0].expectations)
        db.flush()
        ctx_stale = collect_version_stats(db, "tqg", v1.id)
        assert ctx_stale["gate"]["decision"] == "BLOCK"
        assert ctx_stale["gate"]["quality_score"] is None
        assert [c["id"] for c in ctx_stale["gate"]["stale_p0"]] == [p0_cases[0].id]

        # 多参数保留：param_a 失败，param_b 晚 10 秒通过 -> 绝不覆盖失败
        t0 = datetime.now(UTC)
        db.add(
            ResultRow(
                run_id=r1.id,
                test_case_id=p0_cases[0].id,
                test_case_code=p0_cases[0].code,
                test_case_version=2,
                locked_hash=effective_expected_hash(p0_cases[0]),
                param_key="param_a",
                outcome="failed",
                error_message="E1 mismatch",
                expectation_results=[{"expectation_id": "E1", "passed": False}],
                is_valid_for_gate=True,
                created_at=t0,
            )
        )
        db.add(
            ResultRow(
                run_id=r1.id,
                test_case_id=p0_cases[0].id,
                test_case_code=p0_cases[0].code,
                test_case_version=2,
                locked_hash=effective_expected_hash(p0_cases[0]),
                param_key="param_b",
                outcome="passed",
                expectation_results=[{"expectation_id": "E1", "passed": True}],
                is_valid_for_gate=True,
                created_at=t0 + timedelta(seconds=10),
            )
        )
        db.flush()
        ctx_mp = collect_version_stats(db, "tqg", v1.id)
        assert ctx_mp["gate"]["decision"] == "BLOCK"
        assert p0_cases[0].id in [c["id"] for c in ctx_mp["gate"]["failed_p0"]]

        # 新增一条 draft P0 -> 即使其他都过也阻断（CASE_NOT_APPROVED）
        draft_p0 = _make_case(db, v1.id, "TC-DRAFT", "草稿P0", requirement_id=req_b.id, status="draft")
        ctx_draft = collect_version_stats(db, "tqg", v1.id)
        assert any(c["id"] == draft_p0.id and c["reason_code"] == "CASE_NOT_APPROVED" for c in ctx_draft["gate"]["unexecuted_p0"])

        # 局部清单仅评估 req_a（且 p0_cases[0] 已修好 v2 通过）-> scope_level == "partial"
        manifest, _ = create_run_manifest(
            db,
            project_id="tqg",
            version_id=v1.id,
            cases=[p0_cases[1]],
            scope_type="requirement",
            scope_level="partial",
            requirement_ids=[req_a.id],
            build_id="b2",
        )
        r2 = _make_run(db, v1.id, manifest_id=manifest.id, build_id="b2")
        db.add(
            ResultRow(
                run_id=r2.id,
                test_case_id=p0_cases[1].id,
                test_case_code=p0_cases[1].code,
                test_case_version=1,
                locked_hash=effective_expected_hash(p0_cases[1]),
                outcome="passed",
                expectation_results=[{"expectation_id": "E1", "passed": True}],
                is_valid_for_gate=True,
            )
        )
        db.flush()
        v_empty_id = v_empty.id
        manifest_id = manifest.id
        ctx_partial = collect_version_stats(db, "tqg", v1.id, manifest_id=manifest_id)
        assert ctx_partial["gate"]["scope_level"] == "partial"
        assert ctx_partial["gate"]["decision"] == "ALLOW"

    # API: release-check 允许 quality_score=null，manifest GET 可查询
    rc_resp = client.post(
        "/api/v1/projects/tqg/evolution/release-check",
        headers=headers,
        json={"version_id": v_empty_id, "summary": "空版本记录"},
    )
    assert rc_resp.status_code == 200, rc_resp.text
    assert rc_resp.json()["decision"] == "UNASSESSED"
    assert rc_resp.json()["quality_score"] is None

    m_resp = client.get(f"/api/v1/projects/tqg/manifests/{manifest_id}", headers=headers)
    assert m_resp.status_code == 200, m_resp.text
    assert m_resp.json()["scope_level"] == "partial"
    assert len(m_resp.json()["items"]) == 1


# ====================================================================
# AQA-02: Autopilot 显式需求范围隔离、预览与 Stage 4 受控自动锁定
# ====================================================================


def test_aqa02_invalid_req_and_scope_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, headers = _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        v1 = _make_version(db, "v1.0.0")
        req_a = _make_req(db, v1.id, "REQ-A", "需求 A")
        req_b = _make_req(db, v1.id, "REQ-B", "需求 B")
        tc_a = _make_case(db, v1.id, "TC-A1", "A用例", requirement_id=req_a.id, status="approved")
        _make_script(db, tc_a)
        _make_case(db, v1.id, "TC-B1", "B回归用例", requirement_id=req_b.id, status="approved", in_regression=True)
        vid, req_a_id = v1.id, req_a.id

    # 无效 requirement_ids -> preview 与 autopilot 均 400
    bad_prev = client.post(
        "/api/v1/projects/tqg/autopilot/preview",
        headers=headers,
        json={"version_id": vid, "requirement_ids": ["non-existent-req"]},
    )
    assert bad_prev.status_code == 400
    bad_start = client.post(
        "/api/v1/projects/tqg/autopilot",
        headers=headers,
        json={"version_id": vid, "requirement_ids": ["non-existent-req"]},
    )
    assert bad_start.status_code == 400

    # 预览：不含回归 vs 含回归
    p_only = client.post(
        "/api/v1/projects/tqg/autopilot/preview",
        headers=headers,
        json={"version_id": vid, "requirement_ids": [req_a_id], "include_regression": False},
    ).json()
    assert p_only["scope_level"] == "partial"
    assert p_only["counts"]["total"] == 1
    assert p_only["counts"]["regression_extra"] == 0

    p_reg = client.post(
        "/api/v1/projects/tqg/autopilot/preview",
        headers=headers,
        json={"version_id": vid, "requirement_ids": [req_a_id], "include_regression": True},
    ).json()
    assert p_reg["counts"]["total"] == 2
    assert p_reg["counts"]["regression_extra"] == 1


def test_aqa02_submit_review_ignores_out_of_scope_and_tracks_verdicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        v1 = _make_version(db, "v1.0.0")
        req_a = _make_req(db, v1.id, "REQ-A", "需求 A")
        req_b = _make_req(db, v1.id, "REQ-B", "需求 B")
        tc_pass = _make_case(db, v1.id, "TC-P", "通过", requirement_id=req_a.id, status="in_review")
        tc_rev = _make_case(db, v1.id, "TC-R", "待修订且修订", requirement_id=req_a.id, status="in_review")
        tc_nr = _make_case(db, v1.id, "TC-NR", "待修订未修订", requirement_id=req_a.id, status="in_review")
        tc_out = _make_case(db, v1.id, "TC-OUT", "需求B草稿", requirement_id=req_b.id, status="draft")
        vid, req_a_id = v1.id, req_a.id
        ids = (tc_pass.id, tc_rev.id, tc_nr.id, tc_out.id)

    saved: dict[str, Any] = {}
    tool_fn = _make_submit_review_tool(
        task_id="t1",
        project_id="tqg",
        project_code="TQG",
        version_id=vid,
        requirement_id=req_a_id,
        checklist_id=None,
        alias="mock",
        workflow="case_review",
        auto_fix=True,
        rule_code_to_id={},
        default_module="核心",
        default_actor="",
        existing_repo_paths=[],
        ctx_state={},
        review_saved=saved,
        allowed_case_ids={ids[0], ids[1], ids[2]},
    )
    asyncio.run(
        tool_fn.handler(
            {
                "summary": "评审完成",
                "items": [
                    {"test_case_id": ids[0], "verdict": "pass", "issues": []},
                    {"test_case_id": ids[1], "verdict": "needs_revision", "issues": ["缺标题"], "revised": {"title": "已修订标题"}},
                    {"test_case_id": ids[2], "verdict": "needs_revision", "issues": ["未给revised"]},
                    {"test_case_id": ids[3], "verdict": "reject", "issues": ["越界条目"]},
                ],
            }
        )
    )
    assert saved["passed_case_ids"] == [ids[0]]
    assert saved["revised_case_ids"] == [ids[1]]
    assert saved["needs_revision_case_ids"] == [ids[2]]
    assert saved["ignored_out_of_scope"] == [ids[3]]
    with session_scope() as db:
        out_row = db.get(CaseRow, ids[3])
        assert out_row is not None and out_row.status == "draft"


def test_aqa02_autopilot_isolation_and_controlled_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        v1 = _make_version(db, "v1.0.0")
        req_a = _make_req(db, v1.id, "REQ-A", "需求 A")
        req_b = _make_req(db, v1.id, "REQ-B", "需求 B")
        tc_pass = _make_case(db, v1.id, "TC-A-PASS", "A通过", requirement_id=req_a.id, status="in_review")
        tc_rev = _make_case(db, v1.id, "TC-A-REV", "A修订", requirement_id=req_a.id, status="in_review")
        tc_nr = _make_case(db, v1.id, "TC-A-NR", "A未修订", requirement_id=req_a.id, status="in_review")
        tc_omit = _make_case(db, v1.id, "TC-A-OMIT", "A遗漏", requirement_id=req_a.id, status="in_review")
        tc_b_draft = _make_case(db, v1.id, "TC-B-DRAFT", "B草稿", requirement_id=req_b.id, status="draft")
        tc_b_app = _make_case(db, v1.id, "TC-B-APP", "B已锁定", requirement_id=req_b.id, status="approved")
        _make_script(db, tc_b_app)
        task = AgentTaskRow(project_id="tqg", version_id=v1.id, workflow="full_auto", status="running", created_by="admin")
        db.add(task)
        db.flush()
        vid, req_a_id, task_id = v1.id, req_a.id, task.id
        cids = {
            "pass": tc_pass.id,
            "rev": tc_rev.id,
            "nr": tc_nr.id,
            "omit": tc_omit.id,
            "b_draft": tc_b_draft.id,
            "b_app": tc_b_app.id,
        }

    recorded: dict[str, Any] = {}

    monkeypatch.setattr(wf_autopilot.ProjectContextHub, "refresh_project_context", lambda *a, **k: {"refreshed": {}, "databases": [], "repos": []})

    async def _fake_design(child_id: str, *args: Any, **kwargs: Any) -> None:
        wf_autopilot._finish_task(child_id, "completed", {"created_case_ids": []})

    async def _fake_review(child_id: str, project_id: str, version_id: str, req_id: str | None, *args: Any, **kwargs: Any) -> None:
        recorded["review_case_ids"] = set(kwargs.get("case_ids") or [])
        with session_scope() as db:
            supp = _make_case(db, version_id, "TC-A-SUPP", "Stage4补漏", requirement_id=req_id, status="in_review")
            recorded["supp_id"] = supp.id
        wf_autopilot._finish_task(
            child_id,
            "completed",
            {
                "passed_case_ids": [cids["pass"]],
                "revised_case_ids": [cids["rev"]],
                "needs_revision_case_ids": [cids["nr"]],
                "supplemented_case_ids": [recorded["supp_id"]],
                "reviewed_hashes": {},
            },
        )

    async def _fake_script(child_id: str, project_id: str, case_ids: list[str], *args: Any, **kwargs: Any) -> None:
        recorded["script_case_ids"] = set(case_ids)
        with session_scope() as db:
            for cid in case_ids:
                tc = db.get(CaseRow, cid)
                assert tc is not None
                _make_script(db, tc)
        wf_autopilot._finish_task(child_id, "completed", {"scripts": [{"script_version": 1, "verification_status": "passed"} for _ in case_ids]})

    async def _fake_exec(child_id: str, project_id: str, version_id: str, run_id: str, case_ids: list[str], *args: Any, **kwargs: Any) -> None:
        recorded["exec_case_ids"] = set(case_ids)
        wf_autopilot._finish_task(child_id, "completed", {"run_id": run_id, "defects": []})

    monkeypatch.setattr(wf_autopilot._wf_design, "run_case_design", _fake_design)
    monkeypatch.setattr(wf_autopilot._wf_review, "run_case_review", _fake_review)
    monkeypatch.setattr(wf_autopilot._wf_scripting, "run_script_generation", _fake_script)
    monkeypatch.setattr(wf_autopilot._wf_execution, "run_test_execution", _fake_exec)

    asyncio.run(
        wf_autopilot.run_full_auto_pipeline(
            task_id,
            "tqg",
            vid,
            {
                "requirement_ids": [req_a_id],
                "include_regression": False,
                "run_rule_extraction": False,
                "run_case_review": True,
                "run_script_and_execute": True,
                "run_exploration": False,
                "generate_report": True,
                "build_id": "b-iso",
            },
            None,
        )
    )

    assert recorded["review_case_ids"] == {cids["pass"], cids["rev"], cids["nr"], cids["omit"]}
    assert recorded["script_case_ids"] == {cids["pass"], cids["rev"]}
    assert recorded["exec_case_ids"] == {cids["pass"], cids["rev"]}

    with session_scope() as db:
        t = db.get(AgentTaskRow, task_id)
        assert t is not None and t.status == "completed"
        assert t.result["scope_level"] == "partial"
        assert t.result["manifest_id"]
        assert db.get(CaseRow, cids["pass"]).status == "approved"  # type: ignore[union-attr]
        assert db.get(CaseRow, cids["rev"]).status == "approved"  # type: ignore[union-attr]
        assert db.get(CaseRow, cids["nr"]).status == "in_review"  # type: ignore[union-attr]
        assert db.get(CaseRow, cids["omit"]).status == "in_review"  # type: ignore[union-attr]
        assert db.get(CaseRow, recorded["supp_id"]).status == "in_review"  # type: ignore[union-attr]
        assert db.get(CaseRow, cids["b_draft"]).status == "draft"  # type: ignore[union-attr]
        # 补漏用例已登记在 manifest
        supp_item = db.scalar(
            select(RunManifestItemRow).where(
                RunManifestItemRow.manifest_id == t.result["manifest_id"],
                RunManifestItemRow.test_case_id == recorded["supp_id"],
            )
        )
        assert supp_item is not None and supp_item.origin == "supplemented"


def test_aqa02_autopilot_review_disabled_or_failed_never_approves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        v1 = _make_version(db, "v1.0.0")
        tc = _make_case(db, v1.id, "TC-1", "待审", status="in_review")
        t_off = AgentTaskRow(project_id="tqg", version_id=v1.id, workflow="full_auto", status="running", created_by="admin")
        t_fail = AgentTaskRow(project_id="tqg", version_id=v1.id, workflow="full_auto", status="running", created_by="admin")
        db.add_all([t_off, t_fail])
        db.flush()
        vid, tc_id, tid_off, tid_fail = v1.id, tc.id, t_off.id, t_fail.id

    monkeypatch.setattr(wf_autopilot.ProjectContextHub, "refresh_project_context", lambda *a, **k: {"refreshed": {}, "databases": [], "repos": []})

    async def _fake_design(child_id: str, *a: Any, **k: Any) -> None:
        wf_autopilot._finish_task(child_id, "completed", {"created_case_ids": []})

    async def _fake_review_fail(child_id: str, *a: Any, **k: Any) -> None:
        wf_autopilot._finish_task(child_id, "failed", {}, error="timeout")

    monkeypatch.setattr(wf_autopilot._wf_design, "run_case_design", _fake_design)
    monkeypatch.setattr(wf_autopilot._wf_review, "run_case_review", _fake_review_fail)

    for tid, run_rev in ((tid_off, False), (tid_fail, True)):
        asyncio.run(
            wf_autopilot.run_full_auto_pipeline(
                tid,
                "tqg",
                vid,
                {
                    "run_rule_extraction": False,
                    "run_case_review": run_rev,
                    "run_script_and_execute": False,
                    "run_exploration": False,
                    "generate_report": False,
                },
                None,
            )
        )
        with session_scope() as db:
            assert db.get(CaseRow, tc_id).status == "in_review"  # type: ignore[union-attr]
            assert db.get(AgentTaskRow, tid).status == "failed"  # type: ignore[union-attr]


# ====================================================================
# AQA-03: 统一脚本选择、版本/哈希阻断与全入口一致性
# ====================================================================


def test_manual_run_checks_approval_and_current_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, headers = _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        vid = _make_version(db).id
        pending = _make_case(db, vid, "TC-P", "待评审", status="in_review")
        ready = _make_case(db, vid, "TC-R", "已生效")
        stale = _make_case(db, vid, "TC-S", "版本变化", version=2)
        missing = _make_case(db, vid, "TC-M", "无脚本")
        trial = _make_case(db, vid, "TC-T", "待验证")
        _make_script(db, pending)
        _make_script(db, ready)
        _make_script(db, stale, tc_version=1)
        _make_script(db, trial, verification_status="unverified")
        ids = [tc.id for tc in (pending, ready, stale, missing, trial)]
    base = f"/api/v1/projects/tqg/versions/{vid}"

    def post(path, **payload):
        return client.post(base + path, headers=headers, json=payload)

    check = post("/runs/check", case_ids=ids)
    assert check.json() == {"total": 5, "unapproved": 1, "ready": 1, "missing": 1, "stale": 1, "unverified": 1}
    assert post("/runs/check", requirement_ids=[]).json()["total"] == 4
    for path in ("/scripts/generate", "/runs"):
        blocked = post(path, case_ids=ids[:2])
        assert blocked.status_code == 400 and "确认生效" in blocked.text
    assert post("/runs", case_ids=[ids[4]]).status_code == 400
    with session_scope() as db:
        assert db.scalar(select(AgentTaskRow)) is None
        assert db.scalar(select(RunRow)) is None

    # 无需先发起 AI 评审，人工确认只锁定未生效项。
    approved = post("/test-cases/approve", case_ids=ids[:2])
    assert len(approved.json()["approved"]) == 1
    assert post("/runs/check", case_ids=ids[:2]).json()["ready"] == 2
    generation = post("/scripts/generate", case_ids=ids[:2]).json()
    run = post("/runs", case_ids=ids[:2]).json()
    assert run["case_count"] == 2

    # 排队期间用例重新进入评审，任务启动时必须再次检查。
    with session_scope() as db:
        db.get(CaseRow, ids[0]).status = "in_review"
    from aqa.workflows.scripting import run_script_generation

    asyncio.run(run_script_generation(generation["task_id"], "tqg", ids[:2], "executable", None))
    asyncio.run(wf_execution.run_test_execution(run["task_id"], "tqg", vid, run["run_id"], ids[:2], "requirement", False, None))
    with session_scope() as db:
        for task_id in (generation["task_id"], run["task_id"]):
            task = db.get(AgentTaskRow, task_id)
            assert task.status == "failed" and "未生效" in task.error
        assert db.get(RunRow, run["run_id"]).status == "failed"


def test_aqa03_script_selection_and_all_entrypoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, headers = _setup_env(tmp_path, monkeypatch)

    with session_scope() as db:
        _make_version(db, "基线", is_baseline=True)
        v1 = _make_version(db, "v1.0.0")
        tc_ready = _make_case(db, v1.id, "TC-OK", "就绪", in_regression=True, baseline_regression=True)
        tc_stale_ver = _make_case(db, v1.id, "TC-SV", "旧版本", version=2, in_regression=True, baseline_regression=True)
        tc_stale_hash = _make_case(db, v1.id, "TC-SH", "旧哈希", in_regression=True)
        tc_missing = _make_case(db, v1.id, "TC-MS", "缺脚本", in_regression=True)
        tc_legacy = _make_case(db, v1.id, "TC-LG", "历史空哈希", in_regression=False)
        tc_unv = _make_case(db, v1.id, "TC-UV", "待验证", in_regression=False)
        _make_script(db, tc_ready)
        _make_script(db, tc_stale_ver, tc_version=1)
        _make_script(db, tc_stale_hash, expected_hash="deadbeef")
        _make_script(db, tc_legacy, expected_hash="")
        _make_script(db, tc_unv, verification_status="unverified")

        sel = select_executable_scripts(db, [tc_ready, tc_stale_ver, tc_stale_hash, tc_missing, tc_legacy, tc_unv])
        assert set(sel.ready.keys()) == {tc_ready.id, tc_legacy.id}
        assert set(sel.unverified.keys()) == {tc_unv.id}
        assert {i.case_id: i.reason_code for i in sel.stale} == {
            tc_stale_ver.id: "SCRIPT_STALE_VERSION",
            tc_stale_hash.id: "SCRIPT_STALE_HASH",
        }
        assert [i.case_id for i in sel.missing] == [tc_missing.id]

        vid = v1.id
        ready_id, sv_id, sh_id, ms_id = tc_ready.id, tc_stale_ver.id, tc_stale_hash.id, tc_missing.id
        ready_code = tc_ready.code

    # 全部缺失/过期 -> POST /runs 返回 400 并列出明细
    bad = client.post(
        f"/api/v1/projects/tqg/versions/{vid}/runs",
        headers=headers,
        json={"kind": "requirement", "case_ids": [sv_id, sh_id, ms_id]},
    )
    assert bad.status_code == 400
    assert len(bad.json()["detail"]["stale_scripts"]) == 2
    assert len(bad.json()["detail"]["missing_scripts"]) == 1

    # 部分就绪 -> 仅跑就绪的 1 条，记录 skipped_count=3 并在 manifest 中标记 blocked
    part = client.post(
        f"/api/v1/projects/tqg/versions/{vid}/runs",
        headers=headers,
        json={"kind": "requirement", "case_ids": [ready_id, sv_id, sh_id, ms_id], "build_id": "b-run"},
    )
    assert part.status_code == 200, part.text
    pj = part.json()
    assert pj["case_count"] == 1 and pj["planned_count"] == 4 and pj["skipped_count"] == 3
    with session_scope() as db:
        items = db.scalars(select(RunManifestItemRow).where(RunManifestItemRow.manifest_id == pj["manifest_id"])).all()
        by_cid = {it.test_case_id: it for it in items}
        assert by_cid[sv_id].execution_status == "blocked" and by_cid[sv_id].reason_code == "SCRIPT_STALE_VERSION"
        assert by_cid[sh_id].execution_status == "blocked" and by_cid[sh_id].reason_code == "SCRIPT_STALE_HASH"
        assert by_cid[ms_id].execution_status == "blocked" and by_cid[ms_id].reason_code == "SCRIPT_MISSING"

    # 基线回归全过期 -> 400
    br_bad = client.post(
        "/api/v1/projects/tqg/baseline-regression/run",
        headers=headers,
        json={"case_ids": [sv_id]},
    )
    assert br_bad.status_code == 400

    # 基线回归部分就绪 -> 200 (1 runnable, 1 skipped)
    br_ok = client.post(
        "/api/v1/projects/tqg/baseline-regression/run",
        headers=headers,
        json={"case_ids": [ready_id, sv_id]},
    )
    assert br_ok.status_code == 200 and br_ok.json()["case_count"] == 1 and br_ok.json()["skipped_count"] == 1

    # Webhook 部分就绪 -> 200 (1 runnable, 3 skipped)
    wh_ok = client.post(
        "/api/v1/webhooks/trigger",
        headers={"X-AQA-Webhook-Token": "secret-hook-tok"},
        json={"project_id": "tqg", "version_id": vid, "kind": "regression", "build_id": "ci-42"},
    )
    assert wh_ok.status_code == 200 and wh_ok.json()["case_count"] == 1 and wh_ok.json()["skipped_count"] == 3

    # run_test_execution 遇到全过期 -> 失败且不执行旧脚本
    called = {"pytest": False}
    monkeypatch.setattr(wf_execution, "_run_pytest_with_project_cfg", lambda *a, **k: called.__setitem__("pytest", True))
    with session_scope() as db:
        run_r = _make_run(db, vid)
        run_r.status = "running"
        t_r = AgentTaskRow(project_id="tqg", version_id=vid, workflow="test_execution", status="running")
        db.add(t_r)
        db.flush()
        rid, tid = run_r.id, t_r.id
    asyncio.run(wf_execution.run_test_execution(tid, "tqg", vid, rid, [sv_id], "requirement", False, None))
    assert called["pytest"] is False
    with session_scope() as db:
        assert db.get(RunRow, rid).status == "failed"  # type: ignore[union-attr]
        assert db.get(AgentTaskRow, tid).status == "failed"  # type: ignore[union-attr]

    # run_test_execution 未收集阻断 + 多参数 + 缺断言标记 is_valid_for_gate=False
    with session_scope() as db:
        tc_nc = _make_case(db, vid, "TC-NC", "未收集")
        _make_script(db, tc_nc)
        run_ok = _make_run(db, vid, build_id="b-exec")
        run_ok.status = "running"
        t_ok = AgentTaskRow(project_id="tqg", version_id=vid, workflow="test_execution", status="running")
        db.add(t_ok)
        db.flush()
        nc_id, rid2, tid2 = tc_nc.id, run_ok.id, t_ok.id

    fake_rec = SimpleNamespace(
        id="exec-1",
        project_id="tqg",
        kind="requirement",
        started_at=datetime.now(UTC).isoformat(),
        exit_code=0,
        outcomes=[
            TestOutcome(
                nodeid=f"test_{ready_code.lower().replace('-', '_')}.py::test_fn[a]",
                test_point_id=ready_code,
                outcome="passed",
                duration_s=0.1,
                expectation_results=[{"expectation_id": "E1", "passed": True}],
            ),
            TestOutcome(
                nodeid=f"test_{ready_code.lower().replace('-', '_')}.py::test_fn[b]",
                test_point_id=ready_code,
                outcome="passed",
                duration_s=0.1,
                expectation_results=[],  # 缺少必测断言 E1
            ),
        ],
        summary={"passed": 2, "failed": 0, "error": 0, "skipped": 0},
    )
    monkeypatch.setattr(wf_execution, "_run_pytest_with_project_cfg", lambda *a, **k: fake_rec)
    asyncio.run(wf_execution.run_test_execution(tid2, "tqg", vid, rid2, [ready_id, nc_id], "requirement", False, None))
    with session_scope() as db:
        res_rows = db.scalars(select(ResultRow).where(ResultRow.run_id == rid2)).all()
        by_pk = {r.param_key: r for r in res_rows}
        assert by_pk["a"].is_valid_for_gate is True
        assert by_pk["b"].is_valid_for_gate is False
        rr = db.get(RunRow, rid2)
        assert rr is not None and rr.summary["not_collected"]
        m_nc = db.scalar(
            select(RunManifestItemRow).where(
                RunManifestItemRow.manifest_id == rr.manifest_id,
                RunManifestItemRow.test_case_id == nc_id,
            )
        )
        assert m_nc is not None and m_nc.execution_status == "blocked" and m_nc.reason_code == "NOT_COLLECTED"


# ====================================================================
# AQA-04: 唯一 attempt_id 幂等与严格 3 次命中（含 >=2 次独立复现）
# ====================================================================


def test_aqa04_attempt_idempotency_and_three_hit_autoconfirm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        v1 = _make_version(db, "v1.0.0")
        tc = _make_case(db, v1.id, "TC-1", "下单接口")

        # 1. 同一 attempt_id 重复上报 5 次 -> 仅计 1 次，保持 pending_confirm
        d, _ = _upsert_case_defect(
            db,
            project_id="tqg",
            version_id=v1.id,
            requirement_id=None,
            test_case_id=tc.id,
            title="下单失败",
            severity="major",
            defect_type="接口直抛500",
            auto_confirm=True,
            steps=["POST /api/order"],
            expected="200",
            actual="500 [E1]",
            root_cause="NPE",
            evidence=["ev1"],
            repro_count=1,
            repro_total=1,
            source_kind="executable",
            created_by={},
            build_id="b1",
            attempts=[
                {"attempt_id": "dup-att", "outcome": "failed", "assertion_id": "E1", "is_verified": True, "is_independent_repro": False}
                for _ in range(5)
            ],
            is_verified=True,
        )
        assert d.repro_count == 1 and d.status == "pending_confirm"

        # 2. 加 1 次独立复现 timeout / error / different_assertion / 跨 build -> 不计入命中，仍 pending_confirm
        for aid, out, a_id, bld in [
            ("att-to", "timeout", "E1", "b1"),
            ("att-err", "error", "E1", "b1"),
            ("att-skip", "skipped", "E1", "b1"),
            ("att-diff", "failed", "E2", "b1"),
            ("att-b2", "failed", "E1", "b2"),
        ]:
            record_defect_observation(
                db,
                d,
                attempt_id=aid,
                test_case_id=tc.id,
                build_id=bld,
                outcome=out,
                assertion_id=a_id,
                primary_assertion_id="E1",
                fingerprint=d.fingerprint,
                is_independent_repro=True,
                is_verified=True,
            )
        recompute_defect_repro(db, d, auto_confirm=True)
        assert d.repro_count == 1 and d.status == "pending_confirm"

        # 3. 加第 1 次有效独立复现（共 2/2 命中）-> 仍 pending_confirm
        record_defect_observation(
            db, d, attempt_id="att-indep-1", test_case_id=tc.id, build_id="b1",
            outcome="failed", assertion_id="E1", primary_assertion_id="E1",
            fingerprint=d.fingerprint, is_independent_repro=True, is_verified=True,
        )
        recompute_defect_repro(db, d, auto_confirm=True)
        assert d.repro_count == 2 and d.status == "pending_confirm"

        # 4. 加第 2 次有效独立复现（共 3 次命中、2 次独立复现）-> 升级为 open
        record_defect_observation(
            db, d, attempt_id="att-indep-2", test_case_id=tc.id, build_id="b1",
            outcome="failed", assertion_id="E1", primary_assertion_id="E1",
            fingerprint=d.fingerprint, is_independent_repro=True, is_verified=True,
        )
        recompute_defect_repro(db, d, auto_confirm=True)
        assert d.repro_count == 3 and d.status == "open" and d.confirmed_by == "auto_repro"

        # 5. 未验证 LLM 自报 repro_count=5 -> 绝不自动转 open
        tc2 = _make_case(db, v1.id, "TC-2", "探索发现")
        d_llm, _ = _upsert_case_defect(
            db,
            project_id="tqg",
            version_id=v1.id,
            requirement_id=None,
            test_case_id=tc2.id,
            title="探索自报",
            severity="major",
            defect_type="页面布局调整",
            auto_confirm=True,
            steps=[],
            expected="",
            actual="按钮偏移",
            root_cause="",
            evidence=[],
            repro_count=5,
            repro_total=5,
            source_kind="exploration",
            created_by={},
            is_verified=False,
        )
        assert d_llm.status == "pending_confirm" and d_llm.repro_count == 1

        # 6. _merge_into_existing_defect 未验证 / 次数不足不升级 open
        _merge_into_existing_defect(
            d_llm, severity="major", defect_type="页面布局调整", auto_confirm=True,
            steps=[], expected="", actual="按钮偏移", root_cause="", evidence=[],
            repro_count=2, repro_total=2, source_kind="exploration", created_by={}, is_verified=False,
        )
        assert d_llm.status == "pending_confirm"


# ====================================================================
# AQA-05: 同用例不误合并、弱匹配双向关联、拆分与撤销合并 API
# ====================================================================


def test_aqa05_dedup_weak_link_split_and_unmerge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, headers = _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        v1 = _make_version(db, "v1.0.0")
        tc = _make_case(db, v1.id, "TC-INV", "发票结算")
        tc2 = _make_case(db, v1.id, "TC-INV-2", "发票结算2")

        # 1. 同用例不同根因："金额计算错误" vs "打印页空白" -> 不合并，生成 2 条独立缺陷
        d_amt, is_new_1 = _upsert_case_defect(
            db,
            project_id="tqg", version_id=v1.id, requirement_id=None, test_case_id=tc.id,
            title="金额计算错误", severity="major", defect_type="数据不一致",
            auto_confirm=False, steps=[], expected="100", actual="金额计算错误 90",
            root_cause="", evidence=["ev-amt-1"], repro_count=1, repro_total=1,
            source_kind="executable", created_by={}, assertion_id="E1", is_verified=True,
            attempt_id="a-amt-1",
        )
        d_print, is_new_2 = _upsert_case_defect(
            db,
            project_id="tqg", version_id=v1.id, requirement_id=None, test_case_id=tc.id,
            title="打印页空白", severity="major", defect_type="页面布局调整",
            auto_confirm=False, steps=[], expected="显示发票", actual="打印页空白",
            root_cause="", evidence=["ev-print-1"], repro_count=1, repro_total=1,
            source_kind="executable", created_by={}, assertion_id="E2", is_verified=True,
            attempt_id="a-print-1",
        )
        assert is_new_1 is True and is_new_2 is True and d_amt.id != d_print.id

        # 2. 同用例弱匹配（同 amount_or_calc 差异类型但不同断言 ID E3）-> 独立缺陷 + 双向 related_defect_ids
        d_amt_weak, is_new_w = _upsert_case_defect(
            db,
            project_id="tqg", version_id=v1.id, requirement_id=None, test_case_id=tc.id,
            title="税额计算异常", severity="major", defect_type="数据不一致",
            auto_confirm=False, steps=[], expected="10", actual="税额金额异常 12",
            root_cause="", evidence=["ev-weak"], repro_count=1, repro_total=1,
            source_kind="executable", created_by={}, assertion_id="E3", is_verified=True,
            attempt_id="a-amt-weak",
        )
        assert is_new_w is True and d_amt_weak.id != d_amt.id
        assert d_amt_weak.id in (d_amt.related_defect_ids or [])
        assert d_amt.id in (d_amt_weak.related_defect_ids or [])

        # 3. 强匹配合并（同指纹 + E1），并补充来自 tc2 的 2 条独立复现使之自动转 open
        d_merged, is_new_m = _upsert_case_defect(
            db,
            project_id="tqg", version_id=v1.id, requirement_id=None, test_case_id=tc2.id,
            title="金额计算错误", severity="major", defect_type="数据不一致",
            auto_confirm=True, steps=[], expected="100", actual="金额计算错误 90",
            root_cause="", evidence=["ev-amt-2"], repro_count=2, repro_total=2,
            source_kind="executable", created_by={}, assertion_id="E1",
            fingerprint=d_amt.fingerprint, is_verified=True,
            attempts=[
                {"attempt_id": "a-amt-2", "outcome": "failed", "assertion_id": "E1", "fingerprint": d_amt.fingerprint, "is_independent_repro": True, "is_verified": True, "evidence": ["ev-amt-2"]},
                {"attempt_id": "a-amt-3", "outcome": "failed", "assertion_id": "E1", "fingerprint": d_amt.fingerprint, "is_independent_repro": True, "is_verified": True, "evidence": ["ev-amt-3"]},
            ],
        )
        assert is_new_m is False and d_merged.id == d_amt.id
        assert d_merged.status == "open" and d_merged.repro_count == 3
        links = db.scalars(select(DefectCaseLinkRow).where(DefectCaseLinkRow.defect_id == d_amt.id)).all()
        assert {lk.test_case_id for lk in links} == {tc.id, tc2.id}

        vid, d_amt_id = v1.id, d_amt.id

    # 4. GET /observations -> 返回 3 条观察记录与 2 条关联用例
    obs_resp = client.get(f"/api/v1/projects/tqg/versions/{vid}/defects/{d_amt_id}/observations", headers=headers)
    assert obs_resp.status_code == 200, obs_resp.text
    obs_items = obs_resp.json()["items"]
    assert len(obs_items) == 3
    assert len(obs_resp.json()["linked_cases"]) == 2

    # 5. POST /split 拆分 1 条 -> 新缺陷生成，原缺陷降至 2 次命中并回退 pending_confirm
    split_resp = client.post(
        f"/api/v1/projects/tqg/versions/{vid}/defects/{d_amt_id}/split",
        headers=headers,
        json={"observation_ids": [obs_items[2]["id"]], "title": "拆分出的金额偏差"},
    )
    assert split_resp.status_code == 200, split_resp.text
    sj = split_resp.json()
    assert sj["new_defect"]["title"] == "拆分出的金额偏差"
    assert sj["new_defect"]["repro_count"] == 1
    assert sj["source_defect"]["repro_count"] == 2
    assert sj["source_defect"]["status"] == "pending_confirm"

    # 6. POST /unmerge 撤销合并剩余归并条目 -> 还原 1 条，原缺陷剩 1 条
    unmerge_resp = client.post(
        f"/api/v1/projects/tqg/versions/{vid}/defects/{d_amt_id}/unmerge",
        headers=headers,
        json={},
    )
    assert unmerge_resp.status_code == 200, unmerge_resp.text
    uj = unmerge_resp.json()
    assert len(uj["restored_defects"]) == 1
    assert uj["source_defect"]["repro_count"] == 1
    with session_scope() as db:
        rem = db.scalars(select(DefectObservationRow).where(DefectObservationRow.defect_id == d_amt_id)).all()
        assert len(rem) == 1


def test_aqa_extra_edges_fastpath_hash_mismatch_and_invalid_req_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, headers = _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        v1 = _make_version(db, "v1.0.0")
        req_a = _make_req(db, v1.id, "REQ-A", "A")
        tc_tamper = _make_case(db, v1.id, "TP-TQG-9001", "篡改检测", requirement_id=req_a.id, status="in_review")
        tc_fast = _make_case(db, v1.id, "TP-TQG-9002", "快通道缺陷", requirement_id=req_a.id, status="approved")
        sc_fast = _make_script(db, tc_fast, verification_status="product_defect")
        sc_fast.verification_note = "阶段5命中已知缺陷"
        tc_unv = _make_case(db, v1.id, "TP-TQG-9003", "试跑脚本", requirement_id=req_a.id, status="approved")
        _make_script(db, tc_unv, verification_status="unverified")
        t_bad = AgentTaskRow(project_id="tqg", version_id=v1.id, workflow="full_auto", status="running", created_by="admin")
        t_tmp = AgentTaskRow(project_id="tqg", version_id=v1.id, workflow="full_auto", status="running", created_by="admin")
        run_fp = _make_run(db, v1.id, build_id="b-fp")
        run_fp.status = "running"
        t_fp = AgentTaskRow(project_id="tqg", version_id=v1.id, workflow="test_execution", status="running")
        db.add_all([t_bad, t_tmp, t_fp])
        db.flush()
        vid, ra_id = v1.id, req_a.id
        tamper_id, fast_id, unv_id = tc_tamper.id, tc_fast.id, tc_unv.id
        t_bad_id, t_tmp_id, r_fp_id, t_fp_id = t_bad.id, t_tmp.id, run_fp.id, t_fp.id

    # 1. run_full_auto_pipeline 直接传入无效 requirement_ids -> 立即失败
    asyncio.run(
        wf_autopilot.run_full_auto_pipeline(
            t_bad_id, "tqg", vid, {"requirement_ids": ["missing-req-id"]}, None
        )
    )
    with session_scope() as db:
        tb = db.get(AgentTaskRow, t_bad_id)
        assert tb is not None and tb.status == "failed" and "missing-req-id" in (tb.error or "")

    # 2. reviewed_hashes 不一致（评审后预期被篡改）-> 阻止自动锁定
    monkeypatch.setattr(
        wf_autopilot.ProjectContextHub,
        "refresh_project_context",
        lambda *a, **k: {"refreshed": {}, "databases": [], "repos": []},
    )

    async def _fd(cid: str, *a: Any, **k: Any) -> None:
        wf_autopilot._finish_task(cid, "completed", {"created_case_ids": []})

    async def _fr_tamper(cid: str, *a: Any, **k: Any) -> None:
        wf_autopilot._finish_task(
            cid,
            "completed",
            {"passed_case_ids": [tamper_id], "reviewed_hashes": {tamper_id: "0000stalehash"}},
        )

    monkeypatch.setattr(wf_autopilot._wf_design, "run_case_design", _fd)
    monkeypatch.setattr(wf_autopilot._wf_review, "run_case_review", _fr_tamper)
    asyncio.run(
        wf_autopilot.run_full_auto_pipeline(
            t_tmp_id,
            "tqg",
            vid,
            {
                "requirement_ids": [ra_id],
                "run_rule_extraction": False,
                "run_case_review": True,
                "run_script_and_execute": False,
                "run_exploration": False,
                "generate_report": False,
            },
            None,
        )
    )
    with session_scope() as db:
        assert db.get(CaseRow, tamper_id).status == "in_review"  # type: ignore[union-attr]

    # 3. execution 快通道不虚构 max(2, ...) 且 unverified 试跑不计入门禁
    fake_rec = SimpleNamespace(
        id="exec-fp",
        project_id="tqg",
        kind="requirement",
        started_at=datetime.now(UTC).isoformat(),
        exit_code=1,
        outcomes=[
            TestOutcome(
                nodeid="test_tp_tqg_9002.py::test_fp",
                test_point_id="TP-TQG-9002",
                outcome="failed",
                duration_s=0.1,
                message="AssertionError: expected 200 got 500 [E1]",
                expectation_results=[{"expectation_id": "E1", "passed": False}],
            ),
            TestOutcome(
                nodeid="test_tp_tqg_9003.py::test_unv",
                test_point_id="TP-TQG-9003",
                outcome="passed",
                duration_s=0.1,
                expectation_results=[{"expectation_id": "E1", "passed": True}],
            ),
        ],
        summary={"passed": 1, "failed": 1, "error": 0, "skipped": 0},
    )
    monkeypatch.setattr(wf_execution, "_run_pytest_with_project_cfg", lambda *a, **k: fake_rec)
    asyncio.run(
        wf_execution.run_test_execution(t_fp_id, "tqg", vid, r_fp_id, [fast_id, unv_id], "requirement", False, None)
    )
    with session_scope() as db:
        defs = db.scalars(select(DefectRow).where(DefectRow.test_case_id == fast_id)).all()
        assert len(defs) == 1
        assert defs[0].repro_count == 1
        assert defs[0].status == "pending_confirm"
        res_unv = db.scalar(
            select(ResultRow).where(ResultRow.run_id == r_fp_id, ResultRow.test_case_id == unv_id)
        )
        assert res_unv is not None and res_unv.is_valid_for_gate is False

    # 4. 手动保存脚本写入 expected_hash 与 script_hash
    import aqa.api.routers.test_cases as r_tc

    monkeypatch.setattr(r_tc, "analyze_script", lambda *a, **k: SimpleNamespace(ok=True, assertions=[], errors=[]))
    save_resp = client.put(
        f"/api/v1/projects/tqg/versions/{vid}/test-cases/{fast_id}/script",
        headers=headers,
        json={
            "filename": "test_tp_tqg_9002.py",
            "source_code": "def test_tp_tqg_9002():\n    assert 1 == 1\n",
            "kind": "executable",
            "change_reason": "manual save",
        },
    )
    assert save_resp.status_code == 200, save_resp.text
    with session_scope() as db:
        saved_sc = db.get(ScriptRow, save_resp.json()["id"])
        assert saved_sc is not None and len(saved_sc.expected_hash) == 64 and len(saved_sc.script_hash) == 64



def test_scope_completion_does_not_double_count_missing_scripts():
    from aqa.quality_gates import scope_completion

    summary = {
        "planned": 8, "passed": 2, "failed": 1, "error": 1, "skipped": 1,
        "blocked": 1, "missing_script": 1, "stale_script": 1, "stale": 1, "unverified_script": 1,
    }
    assert scope_completion(summary) == {
        "planned": 8, "executed": 4, "passed": 2, "failed": 2,
        "blocked": 2, "skipped": 1, "pending": 1,
    }


def test_review_routes_ui_checks_and_rejects_descriptive_check_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_env(tmp_path, monkeypatch)
    with session_scope() as db:
        vid = _make_version(db, "1.0").id
        cid = _make_case(db, vid, "TP-TQG-0001", "页面校验", status="in_review").id
    tool = _make_submit_review_tool(
        task_id="review", project_id="tqg", project_code="TQG", version_id=vid,
        requirement_id=None, checklist_id=None, alias="mock", workflow="case_review",
        auto_fix=True, rule_code_to_id={}, default_module="", default_actor="",
        existing_repo_paths=[], ctx_state={}, review_saved={}, allowed_case_ids={cid},
    )
    exp = {"id": "E1", "check": "无横向溢出", "text": "375px 视口下无横向滚动"}
    data = {
        "summary": "核对页面",
        "items": [{"test_case_id": cid, "verdict": "needs_revision", "issues": [], "revised": {"expectations": [exp]}}],
        "missing_scenarios": [{"title": "提交成功", "dimension": "functional", "priority": "P1",
                               "kinds": ["api", "ui", "db"], "steps": ["点击提交"],
                               "expectations": [{"id": "E1", "check": "ui", "text": "显示成功提示"}]}],
    }
    assert asyncio.run(tool.handler(data))["is_error"]
    with session_scope() as db:
        assert len(db.scalars(select(CaseRow)).all()) == 1
        assert db.get(CaseRow, cid).regression_kind == "api"
    exp["check"] = "ui"
    assert not asyncio.run(tool.handler(data)).get("is_error")
    with session_scope() as db:
        cases = db.scalars(select(CaseRow)).all()
        assert len(cases) == 2
        assert all(c.regression_kind == "ui" and c.expectations[0]["check"] == "ui" for c in cases)
