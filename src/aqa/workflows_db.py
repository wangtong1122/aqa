"""数据库驱动的平台工作流引擎（规则提炼 / 用例设计 / 用例评审 / 脚本生成 / 测试执行与失败诊断 / 自主探索）与实时 SSE 事件总线。

所有后台 AI 任务均走 Claude Agent SDK -> Provider Proxy；
确定性执行、只读库守卫、断言防削弱守卫和数据清理均由平台控制面执行。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from claude_agent_sdk import tool
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.agent.runner import AgentResult, AgentTask, _extract_usage_counts, run_agent
from aqa.agent.tools import common_tools
from aqa.config import (
    Account,
    AuthConfig,
    DatabaseConfig,
    EnvironmentConfig,
    ProjectConfig,
    RepoConfig,
    RuntimeSettings,
    load_models,
)
from aqa.db.session import session_scope
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    BusinessRuleRow,
    DefectPatternRow,
    DefectRow,
    ExplorationSessionRow,
    KnowledgeDocRow,
    ProjectAccountRow,
    ProjectDatabaseRow,
    ProjectRow,
    RequirementFileRow,
    RequirementRow,
    ReviewChecklistRow,
    SurfaceContractRow,
    TestCaseRow,
    TestResultRow,
    TestReviewRow,
    TestRunRow,
    TestScriptRow,
)
from aqa.db.utils import build_database_dsn, collect_project_repos, db_env_key
from aqa.execution import run_pytest
from aqa.guard.assertions import analyze_script, compare_for_heal
from aqa.ingest.parser import scan_local_repo_summary
from aqa.models import AssertionRef, Expectation, TestPoint

# ---------------------------------------------------------------- 实时事件总线（SSE）


class EventBus:
    def __init__(self) -> None:
        self._queues: dict[str, list[asyncio.Queue[dict[str, Any]]]] = defaultdict(list)

    def publish(self, channel: str, event: dict[str, Any]) -> None:
        payload = {"ts": datetime.now(UTC).isoformat(), **event}
        for q in list(self._queues.get(channel, [])):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def subscribe(self, channel: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._queues[channel].append(q)
        return q

    def unsubscribe(self, channel: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        if channel in self._queues and q in self._queues[channel]:
            self._queues[channel].remove(q)


event_bus = EventBus()


def emit_task_event(
    task_id: str, kind: str, message: str, data: dict[str, Any] | None = None, *, db: Session | None = None
) -> None:
    ev = {"type": kind, "message": message, "data": data or {}, "ts": datetime.now(UTC).isoformat()}
    event_bus.publish(f"task:{task_id}", ev)
    if os.environ.get("AQA_WORKER_STDOUT_EVENTS") == "1":
        print(f"@@AQA_EVENT@@{json.dumps(ev, ensure_ascii=False)}", flush=True)
    if db is not None:
        row = db.get(AgentTaskRow, task_id)
        if row:
            events = list(row.events or [])
            events.append(ev)
            row.events = events[-500:]
        return
    with session_scope() as s:
        row = s.get(AgentTaskRow, task_id)
        if row:
            events = list(row.events or [])
            events.append(ev)
            row.events = events[-500:]


def _set_task_model(task_id: str, alias: str) -> None:
    if not alias:
        return
    with session_scope() as db:
        row = db.get(AgentTaskRow, task_id)
        if row:
            row.model = alias


def _build_agent_telemetry(runs: list[tuple[str, AgentResult]], skills: list[str] | None = None) -> dict[str, Any]:
    if not runs:
        return {}
    first = runs[0][1]
    tool_calls: dict[str, int] = {}
    total_turns = 0
    duration_ms = 0
    duration_api_ms = 0
    in_tok = 0
    out_tok = 0
    cache_read = 0
    cache_create = 0
    guard_denials = 0
    cost_sum = 0.0
    has_cost = False
    sub_agents: list[dict[str, Any]] = []
    final_summary = ""

    for lbl, res in runs:
        u = _extract_usage_counts(res.usage)
        total_turns += res.num_turns
        duration_ms += res.duration_ms
        duration_api_ms += res.duration_api_ms
        in_tok += u["input_tokens"]
        out_tok += u["output_tokens"]
        cache_read += u["cache_read_input_tokens"]
        cache_create += u["cache_creation_input_tokens"]
        guard_denials += len(res.guard_denials)
        if res.total_cost_usd is not None:
            cost_sum += float(res.total_cost_usd)
            has_cost = True
        for k, v in (res.tool_calls or {}).items():
            tool_calls[k] = tool_calls.get(k, 0) + int(v or 0)
        if res.result_text:
            final_summary = res.result_text[:3000]
        sub_agents.append(
            {
                "label": lbl,
                "status": res.status,
                "num_turns": res.num_turns,
                "duration_ms": res.duration_ms,
                "input_tokens": u["input_tokens"],
                "output_tokens": u["output_tokens"],
                "total_tokens": u["total_tokens"],
                "tool_calls": dict(res.tool_calls or {}),
                "summary": (res.result_text or "")[:800],
            }
        )

    total_tokens = in_tok + out_tok + cache_read + cache_create
    return {
        "model_alias": first.model,
        "upstream_model": first.upstream_model,
        "provider": first.provider,
        "protocol": first.protocol,
        "total_turns": total_turns,
        "duration_ms": duration_ms,
        "duration_api_ms": duration_api_ms,
        "total_cost_usd": round(cost_sum, 6) if has_cost else None,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_create,
        "total_tokens": total_tokens,
        "tool_calls": tool_calls,
        "total_tool_calls": sum(tool_calls.values()),
        "guard_denials_count": guard_denials,
        "skills": list(skills or []),
        "final_summary": final_summary,
        "sub_agents": sub_agents,
    }


# ---------------------------------------------------------------- DB <-> Runtime 配置桥接


def expectation_hash(expectations: list[dict[str, Any]]) -> str:
    raw = json.dumps(sorted(expectations, key=lambda e: e.get("id", "")), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def db_to_project_config(db: Session, project_id: str) -> tuple[ProjectConfig, dict[str, str]]:
    """把数据库中的项目/多端/多账号/只读库转换为运行期 ProjectConfig，并返回需注入执行子进程的 DSN 环境变量。"""
    proj = db.get(ProjectRow, project_id)
    if not proj:
        raise KeyError(f"项目不存在: {project_id}")

    surfaces = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()
    accounts = db.scalars(select(ProjectAccountRow).where(ProjectAccountRow.project_id == project_id)).all()
    dbs = db.scalars(select(ProjectDatabaseRow).where(ProjectDatabaseRow.project_id == project_id)).all()

    rewrite_host = os.environ.get("AQA_REWRITE_LOCALHOST", "").strip()
    def _rw_url(u: str) -> str:
        if not rewrite_host:
            return u
        return (
            u.replace("://127.0.0.1", f"://{rewrite_host}")
            .replace("://localhost", f"://{rewrite_host}")
            .replace("@127.0.0.1", f"@{rewrite_host}")
            .replace("@localhost", f"@{rewrite_host}")
        )

    base_urls = {s.code: _rw_url(s.base_url) for s in surfaces if s.base_url}
    if not base_urls:
        base_urls = {"api": _rw_url("http://127.0.0.1:9000")}

    repos: list[RepoConfig] = []
    for item in collect_project_repos(db, project_id):
        if item["local_path"]:
            repos.append(
                RepoConfig(
                    name=item["name"],
                    path=Path(item["local_path"]),
                    docs_dir=item["docs_dir"] or "docs",
                    git_url=item["git_url"] or None,
                )
            )

    extra_env: dict[str, str] = {}
    db_cfgs: dict[str, DatabaseConfig] = {}
    for d in dbs:
        env_key = db_env_key(d)
        resolved_dsn = build_database_dsn(d)
        if resolved_dsn:
            extra_env[env_key] = _rw_url(resolved_dsn)
        db_cfgs[d.name] = DatabaseConfig(dsn_env=env_key, description=d.description, max_rows=d.max_rows)

    auth_raw = proj.default_auth or {}
    auth_cfg = AuthConfig(
        strategy=auth_raw.get("strategy", "ai_auto"),
        plugin=auth_raw.get("plugin"),
        options=auth_raw.get("options") or {},
    )
    acc_models = [
        Account(
            alias=a.alias,
            role=a.role,
            surface=a.surface_code,
            description=a.description,
            auth_override=a.auth_override,
            attributes=a.attributes or {},
            credentials=a.credentials_encrypted or {},
        )
        for a in accounts
    ]
    allowed_hosts = list(proj.allowed_hosts or [])
    if rewrite_host and rewrite_host not in allowed_hosts:
        allowed_hosts.append(rewrite_host)
    cfg = ProjectConfig(
        id=proj.id,
        code=proj.code,
        name=proj.name,
        description=proj.description,
        repos=repos,
        environment=EnvironmentConfig(
            base_urls=base_urls,
            allowed_hosts=allowed_hosts,
            data_prefix=proj.data_prefix or "[AQA-TEST]",
            default_headers=proj.default_headers or {},
            timeout_s=proj.timeout_s or 20.0,
        ),
        databases=db_cfgs,
        auth=auth_cfg,
        accounts=acc_models,
    )
    return cfg, extra_env


def _case_to_test_point(tc: TestCaseRow) -> TestPoint:
    return TestPoint(
        id=tc.code,
        project=tc.project_id,
        version=tc.version,
        title=tc.title,
        feature=tc.module,
        priority=tc.priority,  # type: ignore[arg-type]
        kinds=tc.kinds or ["api"],  # type: ignore[arg-type]
        actor=tc.actor or "default",
        preconditions=tc.preconditions or [],
        steps=tc.steps or ["执行用例"],
        expectations=[Expectation.model_validate(e) for e in (tc.expectations or [{"id": "E1", "check": "api", "text": "满足预期"}])],
        locked_hash=tc.locked_hash,
    )


def _next_code(db: Session, model_cls: Any, project_id: str, prefix: str) -> str:
    rows = db.scalars(select(model_cls.code).where(model_cls.project_id == project_id)).all()
    nums = [0]
    for code in rows:
        m = re.search(r"(\d+)$", str(code or ""))
        if m:
            nums.append(int(m.group(1)))
    return f"{prefix}-{max(nums) + 1:04d}"


def _run_pytest_with_project_cfg(cfg: ProjectConfig, extra_env: dict[str, str], project_id: str, files: list[Path], kind: str) -> Any:
    """将数据库项目配置物化到临时目录后运行隔离 pytest，复用全部运行期插件与守卫（不跨线程持有数据库会话）。"""
    with tempfile.TemporaryDirectory(prefix="aqa-proj-") as tmp:
        tmp_cfg_dir = Path(tmp) / "config"
        pdir = tmp_cfg_dir / "projects" / project_id
        pdir.mkdir(parents=True, exist_ok=True)
        # 若项目配置了插件（相对仓库根路径），转为绝对路径避免临时目录找不到
        if cfg.auth.plugin and not Path(cfg.auth.plugin).is_absolute():
            from aqa.config import aqa_home

            candidate = aqa_home() / cfg.auth.plugin
            if candidate.exists():
                cfg.auth.plugin = str(candidate)
        (pdir / "project.yaml").write_text(
            yaml.safe_dump(cfg.model_dump(mode="json", exclude={"config_path"}), allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        old_cfg_dir = os.environ.get("AQA_CONFIG_DIR")
        old_extra: dict[str, str | None] = {k: os.environ.get(k) for k in extra_env}
        os.environ["AQA_CONFIG_DIR"] = str(tmp_cfg_dir)
        os.environ.update(extra_env)
        try:
            return run_pytest(project_id, files, kind=kind)
        finally:
            if old_cfg_dir is None:
                os.environ.pop("AQA_CONFIG_DIR", None)
            else:
                os.environ["AQA_CONFIG_DIR"] = old_cfg_dir
            for k, old in old_extra.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old


def _text(payload: Any, is_error: bool = False) -> dict[str, Any]:
    txt = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": txt}]}
    if is_error:
        out["is_error"] = True
    return out


# ---------------------------------------------------------------- 业务规则提炼（历史资料与代码扫描）


async def run_rule_extraction(task_id: str, project_id: str, knowledge_doc_ids: list[str], scan_repos: bool, model: str | None) -> None:
    emit_task_event(task_id, "started", "开始整理历史资料、扫描代码库并提炼业务规则")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError(f"项目不存在: {project_id}")
            repo_entries = collect_project_repos(db, project_id) if scan_repos else []

        scanned_docs: list[str] = []
        for repo_item in repo_entries:
            if not repo_item["local_path"]:
                continue
            summary_md = await asyncio.to_thread(scan_local_repo_summary, Path(repo_item["local_path"]))
            with session_scope() as db:
                kd = KnowledgeDocRow(
                    project_id=project_id,
                    title=f"代码库扫描：{repo_item['name']}",
                    category="code_scan",
                    content_md=summary_md,
                    source_file=repo_item["local_path"],
                    updated_by="aqa-rule-extraction",
                )
                db.add(kd)
                db.flush()
                scanned_docs.append(kd.id)
            emit_task_event(task_id, "progress", f"已扫描代码库 {repo_item['name']}")

        with session_scope() as db:
            docs = db.scalars(
                select(KnowledgeDocRow).where(
                    KnowledgeDocRow.project_id == project_id,
                    KnowledgeDocRow.id.in_(knowledge_doc_ids + scanned_docs) if (knowledge_doc_ids or scanned_docs) else True,
                )
            ).all()
            cfg, _ = db_to_project_config(db, project_id)
            doc_context = "\n\n---\n\n".join(f"### {d.title} ({d.category})\n{d.content_md[:6000]}" for d in docs[:12])

        # 如已配好 Proxy 与密钥，调用 Agent 深度提炼规则与端间契约
        settings = RuntimeSettings()
        rules_created: list[str] = []
        if settings.task_token_secret:
            _rule_item_schema = {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "module": {"type": "string"},
                    "surface_code": {"type": "string"},
                    "category": {"type": "string", "enum": ["business", "permission", "calc", "state", "validation", "integration", "security"]},
                    "content": {"type": "string"},
                },
                "required": ["title", "category", "content"],
            }

            @tool(
                "save_business_rules",
                "批量沉淀多条项目业务规则到业务规则中心（推荐：一次提交 5~15 条，节省调用轮次）。",
                {"type": "object", "properties": {"rules": {"type": "array", "items": _rule_item_schema}}, "required": ["rules"]},
            )
            async def save_rules_batch_tool(args: dict[str, Any]) -> dict[str, Any]:
                items = args.get("rules") or []
                saved_batch: list[dict[str, str]] = []
                with session_scope() as db2:
                    for item in items:
                        code = _next_code(db2, BusinessRuleRow, project_id, "BR")
                        row = BusinessRuleRow(
                            project_id=project_id, code=code, title=item["title"], module=item.get("module", ""),
                            surface_code=item.get("surface_code", ""), category=item["category"],
                            content=item["content"], source="import", updated_by="aqa-rule-extraction",
                        )
                        db2.add(row)
                        db2.flush()
                        rules_created.append(code)
                        saved_batch.append({"code": code, "title": item["title"]})
                for s in saved_batch:
                    emit_task_event(task_id, "rule_created", f"沉淀规则 {s['code']}: {s['title']}")
                return _text({"saved": saved_batch, "count": len(saved_batch)})

            @tool(
                "create_business_rule",
                "沉淀单条项目业务规则到业务规则中心（多条规则请优先使用 save_business_rules 批量保存）。",
                _rule_item_schema,
            )
            async def create_rule_tool(args: dict[str, Any]) -> dict[str, Any]:
                with session_scope() as db2:
                    code = _next_code(db2, BusinessRuleRow, project_id, "BR")
                    row = BusinessRuleRow(
                        project_id=project_id, code=code, title=args["title"], module=args.get("module", ""),
                        surface_code=args.get("surface_code", ""), category=args["category"],
                        content=args["content"], source="import", updated_by="aqa-rule-extraction",
                    )
                    db2.add(row)
                    db2.flush()
                    rules_created.append(code)
                emit_task_event(task_id, "rule_created", f"沉淀规则 {code}: {args['title']}")
                return _text({"code": code})

            alias = load_models().model_for("rule_extraction", model)
            _set_task_model(task_id, alias)
            task = AgentTask(
                workflow="rule_extraction", project=cfg, model=alias, task_id=task_id,
                label="业务规则提炼智能体",
                prompt=(
                    "请分析以下已导入的历史资料与代码库扫描摘要，按需抽查最核心的源码文件（控制在 10~15 次文件读取内），"
                    "提炼 8~15 条最关键的业务规则（覆盖权限控制、计算口径、状态流转、跨端协同、参数校验与安全限制）。\n"
                    "请优先一次性调用 mcp__aqa__save_business_rules 批量保存所有规则，保存完成后立即输出简短中文总结并结束。\n\n"
                    f"{doc_context}"
                ),
                system_append="你是资深业务架构与测试专家，负责从历史文档和代码库中高效建立精准、无冗余的项目业务规则，注意控制探索步数并批量提交结果。",
                builtin_tools=["Read", "Grep", "Glob"],
                mcp_tools=[save_rules_batch_tool, create_rule_tool],
                skills=[],
                max_turns=settings.max_turns_rule_extraction,
                on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
            )
            emit_task_event(task_id, "agent_running", f"调用模型 {alias} 提炼业务规则…")
            res = await run_agent(task, settings)
            partial_ok = res.status == "max_turns" and len(rules_created) > 0
            final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
            note = f"已达单次最大分析轮数（{settings.max_turns_rule_extraction} 轮），本次已成功沉淀 {len(rules_created)} 条业务规则" if partial_ok else ""
            err_text = "" if partial_ok else (
                f"AI 达到单次最大分析轮数（{settings.max_turns_rule_extraction} 轮）但尚未沉淀规则，建议补充资料或缩小扫描范围后重试"
                if res.status == "max_turns"
                else "; ".join(res.errors)
            )
            _finish_task(
                task_id,
                final_status,
                {
                    "scanned_docs": scanned_docs,
                    "rules_created": rules_created,
                    "agent_status": res.status,
                    "agent_telemetry": _build_agent_telemetry([("业务规则提炼", res)], []),
                    **({"note": note} if note else {}),
                },
                error=err_text,
            )
        else:
            _finish_task(task_id, "completed", {"scanned_docs": scanned_docs, "rules_created": [], "note": "已完成文件解析与代码扫描；配置模型密钥后可自动 AI 提炼规则"})
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 多维度测试用例设计


async def run_case_design(
    task_id: str, project_id: str, version_id: str, requirement_id: str | None,
    dimensions: list[str], target: int, model: str | None, custom_prompt: str = "",
) -> None:
    emit_task_event(task_id, "started", "开始 AI 多维度测试用例生成")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            req = db.get(RequirementRow, requirement_id) if requirement_id else None
            if requirement_id and not req:
                raise KeyError("需求不存在")
            files = (
                db.scalars(select(RequirementFileRow).where(RequirementFileRow.requirement_id == requirement_id)).all()
                if requirement_id
                else []
            )
            rules = db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")).all()
            knowledge_docs = db.scalars(
                select(KnowledgeDocRow).where(KnowledgeDocRow.project_id == project_id).order_by(KnowledgeDocRow.updated_at.desc())
            ).all()
            contracts = db.scalars(select(SurfaceContractRow).where(SurfaceContractRow.project_id == project_id)).all()
            patterns = db.scalars(select(DefectPatternRow).where(DefectPatternRow.project_id == project_id)).all()
            cfg, _ = db_to_project_config(db, project_id)
            project_code = proj.code

            req_docs = "\n\n---\n\n".join(f"### 文件：{f.filename}（{f.file_role}）\n{f.parsed_md[:8000]}" for f in files if f.parsed_md)
            knowledge_txt = "\n\n---\n\n".join(
                f"### 资料：{d.title}（{d.category}）\n{d.content_md[:4500]}" for d in knowledge_docs[:8] if d.content_md
            )
            rules_txt = "\n".join(f"- [{r.code}] ({r.category}/{r.module}) {r.title}：{r.content}" for r in rules[:40])
            contracts_txt = "\n".join(
                f"- {c.name}：{c.source_surface} -> {c.target_surface}（接口 {c.shared_apis}，库表 {c.shared_tables}）：{c.description}"
                for c in contracts
            )
            patterns_txt = "\n".join(f"- [{p.defect_type}/{p.severity}] {p.title}：预防={p.prevention_rule}" for p in patterns[:15])
            if req:
                req_title, req_summary, req_ac, repo_doc_paths = req.title, req.summary, req.acceptance_criteria_md, list(req.repo_doc_paths or [])
            else:
                req_title, req_summary, req_ac, repo_doc_paths = "", "", "", []

        created_ids: list[str] = []
        rule_code_to_id = {r.code: r.id for r in rules}
        alias = load_models().model_for("case_design", model)
        _set_task_model(task_id, alias)
        custom_prompt_clean = (custom_prompt or "").strip()
        default_module = req_title[:40] if req_title else (custom_prompt_clean.splitlines()[0][:24] if custom_prompt_clean else "核心业务")

        @tool(
            "save_test_cases",
            "批量保存生成的测试用例（每批最多 10 条），自动关联当前版本与需求，状态为待评审。",
            {
                "type": "object",
                "properties": {
                    "test_cases": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "module": {"type": "string"},
                                "dimension": {"type": "string", "enum": ["functional", "ux", "unit", "security", "integration"]},
                                "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                                "kinds": {"type": "array", "items": {"type": "string"}},
                                "surfaces": {"type": "array", "items": {"type": "string"}},
                                "actor": {"type": "string"},
                                "preconditions": {"type": "array", "items": {"type": "string"}},
                                "setup_steps": {"type": "array", "items": {"type": "string"}},
                                "steps": {"type": "array", "items": {"type": "string"}},
                                "teardown_steps": {"type": "array", "items": {"type": "string"}},
                                "expectations": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "check": {"type": "string"},
                                            "text": {"type": "string"},
                                            "key_values": {"type": "array", "items": {"type": "string"}},
                                        },
                                        "required": ["id", "check", "text"],
                                    },
                                },
                                "rule_codes": {"type": "array", "items": {"type": "string"}},
                                "rationale": {"type": "string"},
                            },
                            "required": ["title", "dimension", "priority", "actor", "steps", "expectations"],
                        },
                    }
                },
                "required": ["test_cases"],
            },
        )
        async def save_test_cases_tool(args: dict[str, Any]) -> dict[str, Any]:
            saved: list[dict[str, str]] = []
            with session_scope() as db2:
                for raw in args.get("test_cases") or []:
                    code = _next_code(db2, TestCaseRow, project_id, f"TP-{project_code}")
                    r_ids = [rule_code_to_id[c] for c in (raw.get("rule_codes") or []) if c in rule_code_to_id]
                    kinds = raw.get("kinds") or (["ui"] if raw.get("dimension") == "ux" else ["api"])
                    row = TestCaseRow(
                        code=code, project_id=project_id, version_id=version_id, requirement_id=requirement_id,
                        title=raw["title"], module=raw.get("module") or default_module,
                        dimension=raw["dimension"], priority=raw["priority"], kinds=kinds,
                        surfaces=raw.get("surfaces") or [], actor=raw["actor"], actors=[raw["actor"]],
                        preconditions=raw.get("preconditions") or [], setup_steps=raw.get("setup_steps") or [],
                        steps=raw["steps"], teardown_steps=raw.get("teardown_steps") or [],
                        expectations=raw["expectations"], rule_ids=r_ids, rationale=raw.get("rationale", ""),
                        status="in_review", regression_kind=("ui" if kinds == ["ui"] else "api"),
                        created_by={"task_id": task_id, "workflow": "case_design", "model": alias},
                    )
                    db2.add(row)
                    db2.flush()
                    created_ids.append(row.id)
                    saved.append({"id": row.id, "code": code, "title": row.title})
            emit_task_event(task_id, "cases_saved", f"已保存 {len(saved)} 条测试用例", {"items": saved})
            return _text({"saved": saved})

        if req_title:
            target_section = f"""## 关联目标需求
