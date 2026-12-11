"""平台能力即工具：通过 SDK 进程内 MCP Server 暴露给 Agent（工具名前缀 mcp__aqa__）。

工具在 Agent 进程之外的平台进程里执行，因此可以安全地持有凭证主密钥、只读库 DSN；
Agent 只能拿到经过脱敏和校验的结果。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool
from pydantic import ValidationError

from aqa.config import ProjectConfig
from aqa.execution import format_run_for_agent, run_pytest
from aqa.guard.assertions import analyze_script, compare_for_heal
from aqa.guard.sql import UnsafeSqlError
from aqa.models import (
    DefectCandidate,
    DefectStatus,
    RequirementQuestion,
    RunRecord,
    ScriptManifest,
    TestPoint,
    TestPointStatus,
    TriageCategory,
    TriageRecord,
)
from aqa.runtime.db import ReadonlyDB
from aqa.store import Store, new_id


@dataclass
class ToolContext:
    project: ProjectConfig
    store: Store
    workdir: Path
    task_id: str
    workflow: str
    model: str
    label: str = ""
    # 运行期状态
    saved_test_points: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    run_history: dict[str, list[RunRecord]] = field(default_factory=dict)
    submitted: dict[str, int] = field(default_factory=dict)
    healed: dict[str, int] = field(default_factory=dict)
    defects: list[str] = field(default_factory=list)
    triage: dict[str, str] = field(default_factory=dict)
    current_run_id: str | None = None
    allowed_tp_ids: set[str] | None = None

    @property
    def created_by(self) -> dict[str, str]:
        return {"task_id": self.task_id, "workflow": self.workflow, "model": self.model, "label": self.label}


def _text(payload: Any, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        out["is_error"] = True
    return out


def _resolve_in_workdir(ctx: ToolContext, raw: str) -> Path:
    p = Path(raw)
    if not p.is_absolute():
        p = ctx.workdir / p
    p = p.resolve()
    p.relative_to(ctx.workdir.resolve())  # 越界会抛 ValueError
    return p


def _tp_id_in_source(source: str) -> str | None:
    m = re.search(r"^TEST_POINT_ID\s*=\s*[\"']([^\"']+)[\"']", source, re.MULTILINE)
    return m.group(1) if m else None


# ---------------------------------------------------------------- 通用工具


def common_tools(ctx: ToolContext) -> list[Any]:
    db = ReadonlyDB(ctx.project)

    @tool("list_accounts", "列出本项目可用的测试账号（别名、角色、说明、非敏感属性）。凭证由平台托管，不会返回。", {})
    async def list_accounts(args: dict[str, Any]) -> dict[str, Any]:
        return _text([a.public_view() for a in ctx.project.accounts])

    @tool("list_databases", "列出可查询的只读数据库及说明。", {})
    async def list_databases(args: dict[str, Any]) -> dict[str, Any]:
        return _text(db.describe())

    @tool(
        "query_readonly_db",
        "在只读数据库上执行单条 SELECT / SHOW / DESCRIBE / EXPLAIN（自动追加 LIMIT），用于了解表结构和真实数据。",
        {"type": "object", "properties": {"database": {"type": "string"}, "sql": {"type": "string"}}, "required": ["database", "sql"]},
    )
    async def query_readonly_db(args: dict[str, Any]) -> dict[str, Any]:
        try:
            rows = db.query(args["database"], args["sql"])
        except UnsafeSqlError as exc:
            return _text(f"SQL 被只读守卫拒绝：{exc}", is_error=True)
        except Exception as exc:  # noqa: BLE001
            return _text(f"查询失败：{type(exc).__name__}: {str(exc)[:500]}", is_error=True)
        return _text({"rows": rows[:100], "row_count": len(rows), "truncated": len(rows) > 100})

    return [list_accounts, list_databases, query_readonly_db]


# ---------------------------------------------------------------- W1 测试设计

TP_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "test_points": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "feature": {"type": "string"},
                    "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                    "kinds": {"type": "array", "items": {"type": "string", "enum": ["api", "ui", "db", "permission"]}},
                    "actor": {"type": "string"},
                    "preconditions": {"type": "array", "items": {"type": "string"}},
                    "steps": {"type": "array", "items": {"type": "string"}},
                    "expectations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "check": {"type": "string", "enum": ["api", "ui", "db", "permission"]},
                                "text": {"type": "string"},
                                "key_values": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["id", "check", "text"],
                        },
                    },
                    "trace": {
                        "type": "object",
                        "properties": {"docs": {"type": "array", "items": {"type": "string"}}, "code": {"type": "array", "items": {"type": "string"}}},
                    },
                    "rationale": {"type": "string"},
                },
                "required": ["title", "priority", "kinds", "actor", "steps", "expectations"],
            },
        }
    },
    "required": ["test_points"],
}


def design_tools(ctx: ToolContext) -> list[Any]:
    @tool(
        "list_existing_test_points",
        "列出本项目已有的测试点（编号、状态、优先级、标题），用于避免重复设计。可按关键字过滤。",
        {"type": "object", "properties": {"keyword": {"type": "string"}}},
    )
    async def list_existing(args: dict[str, Any]) -> dict[str, Any]:
        kw = (args.get("keyword") or "").strip()
        items = [
            {"id": tp.id, "status": tp.status.value, "priority": tp.priority, "feature": tp.feature, "title": tp.title}
            for tp in ctx.store.list_tps()
            if not kw or kw in tp.title or kw in tp.feature
        ]
        return _text(items[:300])

    @tool(
        "save_test_points",
        "保存一批测试点（每批最多 10 条），状态为待审核。编号由平台分配。返回每条的编号或校验错误。",
        TP_INPUT_SCHEMA,
    )
    async def save_test_points(args: dict[str, Any]) -> dict[str, Any]:
        results = []
        aliases = {a.alias for a in ctx.project.accounts}
        for idx, raw in enumerate(args.get("test_points") or []):
            if raw.get("actor") not in aliases:
                results.append({"index": idx, "error": f"actor {raw.get('actor')!r} 不是已登记账号，可用: {sorted(aliases)}"})
                continue
            try:
                tp = TestPoint.model_validate(
                    {
                        **{k: v for k, v in raw.items() if k in TestPoint.model_fields},
                        "id": ctx.store.next_tp_id(ctx.project.code),
                        "project": ctx.project.id,
                        "status": TestPointStatus.IN_REVIEW,
                        "created_by": ctx.created_by,
                    }
                )
            except ValidationError as exc:
                results.append({"index": idx, "title": raw.get("title"), "error": exc.errors(include_url=False)})
                continue
            tp = ctx.store.save_tp_new_version(tp)
            ctx.saved_test_points.append(tp.id)
            results.append({"index": idx, "id": tp.id, "title": tp.title})
        has_error = any("error" in r for r in results)
        return _text({"saved": [r for r in results if "id" in r], "errors": [r for r in results if "error" in r]}, is_error=has_error)

    @tool(
        "report_requirement_question",
        "上报需求疑问：文档没写清、文档之间矛盾、文档与代码不一致等需要 QA/产品确认的问题。",
        {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "context": {"type": "string"},
                "docs": {"type": "array", "items": {"type": "string"}},
                "related_test_points": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["question"],
        },
    )
    async def report_question(args: dict[str, Any]) -> dict[str, Any]:
        q = RequirementQuestion(
            id=new_id("Q"),
            project=ctx.project.id,
            question=args["question"],
            context=args.get("context", ""),
            docs=args.get("docs") or [],
            related_test_points=args.get("related_test_points") or [],
            created_by=ctx.created_by,
        )
        ctx.store.save_question(q)
        ctx.questions.append(q.id)
        return _text({"id": q.id})

    return [list_existing, save_test_points, report_question]


# ---------------------------------------------------------------- W2 / W3 脚本与分诊


def script_tools(ctx: ToolContext, *, heal_mode: bool = False) -> list[Any]:
    @tool("get_test_point", "读取已锁定（审核通过）的测试点完整内容。", {"type": "object", "properties": {"test_point_id": {"type": "string"}}, "required": ["test_point_id"]})
    async def get_test_point(args: dict[str, Any]) -> dict[str, Any]:
        tp_id = args["test_point_id"]
        if ctx.allowed_tp_ids is not None and tp_id not in ctx.allowed_tp_ids:
            return _text(f"本任务只处理 {sorted(ctx.allowed_tp_ids)}", is_error=True)
        tp = ctx.store.latest_approved(tp_id)
        if not tp:
            return _text(f"{tp_id} 没有审核通过的版本", is_error=True)
        ctx.store.verify_lock(tp)
        data = tp.model_dump(mode="json", exclude={"created_by", "locked_hash"})
        current = ctx.store.get_script(tp_id)
        if current:
            data["current_script_version"] = current[0].version
        return _text(data)

    @tool(
        "run_tests",
        "在测试环境执行工作目录中的 pytest 脚本（凭证、证据采集由平台处理）。返回逐条预期的结果、错误和证据路径。",
        {"type": "object", "properties": {"files": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5}}, "required": ["files"]},
    )
    async def run_tests(args: dict[str, Any]) -> dict[str, Any]:
        try:
            files = [_resolve_in_workdir(ctx, f) for f in args["files"]]
        except ValueError:
            return _text("只能运行当前工作目录内的脚本文件", is_error=True)
        missing = [str(f) for f in files if not f.exists()]
        if missing:
            return _text(f"文件不存在: {missing}", is_error=True)
        import asyncio

        run = await asyncio.to_thread(run_pytest, ctx.project.id, files, kind="script_trial", task_id=ctx.task_id)
        for f in files:
            ctx.run_history.setdefault(str(f), []).append(run)
        run_dir = ctx.store.run_dir(run.id)
        return _text(format_run_for_agent(run) + f"\n\n证据目录（可用 Read 查看）：{run_dir}")

    def _last_run(path: Path) -> RunRecord | None:
        runs = ctx.run_history.get(str(path))
        return runs[-1] if runs else None

    def _analyze(tp_id: str, raw_file: str) -> tuple[TestPoint, Path, str, Any] | dict[str, Any]:
        if ctx.allowed_tp_ids is not None and tp_id not in ctx.allowed_tp_ids:
            return _text(f"本任务只处理 {sorted(ctx.allowed_tp_ids)}", is_error=True)
        tp = ctx.store.latest_approved(tp_id)
        if not tp:
            return _text(f"{tp_id} 没有审核通过的版本", is_error=True)
        try:
            path = _resolve_in_workdir(ctx, raw_file)
        except ValueError:
            return _text("脚本必须位于当前工作目录", is_error=True)
        if not path.exists():
            return _text(f"文件不存在: {path}", is_error=True)
        source = path.read_text(encoding="utf-8")
        if _tp_id_in_source(source) != tp_id:
            return _text(f"脚本中的 TEST_POINT_ID 必须为 {tp_id!r}", is_error=True)
        analysis = analyze_script(source, tp)
        if not analysis.ok:
            return _text({"accepted": False, "reason": "断言守卫未通过", "errors": analysis.errors}, is_error=True)
        return tp, path, source, analysis

    def _failed_expectations(run: RunRecord) -> list[dict]:
        return [r for o in run.outcomes for r in o.expectation_results if not r.get("passed")]

    tools: list[Any] = [get_test_point, run_tests]

    if not heal_mode:

        @tool(
            "submit_script",
            "提交脚本。verdict=passed：最近一次运行全部通过；verdict=product_defect：脚本已确认正确、系统行为不符合预期（需填写 defect）。",
            {
                "type": "object",
                "properties": {
                    "test_point_id": {"type": "string"},
                    "file": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["passed", "product_defect"]},
                    "defect": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                            "steps": {"type": "array", "items": {"type": "string"}},
                            "expected": {"type": "string"},
                            "actual": {"type": "string"},
                        },
                    },
                },
                "required": ["test_point_id", "file", "verdict"],
            },
        )
        async def submit_script(args: dict[str, Any]) -> dict[str, Any]:
            checked = _analyze(args["test_point_id"], args["file"])
            if isinstance(checked, dict):
                return checked
            tp, path, _source, analysis = checked
            last = _last_run(path)
            if last is None:
                return _text("提交前必须至少用 run_tests 运行一次该脚本", is_error=True)
            verdict = args["verdict"]
            if verdict == "passed" and (last.summary.get("passed", 0) == 0 or any(o.outcome != "passed" for o in last.outcomes)):
                return _text(f"最近一次运行未全部通过（{last.summary}），不能以 passed 提交", is_error=True)
            if verdict == "product_defect":
                failed = _failed_expectations(last)
                if not failed or any(o.outcome == "error" for o in last.outcomes):
                    return _text("product_defect 需要最近一次运行在断言处失败（而不是脚本报错/收集失败）", is_error=True)
                if not args.get("defect") or not args["defect"].get("actual"):
                    return _text("product_defect 需要填写 defect.title / steps / expected / actual", is_error=True)
            manifest = ScriptManifest(
                test_point_id=tp.id, test_point_version=tp.version, version=0, file=path.name,
                assertions=analysis.assertions, created_by=ctx.created_by,
            )
            manifest, _ = ctx.store.save_script(manifest, path)
            ctx.submitted[tp.id] = manifest.version
            out: dict[str, Any] = {"accepted": True, "script_version": manifest.version}
            if verdict == "product_defect":
                d = args["defect"]
                defect = DefectCandidate(
                    id=new_id("DEF"), project=ctx.project.id, title=d.get("title") or tp.title, test_point_id=tp.id,
                    severity=d.get("severity") or "major", steps=d.get("steps") or tp.steps,
                    expected=d.get("expected") or "; ".join(e.text for e in tp.expectations), actual=d["actual"],
                    evidence=[e for o in last.outcomes for e in o.evidence], source_run_id=last.id,
                    status=DefectStatus.PENDING_REPRO, created_by=ctx.created_by,
                )
                ctx.store.save_defect(defect)
                ctx.defects.append(defect.id)
                out["defect_id"] = defect.id
                out["note"] = "平台将自动重跑复现，复现成功后进入 QA 确认队列"
            return _text(out)

        tools.append(submit_script)
        return tools

    # ---- W3：自愈 + 分诊
    @tool(
        "submit_heal",
        "提交自愈后的脚本：断言（操作符与期望值）必须与原脚本完全一致，且最近一次运行全部通过。",
        {"type": "object", "properties": {"test_point_id": {"type": "string"}, "file": {"type": "string"}, "reason": {"type": "string"}},
         "required": ["test_point_id", "file", "reason"]},
    )
    async def submit_heal(args: dict[str, Any]) -> dict[str, Any]:
        checked = _analyze(args["test_point_id"], args["file"])
        if isinstance(checked, dict):
            return checked
        tp, path, _source, analysis = checked
        prev = ctx.store.get_script(tp.id)
        if prev is None:
            return _text("该测试点没有已提交的脚本，无法自愈", is_error=True)
        problems = compare_for_heal(prev[0].assertions, analysis.assertions)
        if problems:
            return _text(
                {"accepted": False, "reason": "断言被修改，自愈只能改“怎么做”。如果必须改断言才能通过，请用 record_triage 归类为 expectation_outdated。",
                 "problems": problems},
                is_error=True,
            )
        last = _last_run(path)
        if last is None or any(o.outcome != "passed" for o in last.outcomes) or not last.outcomes:
            return _text("自愈脚本最近一次运行必须全部通过", is_error=True)
        manifest = ScriptManifest(
            test_point_id=tp.id, test_point_version=tp.version, version=0, file=prev[0].file,
            assertions=analysis.assertions, created_by=ctx.created_by, change_reason=args["reason"],
        )
        manifest, _ = ctx.store.save_script(manifest, path)
        ctx.healed[tp.id] = manifest.version
        return _text({"accepted": True, "script_version": manifest.version})

    @tool(
        "record_triage",
        "记录失败分诊结论（每个失败的测试点调用一次）。category: product_defect / script_issue / env_issue / expectation_outdated。",
        {
            "type": "object",
            "properties": {
                "test_point_id": {"type": "string"},
                "category": {"type": "string", "enum": [c.value for c in TriageCategory]},
                "reasoning": {"type": "string"},
                "defect": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                        "steps": {"type": "array", "items": {"type": "string"}},
                        "expected": {"type": "string"},
                        "actual": {"type": "string"},
                    },
                },
            },
            "required": ["test_point_id", "category", "reasoning"],
        },
    )
    async def record_triage(args: dict[str, Any]) -> dict[str, Any]:
        tp_id = args["test_point_id"]
        if ctx.allowed_tp_ids is not None and tp_id not in ctx.allowed_tp_ids:
            return _text(f"本任务只处理 {sorted(ctx.allowed_tp_ids)}", is_error=True)
        if tp_id in ctx.triage:
            return _text(f"{tp_id} 已记录过分诊结论", is_error=True)
        category = TriageCategory(args["category"])
        if category == TriageCategory.SCRIPT_ISSUE and tp_id not in ctx.healed:
            return _text("归类为 script_issue 前必须先用 submit_heal 提交通过的自愈脚本", is_error=True)
        tp = ctx.store.latest_approved(tp_id)
        defect_id = None
        if category == TriageCategory.PRODUCT_DEFECT:
            d = args.get("defect") or {}
            if not d.get("actual"):
                return _text("product_defect 需要填写 defect.actual（以及 title/steps/expected）", is_error=True)
            run = ctx.store.get_run(ctx.current_run_id) if ctx.current_run_id else None
            defect = DefectCandidate(
                id=new_id("DEF"), project=ctx.project.id, title=d.get("title") or (tp.title if tp else tp_id), test_point_id=tp_id,
                severity=d.get("severity") or "major", steps=d.get("steps") or (tp.steps if tp else []),
                expected=d.get("expected") or ("; ".join(e.text for e in tp.expectations) if tp else ""), actual=d["actual"],
                evidence=[e for o in (run.outcomes if run else []) if o.test_point_id == tp_id for e in o.evidence],
                source_run_id=ctx.current_run_id or "", status=DefectStatus.PENDING_REPRO, created_by=ctx.created_by,
            )
            ctx.store.save_defect(defect)
            ctx.defects.append(defect.id)
            defect_id = defect.id
        rec = TriageRecord(
            id=new_id("TRI"), project=ctx.project.id, run_id=ctx.current_run_id or "", test_point_id=tp_id, category=category,
            reasoning=args["reasoning"], healed=tp_id in ctx.healed, healed_script_version=ctx.healed.get(tp_id),
            defect_id=defect_id, created_by=ctx.created_by,
        )
        ctx.store.save_triage(rec)
        ctx.triage[tp_id] = category.value
        return _text({"recorded": rec.id, "defect_id": defect_id})

    tools += [submit_heal, record_triage]
    return tools
