"""业务规则与跨端交互契约提炼工作流（`rule_extraction`）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool
from sqlalchemy import select

from aqa.agent import runner as _agent_runner
from aqa.agent.runner import AgentTask
from aqa.common import clip_str
from aqa.config import RuntimeSettings, load_models
from aqa.db.session import session_scope
from aqa.db.tables import (
    AgentTaskRow,
    BusinessRuleRow,
    KnowledgeDocRow,
    ProjectRow,
    SurfaceContractRow,
)
from aqa.db.utils import (
    collect_project_repos,
)
from aqa.ingest.parser import scan_local_repo_summary
from aqa.workflows.kb_sharding import (
    _build_knowledge_doc_alias_map,
    _catalog_knowledge_docs,
    _compute_rule_extraction_coverage,
    _run_kb_sharded_rule_extraction,
    _should_shard_knowledge_docs,
)
from aqa.workflows.runtime_bridge import (
    _TRACE_SCHEMA,
    ALL_BUILTIN_TOOLS,
    _build_agent_telemetry,
    _compose_workflow_system_append,
    _finish_task,
    _make_context_setup,
    _next_code,
    _set_task_model,
    _text,
    _validate_trace_if_needed,
    db_to_project_config,
    emit_task_event,
)


async def run_rule_extraction(task_id: str, project_id: str, knowledge_doc_ids: list[str], scan_repos: bool, model: str | None) -> None:
    emit_task_event(task_id, "started", "开始整理历史资料、扫描代码库并提炼业务规则与多端契约")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError(f"项目不存在: {project_id}")
            task = db.get(AgentTaskRow, task_id)
            version_id = task.version_id if task else None
            repo_entries = collect_project_repos(db, project_id, version_id) if scan_repos else []

        scanned_docs: list[str] = []
        # 同一路径只扫描一次。版本包由上下文直接读取，不能写进项目共享知识库。
        unique_repos = {
            r["local_path"]: r for r in repo_entries if r["local_path"] and not r.get("snapshot_id")
        }
        scan_limit = asyncio.Semaphore(4)

        async def scan(path: str) -> str:
            async with scan_limit:
                return await asyncio.to_thread(scan_local_repo_summary, Path(path))

        summaries = await asyncio.gather(*(scan(path) for path in unique_repos))
        for repo_item, summary_md in zip(unique_repos.values(), summaries, strict=True):
            with session_scope() as db:
                existing_scan = db.scalar(
                    select(KnowledgeDocRow).where(
                        KnowledgeDocRow.project_id == project_id,
                        KnowledgeDocRow.category == "code_scan",
                        KnowledgeDocRow.source_file == repo_item["local_path"],
                    )
                )
                if existing_scan:
                    existing_scan.title = f"代码库扫描：{repo_item['name']}"
                    existing_scan.content_md = summary_md
                    existing_scan.updated_by = "aqa-rule-extraction"
                    db.flush()
                    scanned_docs.append(existing_scan.id)
                else:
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
            cfg, extra_env = db_to_project_config(db, project_id, version_id)
            knowledge_docs_rows = db.scalars(
                select(KnowledgeDocRow)
                .where(KnowledgeDocRow.project_id == project_id)
                .order_by(KnowledgeDocRow.updated_at.desc())
            ).all()
            all_docs = _catalog_knowledge_docs(list(knowledge_docs_rows))
        focus_doc_ids = {str(x).strip() for x in [*knowledge_doc_ids, *scanned_docs] if str(x).strip()}
        docs_scope = [d for d in all_docs if d["id"] in focus_doc_ids] if knowledge_doc_ids else list(all_docs)

        settings = RuntimeSettings()
        rules_created: list[str] = []
        rules_updated: list[str] = []
        contracts_saved: list[str] = []
        spec_conflicts: list[dict[str, Any]] = []

        if settings.task_token_secret:
            alias = load_models().model_for("rule_extraction", model)
            _set_task_model(task_id, alias)
            existing_repo_paths = [r.path for r in cfg.repos if r.path and r.path.exists()]

            if _should_shard_knowledge_docs(docs_scope):
                await _run_kb_sharded_rule_extraction(
                    task_id=task_id,
                    project_id=project_id,
                    version_id=version_id,
                    cfg=cfg,
                    extra_env=extra_env,
                    alias=alias,
                    model=model,
                    docs_scope=docs_scope,
                    all_docs=all_docs,
                    scanned_docs=scanned_docs,
                    existing_repo_paths=existing_repo_paths,
                    settings=settings,
                )
                return

            ctx_state, prepare_hook, base_tools, extra_read_roots = _make_context_setup(
                project_id=project_id,
                version_id=version_id,
                cfg=cfg,
                extra_env=extra_env,
                sub_task_id=task_id,
                task_id=task_id,
                workflow="rule_extraction",
                model=alias,
                spec_conflicts=spec_conflicts,
            )

            _rule_item_schema = {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "可选：若更新已有规则请传其编号（如 BR-0001），留空则按 (module, title) 自动去重或新建"},
                    "title": {"type": "string"},
                    "module": {"type": "string"},
                    "surface_code": {"type": "string"},
                    "category": {"type": "string", "enum": ["business", "permission", "calc", "state", "validation", "integration", "security"]},
                    "content": {"type": "string"},
                    "trace": _TRACE_SCHEMA,
                },
                "required": ["title", "category", "content"],
            }

            def _upsert_rules_batch(items: list[dict[str, Any]]) -> dict[str, Any]:
                valid_db_tables: set[str] = ctx_state.get("valid_db_tables") or set()
                trace_errs: list[str] = []
                for idx, item in enumerate(items):
                    errs = _validate_trace_if_needed(
                        item.get("trace"),
                        has_trace_key=("trace" in item),
                        repo_paths=existing_repo_paths,
                        valid_db_tables=valid_db_tables,
                        require_when_provided=True,
                    )
                    if errs:
                        trace_errs.append(f"rules[{idx}]({item.get('title', '')}): {'；'.join(errs)}")
                if trace_errs:
                    return _text({"accepted": False, "errors": trace_errs}, is_error=True)

                created_batch: list[dict[str, str]] = []
                updated_batch: list[dict[str, str]] = []
                with session_scope() as db2:
                    existing_all = db2.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id)).all()
                    by_code = {r.code: r for r in existing_all}
                    by_mod_title = {
                        ((r.module or "").strip().lower(), (r.title or "").strip().lower()): r
                        for r in existing_all
                    }
                    for item in items:
                        req_code = str(item.get("code") or "").strip()
                        mod = clip_str(item.get("module"), 128)
                        title = clip_str(item["title"], 200)
                        # 优先沿用明确的规则编号。模型漏填或给出未知编号时，再按模块和标题识别重复提炼。
                        existing = by_code.get(req_code) if req_code else None
                        if existing is None:
                            existing = by_mod_title.get((mod.lower(), title.lower()))

                        if existing is not None:
                            existing.title = title
                            if mod:
                                existing.module = mod
                            if item.get("surface_code"):
                                existing.surface_code = clip_str(item["surface_code"], 48)
                            existing.category = clip_str(item["category"], 48, default="business")
                            existing.content = item["content"]
                            if item.get("trace"):
                                existing.trace = item["trace"]
                            existing.status = "active"
                            existing.version = (existing.version or 1) + 1
                            existing.updated_by = "aqa-rule-extraction"
                            db2.flush()
                            rules_updated.append(existing.code)
                            updated_batch.append({"code": existing.code, "title": existing.title, "action": "updated"})
                        else:
                            code = _next_code(db2, BusinessRuleRow, project_id, "BR")
                            row = BusinessRuleRow(
                                project_id=project_id,
                                code=code,
                                title=title,
                                module=mod,
                                surface_code=clip_str(item.get("surface_code"), 48),
                                category=clip_str(item["category"], 48, default="business"),
                                content=item["content"],
                                trace=item.get("trace") or {},
                                source="import",
                                updated_by="aqa-rule-extraction",
                            )
                            db2.add(row)
                            db2.flush()
                            by_code[code] = row
                            by_mod_title[(mod.lower(), title.lower())] = row
                            rules_created.append(code)
                            created_batch.append({"code": code, "title": title, "action": "created"})

                for s in created_batch:
                    emit_task_event(task_id, "rule_created", f"沉淀规则 {s['code']}: {s['title']}")
                for s in updated_batch:
                    emit_task_event(task_id, "rule_updated", f"更新规则 {s['code']}: {s['title']}")
                return _text(
                    {
                        "saved": created_batch + updated_batch,
                        "created": created_batch,
                        "updated": updated_batch,
                        "count": len(created_batch) + len(updated_batch),
                    }
                )

            @tool(
                "save_business_rules",
                "批量沉淀或增量更新项目业务规则（支持传 code 或按 module+title 自动去重更新，并校验 trace 真实性）。",
                {"type": "object", "properties": {"rules": {"type": "array", "items": _rule_item_schema}}, "required": ["rules"]},
            )
            async def save_rules_batch_tool(args: dict[str, Any]) -> dict[str, Any]:
                return _upsert_rules_batch(list(args.get("rules") or []))

            @tool(
                "create_business_rule",
                "沉淀或更新单条项目业务规则（多条规则优先使用 save_business_rules 批量提交）。",
                _rule_item_schema,
            )
            async def create_rule_tool(args: dict[str, Any]) -> dict[str, Any]:
                return _upsert_rules_batch([args])

            @tool(
                "save_surface_contracts",
                "批量沉淀或更新多端交互契约（SurfaceContractRow：发起端 -> 接收端、共享接口、共享库表与同步约束）。",
                {
                    "type": "object",
                    "properties": {
                        "contracts": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "source_surface": {"type": "string"},
                                    "target_surface": {"type": "string"},
                                    "shared_apis": {"type": "array", "items": {"type": "string"}},
                                    "shared_tables": {"type": "array", "items": {"type": "string"}},
                                    "description": {"type": "string"},
                                },
                                "required": ["name", "source_surface", "target_surface"],
                            },
                        }
                    },
                    "required": ["contracts"],
                },
            )
            async def save_surface_contracts_tool(args: dict[str, Any]) -> dict[str, Any]:
                items = args.get("contracts") or []
                saved_list: list[dict[str, str]] = []
                with session_scope() as db2:
                    existing_contracts = db2.scalars(
                        select(SurfaceContractRow).where(SurfaceContractRow.project_id == project_id)
                    ).all()
                    by_name = {(c.name or "").strip().lower(): c for c in existing_contracts}
                    by_pair = {(c.source_surface, c.target_surface): c for c in existing_contracts}
                    for item in items:
                        cname = clip_str(item["name"], 128)
                        src_s = clip_str(item["source_surface"], 48)
                        tgt_s = clip_str(item["target_surface"], 48)
                        existing = by_name.get(cname.lower()) or by_pair.get((src_s, tgt_s))
                        if existing is not None:
                            existing.name = cname
                            existing.source_surface = src_s
                            existing.target_surface = tgt_s
                            existing.shared_apis = list(item.get("shared_apis") or existing.shared_apis or [])
                            existing.shared_tables = list(item.get("shared_tables") or existing.shared_tables or [])
                            existing.description = str(item.get("description") or existing.description or "")
                            db2.flush()
                            contracts_saved.append(existing.name)
                            saved_list.append({"id": existing.id, "name": existing.name, "action": "updated"})
                        else:
                            row = SurfaceContractRow(
                                project_id=project_id,
                                name=cname,
                                source_surface=src_s,
                                target_surface=tgt_s,
                                shared_apis=list(item.get("shared_apis") or []),
                                shared_tables=list(item.get("shared_tables") or []),
                                description=str(item.get("description") or ""),
                            )
                            db2.add(row)
                            db2.flush()
                            by_name[cname.lower()] = row
                            by_pair[(src_s, tgt_s)] = row
                            contracts_saved.append(row.name)
                            saved_list.append({"id": row.id, "name": row.name, "action": "created"})
                for item in saved_list:
                    emit_task_event(task_id, "contract_saved", f"沉淀多端契约：{item['name']}（{item['action']}）")
                return _text({"saved": saved_list, "count": len(saved_list)})

            focus_ids_note = (
                f"\n- 本次重点关注的新导入/扫描知识库文档 ID：{knowledge_doc_ids + scanned_docs}\n"
                if (knowledge_doc_ids or scanned_docs)
                else ""
            )
            prompt = (
                f"# 项目业务规则与多端契约全量提炼\n"
                f"项目：{cfg.name}（{project_id}）\n"
                f"{focus_ids_note}\n"
                "## 原生上下文挂载（无截断，请直接按需精读）\n"
                "- 先阅读 `.aqa-context/INDEX.md` 掌握项目全貌；\n"
                "- 重点精读 `.aqa-context/knowledge/`（全部历史需求/原型/文档全文及内嵌图）、`.aqa-context/code_map/`（全仓后端接口/权限注解/DTO 与前端路由指令）、"
                "`.aqa-context/db/`（DDL、状态枚举分布、字典小表、账号数据归属）、`.aqa-context/rules/all_rules.md`（已有规则，避免重复）；\n"
                "- 按仓库或模块并行核实互相独立的证据，汇总后去重；\n"
                "- 若遇到原型图或文档内嵌流程图需要视觉核验，调用 `mcp__aqa__inspect_image`。\n\n"
                "## 输出要求（无数量上限，追求全面与精准）\n"
                "1. 全面提炼业务规则（覆盖权限控制、计算口径、状态流转、参数校验、并发/幂等约束、跨端协同、安全隔离）；\n"
                "2. 对 `.aqa-context/rules/` 中已有规则若需修订，传原 `code` 执行增量更新，禁止盲目重复创建；\n"
                "3. 每条规则均附带真实 `trace`（`code_refs`、`api_endpoints`、`db_tables`、`doc_refs`），调用 `mcp__aqa__save_business_rules` 批量保存；\n"
                "4. 若项目含多个端（surfaces），同步从前后端 `code_map` 与共享库表提炼多端契约并调用 `mcp__aqa__save_surface_contracts`；\n"
                "5. 若发现需求文档/规则与源码实现存在冲突，或源码明显缺失鉴权/边界校验，立即调用 `mcp__aqa__report_spec_conflict` 登记待确认冲突单。\n"
            )
            task = AgentTask(
                workflow="rule_extraction",
                project=cfg,
                model=alias,
                task_id=task_id,
                label="业务规则与契约提炼智能体",
                prompt=prompt,
                system_append=_compose_workflow_system_append(
                    "你是资深业务架构与质量保障专家。请充分利用 .aqa-context/ 全量挂载资料，"
                    "建立全面、精准、可溯源且无重复的项目业务规则与多端契约。"
                ),
                builtin_tools=ALL_BUILTIN_TOOLS,
                evidence_subagents=settings.evidence_subagents,
                mcp_tools=[*base_tools, save_rules_batch_tool, create_rule_tool, save_surface_contracts_tool],
                skills=[],
                max_turns=settings.max_turns_rule_extraction,
                extra_read_roots=extra_read_roots,
                prepare_workdir_hook=prepare_hook,
                on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
            )
            emit_task_event(task_id, "agent_running", f"调用模型 {alias} 深度提炼业务规则与多端契约…")
            res = await _agent_runner.run_agent(task, settings)
            # 工具调用已经独立写库。轮次耗尽时只要有落库成果，就保留这些成果并通过提示说明提前结束。
            partial_ok = res.status == "max_turns" and (len(rules_created) > 0 or len(rules_updated) > 0 or len(contracts_saved) > 0)
            final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
            note = (
                f"已达单次最大分析轮数（{settings.max_turns_rule_extraction} 轮），本次已沉淀新增 {len(rules_created)} 条、更新 {len(rules_updated)} 条业务规则"
                if partial_ok
                else ""
            )
            err_text = "" if partial_ok else (
                f"AI 达到单次最大分析轮数（{settings.max_turns_rule_extraction} 轮）但尚未沉淀规则，建议检查资料或重试"
                if res.status == "max_turns"
                else "; ".join(res.errors)
            )
            single_result: dict[str, Any] = {
                "scanned_docs": scanned_docs,
                "rules_created": rules_created,
                "rules_updated": rules_updated,
                "contracts_saved": contracts_saved,
                "spec_conflicts": spec_conflicts,
                "agent_status": res.status,
                "agent_telemetry": _build_agent_telemetry([("业务规则提炼", res)], [], context_manifest=ctx_state["manifest"]),
                **({"note": note} if note else {}),
            }
            if docs_scope:
                touched_single = list(dict.fromkeys([*rules_created, *rules_updated]))
                single_cov = _compute_rule_extraction_coverage(
                    project_id,
                    docs_scope,
                    touched_single,
                    _build_knowledge_doc_alias_map(all_docs),
                    mode="rules_single",
                )
                single_cov["rules_created"] = len(set(rules_created))
                single_cov["rules_updated"] = len(set(rules_updated))
                single_result["coverage"] = single_cov
                single_result["sharding"] = {"enabled": False, "mode": "single"}
            _finish_task(task_id, final_status, single_result, error=err_text)
        else:
            _finish_task(
                task_id,
                "completed",
                {"scanned_docs": scanned_docs, "rules_created": [], "note": "已完成文件解析与代码扫描；配置模型密钥后可自动 AI 提炼规则"},
            )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")