- 需求名称：{req_title}
- 需求摘要：{req_summary or '无'}
- 验收要点：
{req_ac or '无'}
- 关联仓库文档：{repo_doc_paths or '无'}

## 已上传需求/原型/设计文档解析内容
{req_docs or '（无上传文件，请结合下方已知资料与代码库分析）'}"""
        else:
            target_section = """## 生成模式：自主分析（未指定需求文档）
当前未关联特定需求文档。请结合下方人工测试目标说明、项目业务规则、知识库与代码库扫描摘要，按需抽查代码库中的核心源码，自主识别最有测试价值的业务流程、边界条件、权限与安全风险点并设计测试用例。"""

        focus_section = (
            f"\n## 人工补充测试目标 / 用例作用说明（最高优先级聚焦）\n{custom_prompt_clean}\n"
            if custom_prompt_clean
            else ""
        )

        prompt = f"""# 多维度测试用例生成
项目：{cfg.name}（{project_id}）
{target_section}
{focus_section}
## 业务规则中心（必须对齐）
{rules_txt or '（暂无）'}

## 项目知识库与代码库扫描摘要
{knowledge_txt or '（暂无，可直接通过 Read/Grep/Glob 查阅项目关联代码库）'}

## 多端交互契约
{contracts_txt or '（无）'}

