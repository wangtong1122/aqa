"""测试盲评导出/导入、计分卡汇总，以及关键 MCP 工具的校验逻辑。"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from aqa.eval import build_scorecard, export_blind_review, import_blind_review
from aqa.models import (
    DefectCandidate,
    DefectStatus,
    Expectation,
    TestPoint,
    TestPointStatus,
    TriageCategory,
    TriageRecord,
)
from aqa.store import Store


def _seed_tp(store: Store, tp_id: str, model: str, label: str = "T1-r1") -> TestPoint:
    tp = TestPoint(
        id=tp_id,
        project=store.project,
        title=f"{model} 生成的测试点 {tp_id}",
        feature="权限",
        actor="pm_lin",
        priority="P0",
        kinds=["api", "permission"],
        steps=["GET /api/x"],
        expectations=[Expectation(id="E1", check="api", text="返回 403", key_values=["403"])],
        status=TestPointStatus.IN_REVIEW,
        created_by={"task_id": f"TASK-{tp_id}", "model": model, "label": label, "workflow": "case_design"},
    )
    return store.save_tp_new_version(tp)


def test_blind_review_and_scorecard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQA_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("AQA_HOME", str(tmp_path))
    store = Store("finops", root=tmp_path / "workspace")

    _seed_tp(store, "TP-FINOPS-0001", "glm-5.1")
    _seed_tp(store, "TP-FINOPS-0002", "glm-5.1")
    _seed_tp(store, "TP-FINOPS-0003", "glm-5.2")
    _seed_tp(store, "TP-FINOPS-0004", "glm-5.2")

    csv_path, md_path, map_path, count = export_blind_review("finops", seed=42)
    assert count == 4 and csv_path.exists() and md_path.exists() and map_path.exists()
    # 盲评 CSV 不得泄露模型名称（去掉演示标题中的模型名检验：检查没有 model 列）
    rows = list(csv.DictReader(csv_path.open("r", encoding="utf-8-sig")))
    assert "model" not in rows[0]

    mapping = json.loads(map_path.read_text(encoding="utf-8"))["items"]
    for r in rows:
        m = mapping[r["review_id"]]["model"]
        if m == "glm-5.1":
            r["verdict"] = "有效-直接采纳"
            r["expectation_ok"] = "是"
        else:
            r["verdict"] = "无价值" if r["review_id"].endswith("1") or r["review_id"].endswith("2") else "有效-小改"
            r["expectation_ok"] = "否" if r["verdict"] == "无价值" else "是"

    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    res = import_blind_review("finops", csv_path, reviewer="qa_chen", apply=True)
    assert res["by_model"]["glm-5.1"]["valid_rate"] == 1.0
    assert res["by_model"]["glm-5.1"]["expectation_ok_rate"] == 1.0
    assert store.get_tp("TP-FINOPS-0001").status == TestPointStatus.APPROVED
    assert store.get_tp("TP-FINOPS-0001").locked_hash is not None

    # 补充会话、脚本生成报告、分诊、缺陷、用量，测试计分卡汇总
    sdir = store.session_dir("TASK-1")
    (sdir / "summary.json").write_text(
        json.dumps({"task_id": "TASK-1", "model": "glm-5.1", "status": "completed", "num_turns": 12, "duration_ms": 15000, "guard_denials": []}),
        encoding="utf-8",
    )
    rep_dir = store.path("reports")
    rep_dir.mkdir(parents=True, exist_ok=True)
    (rep_dir / "script_generation-R1.json").write_text(
        json.dumps({"model": "glm-5.1", "tasks": [{"test_point_id": "TP-FINOPS-0001", "first_pass": True, "pass_round": 1}]}),
        encoding="utf-8",
    )
    store.save_triage(
        TriageRecord(
            id="TRI-1", project="finops", run_id="RUN-1", test_point_id="TP-FINOPS-0001",
            category=TriageCategory.SCRIPT_ISSUE, reasoning="按钮文案变了", healed=True, healed_script_version=2,
            created_by={"model": "glm-5.1"},
        )
    )
    store.save_defect(
        DefectCandidate(
            id="DEF-1", project="finops", title="越权", test_point_id="TP-FINOPS-0001", steps=["GET"],
            expected="403", actual="200", source_run_id="RUN-1", status=DefectStatus.CONFIRMED,
            created_by={"model": "glm-5.1"},
        )
    )
    usage_log = tmp_path / "usage.jsonl"
    usage_log.write_text(
        json.dumps({"project": "finops", "model_alias": "glm-5.1", "input_tokens": 12000, "output_tokens": 3500}) + "\n",
        encoding="utf-8",
    )

    scores, out_md = build_scorecard("finops", usage_log=usage_log)
    glm51 = next(s for s in scores if s.model == "glm-5.1")
    assert glm51.hard_gate_passed is True
    assert glm51.weighted_score == 100.0
    assert glm51.input_tokens == 12000 and glm51.output_tokens == 3500
    assert out_md.exists() and "glm-5.1" in out_md.read_text(encoding="utf-8")


async def test_mcp_tools_design_script_heal_and_triage(tmp_path: Path) -> None:
    from aqa.agent.tools import ToolContext, design_tools, script_tools
    from aqa.config import Account, EnvironmentConfig, ProjectConfig, RepoConfig
    from aqa.models import RunRecord, TestOutcome

    proj = ProjectConfig(
        id="demo",
        code="DEMO",
        name="Demo",
        repos=[RepoConfig(name="r", path=tmp_path)],
        environment=EnvironmentConfig(base_urls={"api": "http://127.0.0.1:9999"}),
        accounts=[Account(alias="pm_lin", role="PROJ_MGR")],
    )
    store = Store("demo", root=tmp_path / "ws")
    work = tmp_path / "work"
    work.mkdir()

    ctx = ToolContext(project=proj, store=store, workdir=work, task_id="T1", workflow="case_design", model="glm-5.1")
    dtools = {t.name: t.handler for t in design_tools(ctx)}

    # 未知账号被拒绝
    bad_res = await dtools["save_test_points"](
        {
            "test_points": [
                {
                    "title": "坏账号",
                    "priority": "P0",
                    "kinds": ["api"],
                    "actor": "nobody",
                    "steps": ["GET /x"],
                    "expectations": [{"id": "E1", "check": "api", "text": "403", "key_values": ["403"]}],
                }
            ]
        }
    )
    assert bad_res.get("is_error") is True

    # 合法账号保存成功并自动编号
    ok_res = await dtools["save_test_points"](
        {
            "test_points": [
                {
                    "title": "项目经理不可看单价",
                    "priority": "P0",
                    "kinds": ["api", "permission"],
                    "actor": "pm_lin",
                    "steps": ["GET /rate"],
                    "expectations": [{"id": "E1", "check": "api", "text": "返回 403", "key_values": ["403"]}],
                }
            ]
        }
    )
    assert not ok_res.get("is_error")
    tp_id = ctx.saved_test_points[0]
    assert tp_id == "TP-DEMO-0001"
    store.approve_tp(tp_id, reviewer="qa")

    # 脚本生成提交：必须先运行过，且通过断言守卫
    script_ctx = ToolContext(
        project=proj, store=store, workdir=work, task_id="T2", workflow="script_generation", model="glm-5.1", allowed_tp_ids={tp_id}
    )
    script_handlers = {t.name: t.handler for t in script_tools(script_ctx, heal_mode=False)}
    script_file = work / "test_tp_demo_0001.py"
    script_file.write_text(
        'from aqa.runtime import check\nTEST_POINT_ID = "TP-DEMO-0001"\ndef test_a(api):\n    r = api().get("/x")\n    check("E1", r.status_code, "==", 403)\n',
        encoding="utf-8",
    )
    # 未运行就提交 -> 拒绝
    r_unrun = await script_handlers["submit_script"]({"test_point_id": tp_id, "file": script_file.name, "verdict": "passed"})
    assert r_unrun.get("is_error") is True

    # 模拟一次通过的运行记录后提交 -> 接受
    script_ctx.run_history[str(script_file.resolve())] = [
        RunRecord(
            id="RUN-1", project="demo", kind="script_trial",
            outcomes=[TestOutcome(nodeid="test_a", test_point_id=tp_id, outcome="passed")], exit_code=0,
        )
    ]
    r_sub = await script_handlers["submit_script"]({"test_point_id": tp_id, "file": script_file.name, "verdict": "passed"})
    assert not r_sub.get("is_error")
    assert script_ctx.submitted[tp_id] == 1

    # 失败诊断自愈：如果把 == 403 改成 in [403, 200] -> submit_heal 拒绝！
    triage_ctx = ToolContext(
        project=proj, store=store, workdir=work, task_id="T3", workflow="failure_triage", model="glm-5.1",
        current_run_id="RUN-FAIL", allowed_tp_ids={tp_id},
    )
    triage_handlers = {t.name: t.handler for t in script_tools(triage_ctx, heal_mode=True)}
    script_file.write_text(
        'from aqa.runtime import check\nTEST_POINT_ID = "TP-DEMO-0001"\ndef test_a(api):\n    r = api().get("/x")\n    check("E1", r.status_code, "in", [403, 401])\n',
        encoding="utf-8",
    )
    triage_ctx.run_history[str(script_file.resolve())] = script_ctx.run_history[str(script_file.resolve())]
    r_bad_heal = await triage_handlers["submit_heal"]({"test_point_id": tp_id, "file": script_file.name, "reason": "放宽断言"})
    assert r_bad_heal.get("is_error") is True
    assert "断言被修改" in r_bad_heal["content"][0]["text"]

    # 未自愈成功不能记为 script_issue
    r_bad_tri = await triage_handlers["record_triage"]({"test_point_id": tp_id, "category": "script_issue", "reasoning": "未修"})
    assert r_bad_tri.get("is_error") is True

    # 归类为 expectation_outdated 成功
    r_ok_tri = await triage_handlers["record_triage"](
        {"test_point_id": tp_id, "category": "expectation_outdated", "reasoning": "需求改了"}
    )
    assert not r_ok_tri.get("is_error")
    assert triage_ctx.triage[tp_id] == "expectation_outdated"
