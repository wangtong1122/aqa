"""AQA-08/20 录屏留存/清理、受控产物与离线 Trace 解析、证据摘要、一键复现，以及 AQA-10 缓存复用/并发/冒烟/预算截断测试。"""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aqa.agent.runner import AgentResult
from aqa.api.app import create_app
from aqa.config import AuthConfig, EnvironmentConfig, ProjectConfig, RepoConfig, workspace_root
from aqa.context.hub import ProjectContextHub
from aqa.db.session import init_db, reset_engine, session_scope
from aqa.db.tables import (
    AgentTaskRow,
    DefectObservationRow,
    DefectRow,
    ProjectRow,
    RequirementRow,
    VersionRow,
)
from aqa.db.tables import (
    TestCaseRow as CaseRow,
)
from aqa.db.tables import (
    TestRunRow as RunRow,
)
from aqa.db.tables import (
    TestScriptRow as ScriptRow,
)
from aqa.exploration import BrowserExplorerSession
from aqa.quality_gates import compute_script_hash, effective_expected_hash
from aqa.workflows import autopilot as wf_autopilot
from aqa.workflows import design as wf_design
from aqa.workflows import execution as wf_execution
from aqa.workflows import exploration as wf_exploration
from aqa.workflows import rules as wf_rules
from aqa.workflows.runtime_bridge import _finish_task
from tests.helpers import seed_demo_projects