## 历史缺陷模式（防复发必测）
{patterns_txt or '（无）'}

## 要求
- 覆盖维度：{', '.join(dimensions)}，目标约 {target} 条高质量用例；
- 写操作用例必须写清 setup_steps（测试数据准备）与 teardown_steps（数据清理）；
- 合理设定 P0/P1/P2/P3（P0/P1 评审后会自动纳入版本自动化接口回归池）；
- 请控制代码抽查轮次，逐批调用 mcp__aqa__save_test_cases（每批 5~10 条）保存。
"""
        settings = RuntimeSettings()
        dummy_ctx = type("_C", (), {"project": cfg})()
        task = AgentTask(
            workflow="case_design", project=cfg, model=alias, task_id=task_id, prompt=prompt,
            label="多维度测试设计智能体",
            system_append="你是资深多维度测试设计专家。先阅读 test-design 技能并严格按要求保存高质量测试用例。",
            builtin_tools=["Read", "Grep", "Glob"], mcp_tools=[*common_tools(dummy_ctx), save_test_cases_tool],  # type: ignore[arg-type]
            skills=["test-design"], max_turns=settings.max_turns_case_design,
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(task_id, "agent_running", f"模型 {alias} 正在分析文档与规则…")
        res = await run_agent(task, settings)
        partial_ok = res.status == "max_turns" and len(created_ids) > 0
        final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
        err_text = "" if partial_ok else (
            f"AI 达到单次最大分析轮数（{settings.max_turns_case_design} 轮）尚未生成用例，可重试或拆分需求"
            if res.status == "max_turns"
            else "; ".join(res.errors)
        )
        _finish_task(
            task_id,
            final_status,
            {
                "created_case_ids": created_ids,
                "count": len(created_ids),
                "turns": res.num_turns,
                "agent_telemetry": _build_agent_telemetry([("多维度测试设计", res)], ["test-design"]),
            },
            error=err_text,
        )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 自定义规则用例评审


async def run_case_review(
    task_id: str, project_id: str, version_id: str, requirement_id: str | None,
    checklist_id: str | None, auto_fix: bool, model: str | None, case_ids: list[str] | None = None,
) -> None:
    emit_task_event(task_id, "started", "开始 AI 辅助用例评审")
    try:
        with session_scope() as db:
            req = db.get(RequirementRow, requirement_id) if requirement_id else None
            if requirement_id and not req:
                raise KeyError("需求不存在")
            cl = db.get(ReviewChecklistRow, checklist_id) if checklist_id else db.scalar(
                select(ReviewChecklistRow).where(
                    (ReviewChecklistRow.project_id == project_id) | (ReviewChecklistRow.project_id.is_(None))
                ).order_by(ReviewChecklistRow.project_id.desc(), ReviewChecklistRow.is_default.desc())
            )
            if case_ids:
                cases = db.scalars(
                    select(TestCaseRow).where(
                        TestCaseRow.project_id == project_id,
                        TestCaseRow.version_id == version_id,
                        TestCaseRow.id.in_(case_ids),
                        TestCaseRow.status != "deprecated",
                    )
                ).all()
            elif requirement_id:
                cases = db.scalars(
                    select(TestCaseRow).where(TestCaseRow.requirement_id == requirement_id, TestCaseRow.status != "deprecated")
                ).all()
            else:
                cases = db.scalars(
                    select(TestCaseRow).where(
                        TestCaseRow.project_id == project_id,
                        TestCaseRow.version_id == version_id,
                        TestCaseRow.status.in_(["in_review", "draft", "rule_changed"]),
                    )
                ).all()
                if not cases:
                    cases = db.scalars(
                        select(TestCaseRow).where(
                            TestCaseRow.project_id == project_id,
                            TestCaseRow.version_id == version_id,
                            TestCaseRow.status != "deprecated",
                        )
                    ).all()
            rules = db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")).all()
            files = (
                db.scalars(select(RequirementFileRow).where(RequirementFileRow.requirement_id == requirement_id)).all()
                if requirement_id
                else []
            )
            knowledge_docs = (
                []
                if files
                else db.scalars(
                    select(KnowledgeDocRow).where(KnowledgeDocRow.project_id == project_id).order_by(KnowledgeDocRow.updated_at.desc())
                ).all()[:5]
            )
            cfg, _ = db_to_project_config(db, project_id)

            cl_items = [i for i in (cl.items if cl else []) if i.get("enabled", True)]
            cl_prompt = cl.prompt_instructions if cl else ""
            cl_id_resolved = cl.id if cl else None
            cases_payload = [
                {
                    "id": c.id, "code": c.code, "title": c.title, "dimension": c.dimension, "priority": c.priority,
                    "actor": c.actor, "setup_steps": c.setup_steps, "steps": c.steps, "teardown_steps": c.teardown_steps,
                    "expectations": c.expectations,
                }
                for c in cases
            ]
            rules_txt = "\n".join(f"- [{r.code}] {r.title}：{r.content}" for r in rules[:40])
            docs_txt = "\n\n".join(f"### {f.filename}\n{f.parsed_md[:4000]}" for f in files if f.parsed_md)
            if not docs_txt and knowledge_docs:
                docs_txt = "\n\n".join(f"### {d.title}\n{d.content_md[:3000]}" for d in knowledge_docs if d.content_md)
            scope_title = req.title if req else f"当前版本综合评审（{len(cases_payload)} 条用例）"
            req_summary_fallback = req.summary if req else "无特定需求文档，请对照业务规则与知识库评审"

        if not cases_payload:
            _finish_task(task_id, "completed", {"note": "当前范围内暂无可评审的测试用例"})
            return

        alias = load_models().model_for("case_review", model)
        _set_task_model(task_id, alias)
        review_saved: dict[str, Any] = {}

        @tool(
            "submit_review",
            "提交用例评审结果；若开启 auto_fix，同时可在 revised 中给出修订后的用例字段直接更新草稿。",
            {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "test_case_id": {"type": "string"},
                                "verdict": {"type": "string", "enum": ["pass", "needs_revision", "reject"]},
                                "issues": {"type": "array", "items": {"type": "string"}},
                                "suggestion": {"type": "string"},
                                "revised": {"type": "object"},
                            },
                            "required": ["test_case_id", "verdict", "issues"],
                        },
                    },
                    "missing_scenarios": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["summary", "items"],
            },
        )
        async def submit_review_tool(args: dict[str, Any]) -> dict[str, Any]:
            with session_scope() as db2:
                rev = TestReviewRow(
                    project_id=project_id, version_id=version_id, requirement_id=requirement_id,
                    checklist_id=cl_id_resolved, model=alias, summary=args["summary"],
                    items=args["items"], missing_scenarios=args.get("missing_scenarios") or [], created_by="aqa-case-review",
                )
                db2.add(rev)
                db2.flush()
                updated = 0
                for item in args["items"]:
                    tc = db2.get(TestCaseRow, item["test_case_id"])
                    if not tc:
                        continue
                    tc.review_feedback = {
                        "review_id": rev.id, "verdict": item["verdict"],
                        "issues": item.get("issues") or [], "suggestion": item.get("suggestion", ""),
                    }
                    if auto_fix and item.get("revised") and tc.status != "approved":
                        for k in ("title", "priority", "setup_steps", "steps", "teardown_steps", "expectations"):
                            if k in item["revised"] and item["revised"][k]:
                                setattr(tc, k, item["revised"][k])
                        updated += 1
                review_saved.update({"review_id": rev.id, "auto_fixed": updated, "missing": len(rev.missing_scenarios)})
            emit_task_event(task_id, "review_submitted", "评审报告已保存", review_saved)
            return _text(review_saved)

        checklist_md = "\n".join(f"- [{i['id']}][{i.get('severity', 'blocking')}] {i['title']}：{i['rule']}" for i in cl_items)
        prompt = f"""# AI 用例评审
评审范围：{scope_title}
评审规则与检查清单：
{checklist_md}

附加评审指令：{cl_prompt}

## 业务规则中心
{rules_txt or '（无）'}

## 参考文档 / 知识库摘录
{docs_txt or req_summary_fallback}

## 待评审测试用例（共 {len(cases_payload)} 条）
```json
{json.dumps(cases_payload, ensure_ascii=False, indent=2)}
```

请逐条评审并调用 mcp__aqa__submit_review 提交结果。{"已开启自动修订：对 needs_revision 的用例请在 revised 字段中给出修订后的 title/priority/setup_steps/steps/teardown_steps/expectations。" if auto_fix else ""}
"""
        settings = RuntimeSettings()
        task = AgentTask(
            workflow="case_review", project=cfg, model=alias, task_id=task_id, prompt=prompt,
            label="用例评审智能体",
            system_append="你是资深测试评审专家，请严格按照自定义检查清单与业务规则中心评审用例。",
            builtin_tools=["Read", "Grep"], mcp_tools=[submit_review_tool], skills=["case-review"], max_turns=25,
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(task_id, "agent_running", f"模型 {alias} 正在对照检查清单评审用例…")
        res = await run_agent(task, settings)
        partial_ok = res.status == "max_turns" and bool(review_saved)
        final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
        _finish_task(
            task_id,
            final_status,
            {
                **review_saved,
                "turns": res.num_turns,
                "agent_telemetry": _build_agent_telemetry([("用例评审", res)], ["case-review"]),
            },
            error="" if partial_ok else "; ".join(res.errors),
        )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 自动化脚本生成（可执行 / 回归接口自动化）


async def run_script_generation(
    task_id: str, project_id: str, case_ids: list[str], script_kind: str, model: str | None
) -> None:
    emit_task_event(task_id, "started", f"开始生成自动化脚本（{len(case_ids)} 条，类型={script_kind}）")
    try:
        with session_scope() as db:
            cfg, _ = db_to_project_config(db, project_id)
            cases = db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(case_ids))).all()
        alias = load_models().model_for("script_generation", model)
        _set_task_model(task_id, alias)
        settings = RuntimeSettings()
        results_summary: list[dict[str, Any]] = []
        sub_runs: list[tuple[str, AgentResult]] = []

        for idx, tc in enumerate(cases, 1):
            tp = _case_to_test_point(tc)
            fname = f"test_{tc.code.lower().replace('-', '_')}.py"
            saved_ver: list[int] = []
            emit_task_event(
                task_id,
                "sub_agent_start",
                f"[{idx}/{len(cases)}] 开始为用例 {tc.code}（{tc.title}）编写自动化脚本",
                {"index": idx, "total": len(cases), "case_code": tc.code, "case_title": tc.title},
            )

            @tool(
                "save_verified_script",
                "提交脚本代码：平台做断言守卫 AST 检查并落库为新脚本版本。",
                {"type": "object", "properties": {"source_code": {"type": "string"}, "change_reason": {"type": "string"}}, "required": ["source_code"]},
            )
            async def save_script_tool(args: dict[str, Any], _tc: TestCaseRow = tc, _tp: TestPoint = tp, _fn: str = fname, _out: list[int] = saved_ver) -> dict[str, Any]:
                src = args["source_code"]
                analysis = analyze_script(src, _tp)
                if not analysis.ok:
                    emit_task_event(
                        task_id,
                        "guard_feedback",
                        f"{_tc.code} 脚本未通过 AST 断言守卫，智能体将自动修正：{'；'.join(analysis.errors[:3])}",
                        {"case_code": _tc.code, "errors": analysis.errors},
                    )
                    return _text({"accepted": False, "errors": analysis.errors}, is_error=True)
                with session_scope() as db2:
                    prev = db2.scalars(
                        select(TestScriptRow.version).where(TestScriptRow.test_case_id == _tc.id).order_by(TestScriptRow.version.desc())
                    ).first()
                    ver = (prev or 0) + 1
                    row = TestScriptRow(
                        test_case_id=_tc.id, test_case_version=_tc.version, kind=script_kind, version=ver,
                        filename=_fn, source_code=src, assertions=[a.model_dump() for a in analysis.assertions],
                        change_reason=args.get("change_reason", "AI 生成脚本"), created_by={"task_id": task_id, "model": alias},
                    )
                    db2.add(row)
                    _out.append(ver)
                emit_task_event(task_id, "script_saved", f"{_tc.code} 脚本 v{ver} 已通过断言守卫并落库")
                return _text({"accepted": True, "version": ver})

            mode_hint = (
                "本脚本将纳入版本回归自动化接口池：请全部采用 pytest + httpx（api('别名') + db.query），不得启动浏览器，务必用 aqa.register_cleanup 清理测试数据。"
                if script_kind == "regression_api"
                else "请按用例维度生成完整可执行的 pytest 脚本，写操作务必用 aqa.unique() 并通过 aqa.register_cleanup() 登记清理回调。"
            )
            prompt = f"""为已锁定测试用例 {tc.code} 生成 pytest 脚本（文件名 {fname}）：
{mode_hint}