def _boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, dict[str, str], str]:
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("AQA_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("AQA_DATABASE_URL", f"sqlite:///{tmp_path / 'ev.db'}")
    monkeypatch.setenv("AQA_SEED_DEMO", "0")
    reset_engine()
    init_db()
    with session_scope() as db:
        seed_demo_projects(db)
    client = TestClient(create_app())
    tok = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@123456"}).json()["access_token"]
    return client, {"Authorization": f"Bearer {tok}"}, tok


def _make_sample_trace_zip(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先记录成功点击，再让读取结果超时，用两个不同的 callId 检查失败能否定位到第二个操作。
    trace_lines = [
        json.dumps({"type": "before", "callId": "c1", "apiName": "page.click", "params": {"selector": "#submit"}, "startTime": 100}),
        json.dumps({"type": "after", "callId": "c1", "endTime": 145}),
        json.dumps({"type": "before", "callId": "c2", "apiName": "locator.innerText", "params": {"selector": "#msg"}, "startTime": 150}),
        json.dumps({"type": "after", "callId": "c2", "endTime": 210, "error": {"message": "Timeout"}}),
    ]
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("trace.trace", "\n".join(trace_lines) + "\n")
        zf.writestr("trace.network", "")


def test_video_keep_on_fail_and_prune_on_pass(tmp_path: Path) -> None:
    """AQA-08: 失败/异常会话保留 WebM，通过会话自动清理并标记 pruned。"""
    proj = ProjectConfig(
        id="vp",
        code="VP",
        name="VP",
        repos=[RepoConfig(name="r", path=tmp_path)],
        environment=EnvironmentConfig(base_urls={"web": "http://127.0.0.1:9"}),
        auth=AuthConfig(strategy="static_token"),
    )
    # 1. keep_video=False -> 清理
    d1 = tmp_path / "s_pass"
    sess_pass = BrowserExplorerSession(proj, "web", d1, record_video=True)
    vp1 = d1 / "videos" / "a.webm"
    vp1.parent.mkdir(parents=True, exist_ok=True)
    vp1.write_bytes(b"WEBM-PASS")
    sess_pass._recorded_video_paths[vp1] = 1
    sess_pass.close(keep_video=False)
    assert not vp1.exists()
    assert sess_pass.artifacts_meta["videos"][0]["status"] == "pruned"

    # 2. keep_video=True -> 保留并写入 sha256
    d2 = tmp_path / "s_fail"
    sess_fail = BrowserExplorerSession(proj, "web", d2, record_video=True)
    vp2 = d2 / "videos" / "b.webm"
    vp2.parent.mkdir(parents=True, exist_ok=True)
    vp2.write_bytes(b"WEBM-FAIL-DATA")
    sess_fail._recorded_video_paths[vp2] = 1
    sess_fail.close(keep_video=True)
    assert vp2.exists()
    assert sess_fail.artifacts_meta["videos"][0]["status"] == "available"
    assert len(sess_fail.artifacts_meta["videos"][0]["sha256"]) == 64


def test_artifacts_path_traversal_trace_info_evidence_summary_and_reproduce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AQA-08/20: 路径穿越拦截 400、query token 访问、离线 trace.zip 解析、证据摘要与一键复现。"""
    client, headers, tok = _boot(tmp_path, monkeypatch)

    with session_scope() as db:
        db.add(ProjectRow(id="artp", code="ART", name="产物测试"))
        v = VersionRow(project_id="artp", name="v1", status="active", is_baseline=False)
        db.add(v)
        db.flush()
        vid = v.id
        tc = CaseRow(
            project_id="artp",
            version_id=vid,
            code="TP-ART-0001",
            title="提交失败",
            dimension="functional",
            priority="P0",
            kinds=["ui"],
            surfaces=["web"],
            actor="u1",
            actors=["u1"],
            steps=["点击提交"],
            expectations=[{"id": "E1", "check": "ok", "text": "成功"}],
            status="approved",
            version=1,
        )
        tc.locked_hash = effective_expected_hash(tc)
        db.add(tc)
        db.flush()
        src = "TEST_POINT_ID = 'TP-ART-0001'\ndef test_x():\n    assert False\n"
        db.add(
            ScriptRow(
                test_case_id=tc.id,
                version=1,
                test_case_version=1,
                kind="executable",
                filename="test_art.py",
                source_code=src,
                expected_hash=tc.locked_hash,
                script_hash=compute_script_hash(src),
                verification_status="product_defect",
            )
        )
        run = RunRow(
            project_id="artp",
            version_id=vid,
            build_id="b-1",
            kind="requirement",
            scope={"exec_run_id": "RUN-ART-1"},
            status="completed",
        )
        db.add(run)
        db.flush()
        d = DefectRow(
            code="DEF-0001",
            project_id="artp",
            version_id=vid,
            test_case_id=tc.id,
            source_run_id=run.id,
            title="提交报错",
            status="open",
            expected="200",
            actual="500",
            root_cause="疑似空指针",
            evidence=["run:RUN-ART-1"],
        )
        db.add(d)
        db.flush()
        did = d.id

    rdir = workspace_root() / "artp" / "runs" / "RUN-ART-1"
    (rdir / "evidence").mkdir(parents=True, exist_ok=True)
    shot = rdir / "evidence" / "screenshot-1.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n")
    vid_file = rdir / "videos" / "fail.webm"
    vid_file.parent.mkdir(parents=True, exist_ok=True)
    vid_file.write_bytes(b"WEBM")
    trace_file = rdir / "evidence" / "trace-1.zip"
    _make_sample_trace_zip(trace_file)
    secret_outside = tmp_path / "secret.txt"
    secret_outside.write_text("TOPSECRET", encoding="utf-8")

    # 1. 未鉴权 401（使用无 Cookie 独立客户端）
    anon_client = TestClient(create_app())
    assert anon_client.get("/api/v1/projects/artp/artifacts/run/RUN-ART-1/evidence/screenshot-1.png").status_code == 401

    # 2. query ?token= 读取截图成功（无 Cookie 客户端）
    r_img = anon_client.get(f"/api/v1/projects/artp/artifacts/run/RUN-ART-1/evidence/screenshot-1.png?token={tok}")
    assert r_img.status_code == 200
    assert r_img.headers["content-type"].startswith("image/png")

    # 3. 路径穿越（URL 编码 %2e%2e 与反斜杠）必须返回 400
    r_trav1 = client.get("/api/v1/projects/artp/artifacts/run/RUN-ART-1/%2e%2e/%2e%2e/secret.txt", headers=headers)
    assert r_trav1.status_code == 400
    r_trav2 = client.get("/api/v1/projects/artp/artifacts/run/%2e%2e/secret.txt", headers=headers)
    assert r_trav2.status_code == 400

    # 4. 离线 trace.zip 解析
    r_tr = client.get("/api/v1/projects/artp/artifacts/trace-info/RUN-ART-1/evidence/trace-1.zip", headers=headers)
    assert r_tr.status_code == 200
    tr_data = r_tr.json()
    assert tr_data["ok"] is True
    assert tr_data["event_count"] == 2
    assert tr_data["events"][0]["api_name"] == "page.click"
    assert tr_data["download_url"].endswith("/evidence/trace-1.zip")

    # 5. 首屏证据摘要
    r_sum = client.get(f"/api/v1/projects/artp/versions/{vid}/defects/{did}/evidence-summary", headers=headers)
    assert r_sum.status_code == 200
    es = r_sum.json()
    assert es["root_cause_is_speculative"] is True
    kinds = {a["kind"] for a in es["artifacts"] if a["status"] == "available"}
    assert {"screenshot", "video", "trace"}.issubset(kinds)
    assert es["first_failed_assertion"] is not None

    # 6. 一键复现
    r_rep = client.post(
        f"/api/v1/projects/artp/versions/{vid}/defects/{did}/reproduce",
        headers=headers,
        json={"build_id": "b-1", "auto_diagnose": False},
    )
    assert r_rep.status_code == 200
    assert r_rep.json()["status"] == "queued"
    with session_scope() as db:
        assert db.get(AgentTaskRow, r_rep.json()["task_id"]).status == "queued"
    assert r_rep.json()["run_id"]

    # 7. 项目 record_video_on_failure 开关读写
    r_upd = client.put("/api/v1/projects/artp", headers=headers, json={"record_video_on_failure": False})
    assert r_upd.status_code == 200
    assert r_upd.json()["record_video_on_failure"] is False


def test_defect_evidence_keeps_all_executions_and_identifies_duplicate_screenshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, headers, _ = _boot(tmp_path, monkeypatch)
    with session_scope() as db:
        db.add(ProjectRow(id="shop", code="SHOP", name="商店"))
        version = VersionRow(project_id="shop", name="v1")
        db.add(version)
        db.flush()
        case = CaseRow(project_id="shop", version_id=version.id, code="TP-1", title="结算")
        run = RunRow(project_id="shop", version_id=version.id, kind="requirement", scope={"exec_run_id": "R1"})
        db.add_all([case, run])
        db.flush()
        defect = DefectRow(
            project_id="shop", version_id=version.id, code="DEF-1", title="结算失败",
            source_run_id=run.id, test_case_id=case.id, evidence=["run:R1", "run:R1/shot.png"],
        )
        db.add(defect)
        db.flush()
        url = f"/api/v1/projects/shop/versions/{version.id}/defects/{defect.id}/evidence-summary"
        for idx in (3, 5, 2, 1, 4):
            rid = f"R{idx}"
            outcome = "passed" if idx == 5 else "failed"
            db.add(DefectObservationRow(
                defect_id=defect.id, attempt_id=rid, run_id=run.id, outcome=outcome,
                evidence=[f"run:{rid}", "shot.png", "page.webm", "trace.zip"],
            ))
            folder = workspace_root() / "shop" / "runs" / rid
            folder.mkdir(parents=True)
            (folder / "shot.png").write_bytes(b"same" if idx < 5 else b"different")
            (folder / "page.webm").write_bytes(b"video")
            (folder / "trace.zip").write_bytes(b"trace")
            (folder / "other.png").write_bytes(b"other test case")
            record = {
                "id": rid, "project": "shop", "kind": "repro", "started_at": f"2026-01-01T00:00:0{idx}Z",
                "outcomes": [
                    {"nodeid": "test_one", "test_point_id": "TP-1", "outcome": outcome,
                     "evidence": ["shot.png", "page.webm", "trace.zip"]},
                    {"nodeid": "test_two", "test_point_id": "TP-2", "outcome": "failed", "evidence": ["other.png"]},
                ],
            }
            (folder / "run.json").write_text(json.dumps(record), encoding="utf-8")

    response = client.get(url, headers=headers)
    assert response.status_code == 200
    summary = response.json()
    assert [s["source"] for s in summary["sources"]] == [f"run:R{i}" for i in range(5, 0, -1)]
    assert [s["outcome"] for s in summary["sources"]] == ["passed"] + ["failed"] * 4
    assert summary["sources"][-1]["kind"] == "requirement"
    assert len(summary["artifacts"]) == 15
    shots = [a for a in summary["artifacts"] if a["kind"] == "screenshot"]
    assert len(shots) == 5
    assert len({a["url"] for a in shots}) == 5
    assert len({a["sha256"] for a in shots}) == 2
    assert all(a["name"] == "shot.png" for a in shots)


def test_scheduling_cache_reuse_parallel_budget_smoke_and_critic_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AQA-10: 上下文默认复用缓存、全局 target_cases 拆分、并发设计、前置冒烟 ttfr_ms、预算截断与独立 critic_status。"""
    _boot(tmp_path, monkeypatch)

    # 1. hub.refresh_project_context 默认 force_refresh=False
    seen_force: list[bool] = []
    from aqa.context import hub as hub_mod

    monkeypatch.setattr(
        hub_mod,
        "collect_repo_code_map",
        lambda **kw: (seen_force.append(bool(kw.get("force_refresh"))), {"backend_apis_count": 2, "frontend_routes_count": 1, "cache_hits": 1})[1],
    )
    monkeypatch.setattr(hub_mod, "collect_project_db_schemas", lambda **kw: [])
    with session_scope() as db:
        db.add(ProjectRow(id="schp", code="SCH", name="调度测试"))
        v = VersionRow(project_id="schp", name="v1", status="active", is_baseline=False)
        db.add(v)
        db.flush()
        vid = v.id
        r1 = RequirementRow(project_id="schp", version_id=vid, code="R1", title="需求1", status="active")
        r2 = RequirementRow(project_id="schp", version_id=vid, code="R2", title="需求2", status="active")
        r3 = RequirementRow(project_id="schp", version_id=vid, code="R3", title="需求3", status="active")
        db.add_all([r1, r2, r3])
        tc = CaseRow(
            project_id="schp",
            version_id=vid,
            code="TP-SCH-0001",
            title="已有合格用例",
            dimension="functional",
            priority="P0",
            kinds=["api"],
            surfaces=["api"],
            actor="u1",
            actors=["u1"],
            steps=["call"],
            expectations=[{"id": "E1", "check": "ok", "text": "ok"}],
            status="approved",
            version=1,
        )
        tc.locked_hash = effective_expected_hash(tc)
        db.add(tc)
        db.flush()
        src = "TEST_POINT_ID = 'TP-SCH-0001'\ndef test_s():\n    assert True\n"
        db.add(
            ScriptRow(
                test_case_id=tc.id,
                version=1,
                test_case_version=1,
                kind="executable",
                filename="test_s.py",
                source_code=src,
                expected_hash=tc.locked_hash,
                script_hash=compute_script_hash(src),
                verification_status="passed",
            )
        )
        master = AgentTaskRow(project_id="schp", version_id=vid, workflow="full_auto", status="running", payload={})
        db.add(master)
        db.flush()
        mid = master.id

    st_default = ProjectContextHub.refresh_project_context("schp")
    assert seen_force == [False]
    assert st_default["refreshed"]["cache_hit"] is True

    # 2. run_full_auto_pipeline：并发 + 全局 target_cases=9 -> 每需求 3 + 前置冒烟 ttfr_ms + force_refresh=False
    monkeypatch.setattr(wf_autopilot, "load_models", lambda: SimpleNamespace(model_for=lambda _w, _m=None: "mock-m"))
    ctx_calls: list[bool] = []
    monkeypatch.setattr(
        ProjectContextHub,
        "refresh_project_context",
        classmethod(lambda cls, pid, dbs=None, cm=True, force_refresh=False: (ctx_calls.append(force_refresh), {"refreshed": {"cache_hit": True, "backend_apis_count": 1, "frontend_routes_count": 0}, "repos": [], "databases": []})[1]),
    )
    design_targets: list[int] = []
    active_cnt = 0
    peak_cnt = 0
    parallel_start = asyncio.Barrier(2)
    finished = set()
    pools = set()
    limits = []

    async def _fake_design(child_id: str, pid: str, vid_: str, req_id: str | None, dims: list[str], target: int, model: str | None, **_kw: Any) -> None:
        nonlocal active_cnt, peak_cnt
        assert finished == {"smoke", "rules"}
        limits.append(_kw["case_design_concurrency"])
        pools.add(_kw["shared_slots"])
        design_targets.append(target)
        active_cnt += 1
        peak_cnt = max(peak_cnt, active_cnt)
        await asyncio.sleep(0.05)
        active_cnt -= 1
        _finish_task(child_id, "completed", {"created_case_ids": [], "critic_status": "failed", "critic_error": "boom"})

    async def _fake_rules(child_id: str, *_a: Any, **_kw: Any) -> None:
        await asyncio.wait_for(parallel_start.wait(), timeout=3)
        finished.add("rules")
        _finish_task(child_id, "completed", {"rules_created": [], "rules_updated": [], "contracts_saved": []})

    exec_calls: list[tuple[str, bool]] = []

    async def _fake_exec(child_id: str, pid: str, vid_: str, rid: str, cids: list[str], kind: str, auto_diag: bool, model: str | None) -> None:
        if not auto_diag:
            await asyncio.wait_for(parallel_start.wait(), timeout=3)
            finished.add("smoke")
        exec_calls.append((rid, auto_diag))
        _finish_task(child_id, "completed", {"run_id": rid, "failed": 0, "defects": []})

    monkeypatch.setattr(wf_design, "run_case_design", _fake_design)
    monkeypatch.setattr(wf_rules, "run_rule_extraction", _fake_rules)
    monkeypatch.setattr(wf_execution, "run_test_execution", _fake_exec)

    asyncio.run(
        wf_autopilot.run_full_auto_pipeline(
            mid,
            "schp",
            vid,
            {
                "target_cases": 9,
                "req_concurrency": 3,
                "case_design_concurrency": 2,
                "run_smoke_first": True,
                "run_case_review": False,
                "run_exploration": False,
                "generate_report": False,
                "force_refresh_context": False,
            },
            None,
        )
    )
    assert ctx_calls == [False]
    assert design_targets == [3, 3, 3]
    assert peak_cnt == 2 and len(pools) == 1
    assert limits == [2, 2, 2]
    assert any(auto_diag is False for _, auto_diag in exec_calls)
    with session_scope() as db:
        m_row = db.get(AgentTaskRow, mid)
        assert m_row is not None
        assert m_row.status == "completed"
        assert m_row.result["smoke_run_id"] is not None
        assert isinstance(m_row.result["ttfr_ms"], int) and m_row.result["ttfr_ms"] >= 0
        s3_metrics = m_row.result["stages"][2]["metrics"]
        assert len(s3_metrics["critic_statuses"]) == 3
        assert all(cs["critic_status"] == "failed" for cs in s3_metrics["critic_statuses"])

    # 3. 预算截断：budget_minutes=0 跳过 Stage 5/6/7a 且 budget_exhausted=True
    with session_scope() as db:
        m2 = AgentTaskRow(project_id="schp", version_id=vid, workflow="full_auto", status="running", payload={})
        db.add(m2)
        db.flush()
        m2_id = m2.id
    exp_called: list[bool] = []
    monkeypatch.setattr(wf_exploration, "run_exploration", lambda *_a, **_k: exp_called.append(True))
    exec_calls.clear()
    asyncio.run(
        wf_autopilot.run_full_auto_pipeline(
            m2_id,
            "schp",
            vid,
            {
                "budget_minutes": 0,
                "run_rule_extraction": False,
                "run_case_review": False,
                "run_script_and_execute": True,
                "run_exploration": True,
                "generate_report": False,
            },
            None,
        )
    )
    assert exec_calls == []
    assert exp_called == []
    with session_scope() as db:
        m2_row = db.get(AgentTaskRow, m2_id)
        assert m2_row is not None
        assert m2_row.result["budget_exhausted"] is True

    # 4. AgentResult 存在性（冒烟校验 design critic 字段）
    assert AgentResult(task_id="t1", model="m1", status="failed", errors=["e"]).status == "failed"