用例详情：
```json
{json.dumps({"code": tc.code, "title": tc.title, "dimension": tc.dimension, "actor": tc.actor, "surfaces": tc.surfaces,
             "setup_steps": tc.setup_steps, "steps": tc.steps, "teardown_steps": tc.teardown_steps, "expectations": tc.expectations},
            ensure_ascii=False, indent=2)}
```
确认接口/页面细节后调用 mcp__aqa__save_verified_script 提交（每条预期必须有 check()/check_ui() 断言且包含 key_values）。
"""
            dummy_ctx = type("_C", (), {"project": cfg})()
            sub_task = AgentTask(
                workflow="script_generation", project=cfg, model=alias, task_id=f"{task_id}-{tc.code}", prompt=prompt,
                label=f"[{idx}/{len(cases)}] {tc.code}",
                system_append="你是资深测试开发工程师，请遵循 pytest-script 技能编写可重放、含数据清理的脚本。",
                builtin_tools=["Read", "Grep", "Glob"], mcp_tools=[*common_tools(dummy_ctx), save_script_tool],  # type: ignore[arg-type]
                skills=["pytest-script"], max_turns=settings.max_turns_script_generation,
                on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
            )
            res = await run_agent(sub_task, settings)
            sub_runs.append((f"{tc.code} {tc.title}", res))
            results_summary.append({"test_case_code": tc.code, "status": res.status, "script_version": saved_ver[-1] if saved_ver else None})

        _finish_task(
            task_id,
            "completed",
            {
                "scripts": results_summary,
                "agent_telemetry": _build_agent_telemetry(sub_runs, ["pytest-script"]),
            },
        )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- 测试执行 + 失败诊断 + 自动入缺陷中心


async def run_test_execution(
    task_id: str, project_id: str, version_id: str, run_id: str, case_ids: list[str],
    run_kind: str, auto_diagnose: bool, model: str | None,
) -> None:
    emit_task_event(task_id, "started", f"开始执行 {len(case_ids)} 条用例（run={run_id}）")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            auto_confirm = proj.auto_confirm_repro_defect
            cases = db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(case_ids))).all()
            case_by_code = {c.code: c for c in cases}
            script_map: dict[str, TestScriptRow] = {}
            for c in cases:
                sc = db.scalars(
                    select(TestScriptRow).where(TestScriptRow.test_case_id == c.id).order_by(TestScriptRow.version.desc())
                ).first()
                if sc:
                    script_map[c.id] = sc

            if not script_map:
                run_row = db.get(TestRunRow, run_id)
                if run_row:
                    run_row.status = "failed"
                    run_row.summary = {"total": 0, "error": 1, "note": "所选测试用例尚未生成可执行脚本"}
                    run_row.finished_at = datetime.now(UTC)
            else:
                cfg, extra_env = db_to_project_config(db, project_id)

        if not script_map:
            _finish_task(task_id, "failed", {}, error="所选测试用例尚未生成可执行脚本，请先点击“生成脚本”")
            return

        with tempfile.TemporaryDirectory(prefix="aqa-run-") as tmp:
            files: list[Path] = []
            for sc in script_map.values():
                f = Path(tmp) / sc.filename
                f.write_text(sc.source_code, encoding="utf-8")
                files.append(f)
            emit_task_event(task_id, "executing", f"正在沙箱执行 {len(files)} 个脚本文件…")
            exec_rec = await asyncio.to_thread(_run_pytest_with_project_cfg, cfg, extra_env, project_id, files, run_kind)

        # 写入每条用例的执行详情（短事务提交后再派发进度事件，避免 SQLite 嵌套锁）
        failed_results: list[tuple[TestResultRow, TestCaseRow, TestScriptRow]] = []
        result_events: list[str] = []
        with session_scope() as db:
            for o in exec_rec.outcomes:
                tc = case_by_code.get(o.test_point_id or "")
                sc = script_map.get(tc.id) if tc else None
                res_row = TestResultRow(
                    run_id=run_id, test_case_id=tc.id if tc else None, test_case_code=o.test_point_id or "",
                    script_version=sc.version if sc else 1, outcome=o.outcome, duration_s=o.duration_s,
                    expectation_results=o.expectation_results, cleanup_results=o.cleanup_results,
                    evidence=o.evidence, error_message=o.message,
                )
                db.add(res_row)
                db.flush()
                result_events.append(f"{res_row.test_case_code} -> {res_row.outcome} ({res_row.duration_s}s)")
                if o.outcome != "passed" and tc and sc:
                    failed_results.append((res_row, tc, sc))

            run_row = db.get(TestRunRow, run_id)
            if run_row:
                run_row.status = "completed"
                run_row.summary = {"total": len(exec_rec.outcomes), **exec_rec.summary}
                run_row.finished_at = datetime.now(UTC)

        for msg in result_events:
            emit_task_event(task_id, "case_result", msg)

        # 失败根因诊断与缺陷自动沉淀
        created_defects: list[str] = []
        diag_runs: list[tuple[str, AgentResult]] = []
        settings = RuntimeSettings()
        for res_row, tc, sc in failed_results:
            category = "product_defect"
            defect_type = "其他"
            severity = "critical" if tc.priority == "P0" else ("major" if tc.priority == "P1" else "minor")
            root_cause = f"断言未通过：{res_row.error_message[:600]}"
            healed_ver: int | None = None

            if auto_diagnose and settings.task_token_secret:
                emit_task_event(
                    task_id,
                    "triage_started",
                    f"开始 AI 根因诊断：{tc.code}（{tc.title}）",
                    {"case_code": tc.code, "case_title": tc.title},
                )
                diag, diag_res = await _ai_diagnose_failure(task_id, project_id, tc, sc, res_row, model)
                diag_runs.append((f"根因诊断 {tc.code}", diag_res))
                category = diag.get("category") or category
                defect_type = diag.get("defect_type") or defect_type
                severity = diag.get("severity") or severity
                root_cause = diag.get("root_cause") or root_cause
                healed_ver = diag.get("healed_script_version")

            created_defect_msg: str | None = None
            with session_scope() as db2:
                r_db = db2.get(TestResultRow, res_row.id)
                if r_db:
                    r_db.diagnosis_category = category
                    r_db.diagnosis_reasoning = root_cause
                    r_db.healed_script_version = healed_ver
                if category == "expectation_outdated":
                    tc_db = db2.get(TestCaseRow, tc.id)
                    if tc_db:
                        tc_db.status = "rule_changed"
                elif category == "product_defect":
                    dcode = _next_code(db2, DefectRow, project_id, "DEF")
                    defect = DefectRow(
                        code=dcode, project_id=project_id, version_id=version_id, requirement_id=tc.requirement_id,
                        test_case_id=tc.id, source_run_id=run_id, title=f"[{tc.code}] {tc.title}",
                        severity=severity, defect_type=defect_type,
                        status="open" if auto_confirm else "pending_confirm",
                        steps=tc.steps, expected="; ".join(e.get("text", "") for e in (tc.expectations or [])),
                        actual=res_row.error_message[:1200], root_cause=root_cause, evidence=res_row.evidence,
                        repro_count=1, repro_total=1, source_kind="regression" if run_kind == "regression" else "executable",
                        created_by={"task_id": task_id, "workflow": "test_execution", "model": model or ""},
                    )
                    db2.add(defect)
                    db2.flush()
                    created_defects.append(defect.code)
                    created_defect_msg = f"已自动记录缺陷 {dcode}（{defect_type}）"
            if created_defect_msg:
                emit_task_event(task_id, "defect_created", created_defect_msg)

        finish_payload: dict[str, Any] = {"run_id": run_id, "failed": len(failed_results), "defects": created_defects}
        if diag_runs:
            finish_payload["agent_telemetry"] = _build_agent_telemetry(diag_runs, ["triage", "pytest-script"])
        _finish_task(task_id, "completed", finish_payload)
    except Exception as exc:  # noqa: BLE001
        with session_scope() as db:
            run_row = db.get(TestRunRow, run_id)
            if run_row:
                run_row.status = "failed"
                run_row.finished_at = datetime.now(UTC)
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


async def _ai_diagnose_failure(
    task_id: str, project_id: str, tc: TestCaseRow, sc: TestScriptRow, res_row: TestResultRow, model: str | None
) -> tuple[dict[str, Any], AgentResult]:
    with session_scope() as db:
        cfg, _ = db_to_project_config(db, project_id)
    alias = load_models().model_for("failure_triage", model)
    _set_task_model(task_id, alias)
    tp = _case_to_test_point(tc)
    old_refs = [AssertionRef.model_validate(a) for a in (sc.assertions or [])]
    diagnosis: dict[str, Any] = {}

    @tool(
        "submit_diagnosis",
        "提交失败根因诊断；若为 script_issue 可提供 healed_source_code（断言不得修改）。",
        {
            "type": "object",
            "properties": {
                "category": {"type": "string", "enum": ["product_defect", "script_issue", "env_issue", "expectation_outdated"]},
                "defect_type": {"type": "string"},
                "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                "root_cause": {"type": "string"},
                "healed_source_code": {"type": "string"},
            },
            "required": ["category", "root_cause"],
        },
    )
    async def submit_diag(args: dict[str, Any]) -> dict[str, Any]:
        healed_ver = None
        if args["category"] == "script_issue" and args.get("healed_source_code"):
            new_analysis = analyze_script(args["healed_source_code"], tp)
            if not new_analysis.ok:
                emit_task_event(
                    task_id,
                    "guard_feedback",
                    f"{tc.code} 自愈脚本未通过 AST 断言守卫：{'；'.join(new_analysis.errors[:3])}",
                    {"case_code": tc.code, "errors": new_analysis.errors},
                )
                return _text({"accepted": False, "errors": new_analysis.errors}, is_error=True)
            problems = compare_for_heal(old_refs, new_analysis.assertions)
            if problems:
                emit_task_event(
                    task_id,
                    "guard_feedback",
                    f"{tc.code} 自愈脚本试图削弱或修改断言，已被防篡改守卫拦截",
                    {"case_code": tc.code, "problems": problems},
                )
                return _text({"accepted": False, "reason": "自愈不允许修改断言，请改判 expectation_outdated", "problems": problems}, is_error=True)
            with session_scope() as db2:
                ver = sc.version + 1
                db2.add(
                    TestScriptRow(
                        test_case_id=tc.id, test_case_version=tc.version, kind=sc.kind, version=ver,
                        filename=sc.filename, source_code=args["healed_source_code"],
                        assertions=[a.model_dump() for a in new_analysis.assertions],
                        change_reason=f"AI 自动自愈：{args['root_cause'][:120]}",
                        created_by={"task_id": task_id, "model": alias},
                    )
                )
                healed_ver = ver
        diagnosis.update({**args, "healed_script_version": healed_ver})
        heal_note = f"（已生成自愈脚本 v{healed_ver}）" if healed_ver else ""
        emit_task_event(
            task_id,
            "triage_submitted",
            f"{tc.code} 根因判定为 {args['category']}{heal_note}：{str(args.get('root_cause') or '')[:140]}",
            {"case_code": tc.code, "category": args["category"], "healed_script_version": healed_ver, "root_cause": args.get("root_cause", "")},
        )
        return _text({"recorded": True, "healed_script_version": healed_ver})

    prompt = f"""请诊断失败用例 {tc.code}（{tc.title}）：
- 失败输出：{res_row.error_message[:3000]}
- 预期结果：{json.dumps(res_row.expectation_results, ensure_ascii=False)}
- 当前脚本：
```python
{sc.source_code}
```
请判断根因并调用 mcp__aqa__submit_diagnosis。
"""
    task = AgentTask(
        workflow="failure_triage", project=cfg, model=alias, task_id=f"{task_id}-diag-{tc.code}", prompt=prompt,
        label=f"根因诊断 {tc.code}",
        system_append="你是测试失败根因诊断专家，遵循 triage 技能。",
        builtin_tools=["Read", "Grep"], mcp_tools=[submit_diag], skills=["triage", "pytest-script"], max_turns=20,
        on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
    )
    res = await run_agent(task, RuntimeSettings())
    return diagnosis, res


def _finish_task(task_id: str, status: str, result: dict[str, Any], error: str = "") -> None:
    with session_scope() as db:
        row = db.get(AgentTaskRow, task_id)
        if row:
            row.status = status
            row.result = result
            row.error = error
            row.finished_at = datetime.now(UTC)
    done_ev = {"type": "done", "status": status, "result": result, "error": error}
    event_bus.publish(f"task:{task_id}", done_ev)
    if os.environ.get("AQA_WORKER_STDOUT_EVENTS") == "1":
        print(f"@@AQA_EVENT@@{json.dumps(done_ev, ensure_ascii=False)}", flush=True)


# ---------------------------------------------------------------- AI 自主探索逛页面

PERSONA_PROMPTS = {
    "security_auditor": "角色人设【权限与越权审计员】：优先试探菜单外的直访路由、低权限按钮、跨部门/跨租户筛选、敏感字段脱敏，并善用 browser_switch_actor 切换高低权限账号对比同一页面。",
    "boundary_breaker": "角色人设【边界与异常破坏者】：专挑表单留空、超长字符串、负数/零/极大数、特殊字符、快速重复提交、未保存关闭弹窗等异常场景试探，所有写入带 [AQA-TEST] 前缀。",
    "flow_walker": "角色人设【核心业务流程巡检员】：按真实用户习惯走通主流程、列表分页筛选排序、详情跳转、状态流转与返回，核查页面数据与只读库是否一致。",
    "ux_inspector": "角色人设【交互体验与控制台巡检员】：系统逛完可见菜单与子标签，重点捕获 JS 控制台报错、HTTP 4xx/5xx 接口异常、空态/错位/死链/卡死加载态。",
    "cross_surface": "角色人设【多端协同巡检员】：按端间契约在发起端执行操作后，用 browser_switch_actor 切换到接收端（如企管端 → 员工端 / PC → H5）验证数据与状态是否实时同步。",
}


async def run_exploration(task_id: str, session_id: str, model: str | None) -> None:
    """运行 AI 自主探索：单线程 Playwright 浏览器 + Claude Agent SDK + 截图时间线 + 自动沉淀缺陷与用例。"""
    from concurrent.futures import ThreadPoolExecutor

    from aqa.db.session import storage_root
    from aqa.exploration import BrowserExplorerSession

    emit_task_event(task_id, "started", "正在初始化浏览器与自主探索上下文…")
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aqa-explorer")
    loop = asyncio.get_running_loop()
    browser_session: BrowserExplorerSession | None = None

    try:
        with session_scope() as db:
            es = db.get(ExplorationSessionRow, session_id)
            if not es:
                raise KeyError(f"探索会话不存在: {session_id}")
            proj = db.get(ProjectRow, es.project_id)
            if not proj:
                raise KeyError("项目不存在")
            cfg, extra_env = db_to_project_config(db, es.project_id)
            rules = db.scalars(
                select(BusinessRuleRow).where(BusinessRuleRow.project_id == es.project_id, BusinessRuleRow.status == "active")
            ).all()
            contracts = db.scalars(select(SurfaceContractRow).where(SurfaceContractRow.project_id == es.project_id)).all()
            req = db.get(RequirementRow, es.requirement_id) if es.requirement_id else None

            project_id, project_code, version_id = es.project_id, proj.code, es.version_id
            req_id = es.requirement_id
            surface_code, actor, start_path = es.surface_code, es.actor or None, es.start_path or "/"
            max_steps, allow_destructive = es.max_steps, es.allow_destructive
            charter, persona, title = es.charter, es.persona, es.title
            auto_confirm = proj.auto_confirm_repro_defect

            rules_txt = "\n".join(f"- [{r.code}] ({r.category}) {r.title}：{r.content}" for r in rules[:25])
            contracts_txt = "\n".join(
                f"- {c.name}: {c.source_surface} -> {c.target_surface}（接口 {c.shared_apis}）" for c in contracts
            )
            req_txt = f"关联需求：{req.title}\n{req.summary}\n{req.acceptance_criteria_md}" if req else ""

        shot_dir = storage_root() / project_id / version_id / "explorations" / session_id
        browser_session = BrowserExplorerSession(
            cfg, surface_code, shot_dir, max_steps=max_steps, allow_destructive=allow_destructive
        )

        # 1. 启动浏览器并登录起始页面
        emit_task_event(task_id, "browser_start", f"正在打开 {surface_code} 并以账号 {actor or '匿名'} 登录…")
        old_extra: dict[str, str | None] = {k: os.environ.get(k) for k in extra_env}
        os.environ.update(extra_env)
        try:
            init_snap = await loop.run_in_executor(pool, lambda: browser_session.start(actor=actor, start_path=start_path))
        finally:
            for k, old in old_extra.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

        def _sync_progress() -> None:
            assert browser_session is not None
            with session_scope() as db2:
                row = db2.get(ExplorationSessionRow, session_id)
                if row:
                    row.steps_executed = len(browser_session.steps)
                    row.pages_visited = list(browser_session.visited_urls)
                    row.step_logs = [s.to_dict() for s in browser_session.steps]

        _sync_progress()
        emit_task_event(task_id, "step", f"第 1 步已进入：{init_snap['url']}（发现 {len(init_snap['interactive_elements'])} 个可交互控件）")

        defect_ids: list[str] = []
        case_ids: list[str] = []
        alias = load_models().model_for("exploration", model)
        _set_task_model(task_id, alias)

        async def _call_browser(fn: Any, label: str) -> dict[str, Any]:
            assert browser_session is not None
            try:
                snap = await loop.run_in_executor(pool, fn)
                _sync_progress()
                errs = len(snap.get("console_errors") or []) + len(snap.get("failed_requests") or [])
                emit_task_event(
                    task_id, "step",
                    f"第 {snap['step']}/{max_steps} 步 {label} -> {snap['url']}" + (f" [捕获 {errs} 个异常]" if errs else ""),
                    {"step": snap["step"], "url": snap["url"], "screenshot": snap.get("screenshot")},
                )
                return _text(snap)
            except Exception as exc:  # noqa: BLE001
                _sync_progress()
                emit_task_event(task_id, "guard_or_err", f"{label} 失败/被拦截：{exc}")
                return _text(f"{label} 未执行：{exc}", is_error=True)

        @tool("browser_snapshot", "获取当前页面快照（URL、标题、带编号 [0]..[N] 的可交互控件清单、控制台报错和失败请求）。", {})
        async def t_snapshot(_args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.snapshot(action="snapshot"), "快照")

        @tool("browser_goto", "在白名单域名内跳转到指定相对路径或 URL（如 /#/person-rate）。",
              {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]})
        async def t_goto(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.goto(args["path"]), f"跳转 {args['path']}")

        @tool("browser_click", "点击页面元素：传 snapshot 里的编号（如 '12' 或 '[12]'）、可见文本或 CSS 选择器。高危删除按钮会被安全护栏拦截。",
              {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]})
        async def t_click(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.click(args["target"]), f"点击 {args['target']}")

        @tool("browser_fill", "在输入框填写文本（target 为编号/placeholder/CSS 选择器；测试数据请带 [AQA-TEST] 前缀）。",
              {"type": "object", "properties": {"target": {"type": "string"}, "value": {"type": "string"}}, "required": ["target", "value"]})
        async def t_fill(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.fill(args["target"], args["value"]), f"填写 {args['target']}")

        @tool("browser_press", "向当前焦点发送按键（如 Enter / Escape / Tab）。",
              {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]})
        async def t_press(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.press(args["key"]), f"按键 {args['key']}")

        @tool("browser_scroll", "滚动当前页面（direction: down 或 up）。",
              {"type": "object", "properties": {"direction": {"type": "string", "enum": ["down", "up"]}}})
        async def t_scroll(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.scroll(args.get("direction", "down")), "滚动")

        @tool("browser_back", "浏览器后退到上一页。", {})
        async def t_back(_args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.back(), "后退")

        @tool(
            "browser_switch_actor",
            "切换测试账号或切换被测端（例如企管端 -> 员工端、低权限 -> 高权限对比验证）。",
            {"type": "object", "properties": {"alias": {"type": "string"}, "surface_code": {"type": "string"}, "path": {"type": "string"}}, "required": ["alias"]},
        )
        async def t_switch(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(
                lambda: browser_session.switch_actor(args["alias"], args.get("surface_code"), args.get("path", "/")),
                f"切换账号 {args['alias']}",
            )

        @tool(
            "report_finding",
            "上报自主探索中确认发现的真实缺陷，自动写入当前版本的缺陷中心并关联最新截图证据。",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "severity": {"type": "string", "enum": ["critical", "major", "minor", "trivial"]},
                    "defect_type": {"type": "string"},
                    "steps": {"type": "array", "items": {"type": "string"}},
                    "expected": {"type": "string"},
                    "actual": {"type": "string"},
                    "root_cause": {"type": "string"},
                },
                "required": ["title", "severity", "defect_type", "expected", "actual"],
            },
        )
        async def t_report_finding(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            latest_shot = browser_session.steps[-1].screenshot if browser_session.steps else ""
            ev = [f"exploration:{session_id}/{latest_shot}"] if latest_shot else []
            with session_scope() as db2:
                dcode = _next_code(db2, DefectRow, project_id, "DEF")
                d = DefectRow(
                    code=dcode, project_id=project_id, version_id=version_id, requirement_id=req_id,
                    title=args["title"], severity=args["severity"], defect_type=args["defect_type"],
                    status="open" if auto_confirm else "pending_confirm",
                    steps=args.get("steps") or [f"探索步骤 {len(browser_session.steps)}"],
                    expected=args["expected"], actual=args["actual"], root_cause=args.get("root_cause", ""),
                    evidence=ev, repro_count=1, repro_total=1, source_kind="exploration",
                    created_by={"task_id": task_id, "workflow": "exploration", "model": alias, "session_id": session_id},
                )
                db2.add(d)
                db2.flush()
                defect_ids.append(d.id)
                row = db2.get(ExplorationSessionRow, session_id)
                if row:
                    row.defect_ids = list(defect_ids)
            emit_task_event(task_id, "finding", f"发现缺陷 {dcode} [{args['severity']}]: {args['title']}")
            return _text({"defect_code": dcode, "status": "recorded"})

        @tool(
            "propose_test_case",
            "把本次探索走出的高价值业务路径沉淀为待审核测试用例草稿（QA 审核后自动锁入回归）。",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "module": {"type": "string"},
                    "dimension": {"type": "string", "enum": ["functional", "ux", "unit", "security", "integration"]},
                    "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                    "steps": {"type": "array", "items": {"type": "string"}},
                    "expectations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"}, "check": {"type": "string"},
                                "text": {"type": "string"}, "key_values": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["id", "check", "text"],
                        },
                    },
                    "rationale": {"type": "string"},
                },
                "required": ["title", "dimension", "priority", "steps", "expectations"],
            },
        )
        async def t_propose_case(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            with session_scope() as db2:
                code = _next_code(db2, TestCaseRow, project_id, f"TP-{project_code}")
                tc = TestCaseRow(
                    code=code, project_id=project_id, version_id=version_id, requirement_id=req_id,
                    title=args["title"], module=args.get("module") or "自主探索沉淀",
                    dimension=args["dimension"], priority=args["priority"], kinds=["ui", "api"],
                    surfaces=[browser_session.surface_code], actor=browser_session._current_actor or (actor or ""),
                    actors=[browser_session._current_actor or (actor or "")],
                    setup_steps=[f"以账号 {browser_session._current_actor or '匿名'} 登录 {browser_session.surface_code}"],
                    steps=args["steps"], teardown_steps=["清理 [AQA-TEST] 临时数据"],
                    expectations=args["expectations"], rationale=args.get("rationale", "AI 自主探索沉淀"),
                    status="in_review", regression_kind=("ui" if args["dimension"] == "ux" else "api"),
                    created_by={"task_id": task_id, "workflow": "exploration", "model": alias, "session_id": session_id},
                )
                db2.add(tc)
                db2.flush()
                case_ids.append(tc.id)
                row = db2.get(ExplorationSessionRow, session_id)
                if row:
                    row.test_case_ids = list(case_ids)
            emit_task_event(task_id, "case_proposed", f"沉淀测试用例草稿 {code}: {args['title']}")
            return _text({"case_code": code})

        persona_hint = PERSONA_PROMPTS.get(persona, PERSONA_PROMPTS["security_auditor"])
        prompt = f"""# AI 自主探索任务
标题：{title}
探索章程：{charter}
{persona_hint}
最大步数预算：{max_steps} 步（当前已在第 1 步）
{req_txt}

## 项目业务规则（重点核查是否被违背）
{rules_txt or '（暂无）'}

## 多端交互契约
{contracts_txt or '（无）'}

## 初始页面快照（第 1 步）
```json
{json.dumps(init_snap, ensure_ascii=False, indent=2)}
```

请开始自主探索：使用 browser_* 工具逐步操作页面，发现真实问题立刻 report_finding，走出的高价值路径用 propose_test_case 沉淀。结束前给出简明中文探索总结。
"""
        settings = RuntimeSettings()
        dummy_ctx = type("_C", (), {"project": cfg})()
        task = AgentTask(
            workflow="exploration", project=cfg, model=alias, task_id=task_id, prompt=prompt,
            label=f"自主探索智能体 ({persona})",
            system_append="你是资深探索式测试专家，请先阅读 exploration 技能，围绕章程自主操作真实浏览器发现隐藏缺陷。",
            builtin_tools=["Read", "Grep"],
            mcp_tools=[
                *common_tools(dummy_ctx),  # type: ignore[arg-type]
                t_snapshot, t_goto, t_click, t_fill, t_press, t_scroll, t_back, t_switch,
                t_report_finding, t_propose_case,
            ],
            skills=["exploration"],
            max_turns=max(25, max_steps * 2),
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(task_id, "agent_running", f"模型 {alias} 开始自主逛页面…")
        res = await run_agent(task, settings)

        _sync_progress()
        partial_ok = res.status == "max_turns" and (len(browser_session.steps) > 1 or bool(defect_ids) or bool(case_ids))
        final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
        err_text = "" if partial_ok else "; ".join(res.errors)
        with session_scope() as db2:
            row = db2.get(ExplorationSessionRow, session_id)
            if row:
                row.status = final_status
                row.model = alias
                row.summary = res.result_text[:4000] or f"共执行 {len(browser_session.steps)} 步，访问 {len(browser_session.visited_urls)} 个页面。"
                row.error = err_text
                row.finished_at = datetime.now(UTC)
        _finish_task(
            task_id,
            final_status,
            {
                "session_id": session_id,
                "steps": len(browser_session.steps),
                "pages": len(browser_session.visited_urls),
                "defects": len(defect_ids),
                "proposed_cases": len(case_ids),
                "agent_telemetry": _build_agent_telemetry([("自主探索", res)], ["exploration"]),
            },
            error=err_text,
        )
    except Exception as exc:  # noqa: BLE001
        with session_scope() as db2:
            row = db2.get(ExplorationSessionRow, session_id)
            if row:
                row.status = "failed"
                row.error = f"{type(exc).__name__}: {exc}"
                row.finished_at = datetime.now(UTC)
        _finish_task(task_id, "failed", {"session_id": session_id}, error=f"{type(exc).__name__}: {exc}")
    finally:
        if browser_session is not None:
            from contextlib import suppress

            with suppress(Exception):
                await loop.run_in_executor(pool, browser_session.close)
        pool.shutdown(wait=False)
