"""五维测试用例设计工作流（`case_design`：主设计阶段 + 内嵌独立红蓝对抗评审补漏阶段）。"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool
from sqlalchemy import select

from aqa.agent import runner as _agent_runner
from aqa.agent.runner import AgentResult, AgentTask
from aqa.case_modes import check_errors, regression_kind
from aqa.common import clip_str
from aqa.config import RuntimeSettings, load_models
from aqa.db.case_batch import CaseBatch
from aqa.db.session import session_scope
from aqa.db.tables import (
    BusinessRuleRow,
    KnowledgeDocRow,
    ProjectRow,
    RequirementRow,
    ReviewChecklistRow,
    TestCaseRow,
)
from aqa.workflows.design_modules import CASE_DIMENSIONS, DesignGroup, plan_dimension_groups, plan_groups
from aqa.workflows.kb_sharding import (
    _build_knowledge_doc_alias_map,
    _build_rule_alias_map,
    _catalog_active_rules,
    _catalog_knowledge_docs,
    _compute_kb_coverage,
    _run_kb_sharded_case_design,
    _should_shard_knowledge_docs,
)
from aqa.workflows.review import _make_submit_review_tool
from aqa.workflows.runtime_bridge import (
    _EXPECTATION_ITEM_SCHEMA,
    _TRACE_SCHEMA,
    ALL_BUILTIN_TOOLS,
    BatchContext,
    _build_agent_telemetry,
    _build_rule_code_map,
    _build_web_ui_e2e_design_mandate,
    _case_to_test_point,
    _collect_active_web_ui_surfaces,
    _compose_workflow_system_append,
    _finish_task,
    _make_context_setup,
    _repair_case_expectations_in_memory,
    _resolve_rule_ids_from_codes,
    _set_task_model,
    _text,
    _validate_trace_if_needed,
    db_to_project_config,
    emit_task_event,
)


async def run_case_design(
    task_id: str,
    project_id: str,
    version_id: str,
    requirement_id: str | None,
    dimensions: list[str],
    target: int | None,
    model: str | None,
    custom_prompt: str = "",
    enable_kb_sharding: bool = True,
    defer_review: bool = False,
    project_wide: bool = False,
    case_design_concurrency: int | None = None,
    shared_slots: asyncio.Semaphore | None = None,
) -> None:
    mode = "先生成待审用例，评审另行执行" if defer_review else "生成后独立评审和补漏"
    emit_task_event(task_id, "started", f"开始生成用例，{mode}")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            req = db.get(RequirementRow, requirement_id) if requirement_id else None
            if requirement_id and not req:
                raise KeyError("需求不存在")
            rules = db.scalars(select(BusinessRuleRow).where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")).all()
            knowledge_docs_rows = db.scalars(
                select(KnowledgeDocRow)
                .where(KnowledgeDocRow.project_id == project_id)
                .order_by(KnowledgeDocRow.updated_at.desc())
            ).all()
            docs_catalog = _catalog_knowledge_docs(list(knowledge_docs_rows))
            rules_meta = _catalog_active_rules(list(rules))
            cl = db.scalar(
                select(ReviewChecklistRow)
                .where((ReviewChecklistRow.project_id == project_id) | (ReviewChecklistRow.project_id.is_(None)))
                .order_by(ReviewChecklistRow.project_id.desc(), ReviewChecklistRow.is_default.desc())
            )
            cfg, extra_env = db_to_project_config(db, project_id, version_id)
            ui_surfaces = _collect_active_web_ui_surfaces(db, project_id)
            project_code = proj.code
            req_title = req.title if req else ""
            cl_items = [i for i in (cl.items if cl else []) if i.get("enabled", True)]
            cl_prompt = cl.prompt_instructions if cl else ""
            cl_id_resolved = cl.id if cl else None

        created_ids: list[str] = []
        spec_conflicts: list[dict[str, Any]] = []
        rule_code_to_id = _build_rule_code_map(list(rules))
        alias = load_models().model_for("case_design", model)
        _set_task_model(task_id, alias)
        custom_prompt_clean = (custom_prompt or "").strip()
        default_module = req_title[:40] if req_title else (custom_prompt_clean.splitlines()[0][:24] if custom_prompt_clean else "核心业务")
        default_actor = cfg.accounts[0].alias if cfg.accounts else ""
        existing_repo_paths = [r.path for r in cfg.repos if r.path and r.path.exists()]

        settings = RuntimeSettings()
        if case_design_concurrency is not None and not 1 <= case_design_concurrency <= 4:
            raise ValueError("用例生成并发数必须为 1 到 4")
        if enable_kb_sharding and not requirement_id and _should_shard_knowledge_docs(docs_catalog):
            await _run_kb_sharded_case_design(
                task_id=task_id,
                project_id=project_id,
                version_id=version_id,
                cfg=cfg,
                extra_env=extra_env,
                alias=alias,
                model=model,
                dimensions=list(dimensions or []),
                target=target,
                custom_prompt_clean=custom_prompt_clean,
                project_code=project_code,
                ui_surfaces=ui_surfaces,
                rules_meta=rules_meta,
                docs_catalog=docs_catalog,
                rule_code_to_id=rule_code_to_id,
                cl_items=cl_items,
                cl_prompt=cl_prompt,
                cl_id_resolved=cl_id_resolved,
                default_actor=default_actor,
                existing_repo_paths=existing_repo_paths,
                spec_conflicts=spec_conflicts,
                settings=settings,
                concurrency=case_design_concurrency,
                defer_review=defer_review,
            )
            return

        # 同一任务内仅折叠完全相同的重交。不同角色、条件、预期、溯源等差异交给统一评审。
        saved_by_input: dict[str, dict[str, str]] = {}
        ui_codes_low = {s["code"].lower() for s in ui_surfaces}

        def save_cases(
            args: dict[str, Any], ctx_state: dict[str, Any], group_ids: list[str], group: DesignGroup,
        ) -> dict[str, Any]:
            fallback_module = group.modules[0] if len(group.modules) == 1 else default_module
            raw_list = list(args.get("test_cases") or [])
            valid_db_tables: set[str] = ctx_state.get("valid_db_tables") or set()
            trace_errs: list[str] = []
            # 先汇总整批无效引用再返回，防止模型修正后重交整批时重复创建前半批用例。
            for idx, raw in enumerate(raw_list):
                if group.dimensions and raw.get("dimension") not in group.dimensions:
                    trace_errs.append(f"test_cases[{idx}] 主维度须属于本组：{'、'.join(group.dimensions)}")
                trace_errs.extend(check_errors(raw, f"test_cases[{idx}]"))
                errs = _validate_trace_if_needed(
                    raw.get("trace"),
                    has_trace_key=("trace" in raw),
                    repo_paths=existing_repo_paths,
                    valid_db_tables=valid_db_tables,
                    require_when_provided=True,
                )
                if errs:
                    trace_errs.append(f"test_cases[{idx}]({raw.get('title', '')}): {'；'.join(errs)}")
            if trace_errs:
                return _text({"accepted": False, "errors": trace_errs}, is_error=True)

            saved: list[dict[str, str]] = []
            pending: dict[str, dict[str, str]] = {}
            # 校验、批量入库和更新去重表之间没有 await，且仅在事务成功后发布编号。
            with session_scope() as db2:
                batch = CaseBatch(db2, project_id, project_code)
                for raw in raw_list:
                    module = raw.get("module") or fallback_module
                    key = json.dumps({**raw, "module": module}, sort_keys=True, ensure_ascii=False)
                    previous = pending.get(key) or saved_by_input.get(key)
                    if previous:
                        saved.append(previous)
                        continue
                    r_ids = _resolve_rule_ids_from_codes(raw.get("rule_codes"), rule_code_to_id)
                    raw_surfaces = [str(s).strip() for s in (raw.get("surfaces") or []) if str(s).strip()]
                    try:
                        _, norm_exps_saved = _repair_case_expectations_in_memory(raw.get("expectations"))
                    except Exception:  # noqa: BLE001
                        norm_exps_saved = raw.get("expectations") or []
                    has_ui_exp = any(isinstance(e, dict) and e.get("check") == "ui" for e in norm_exps_saved)
                    default_kinds = (
                        ["ui", "api"]
                        if (raw_surfaces and raw_surfaces[0].lower() in ui_codes_low and has_ui_exp)
                        else (["ui"] if (raw.get("dimension") == "ux" or has_ui_exp) else ["api"])
                    )
                    kinds = raw.get("kinds") or default_kinds
                    actor_val = raw["actor"]
                    actors_val = raw.get("actors") or ([actor_val] if actor_val else [])
                    row = batch.add(
                        version_id=version_id,
                        requirement_id=requirement_id,
                        title=clip_str(raw["title"], 300),
                        module=clip_str(module, 128),
                        dimension=raw["dimension"],
                        priority=raw["priority"],
                        kinds=kinds,
                        surfaces=raw_surfaces,
                        actor=clip_str(actor_val, 64),
                        actors=actors_val,
                        preconditions=raw.get("preconditions") or [],
                        setup_steps=raw.get("setup_steps") or [],
                        steps=raw["steps"],
                        teardown_steps=raw.get("teardown_steps") or [],
                        expectations=norm_exps_saved,
                        rule_ids=r_ids,
                        trace=raw.get("trace") or {},
                        rationale=raw.get("rationale", ""),
                        status="in_review",
                        regression_kind=regression_kind(kinds, norm_exps_saved, raw["dimension"]),
                        created_by={"task_id": task_id, "workflow": "case_design", "model": alias},
                    )
                    pending[key] = {"id": row.id, "code": row.code, "title": row.title}
                    saved.append(pending[key])
            saved_by_input.update(pending)
            # 重复提交的分组也确实产出了该场景。汇总后按 ID 只评审一次。
            group_ids.extend(item["id"] for item in saved)
            if pending:
                emit_task_event(task_id, "cases_saved", f"已保存 {len(pending)} 条测试用例", {"items": list(pending.values())})
            return _text({"saved": saved, "reused": len(saved) - len(pending)})

        target_section = (
            f"## 关联目标需求\n- 需求名称：{req_title}\n- 完整需求、附件解析与原型图位于 `.aqa-context/requirements/CURRENT_REQUIREMENT.md` 与 `.aqa-context/requirements/` 目录（无截断）。"
            if req_title
            else "## 生成模式：自主全量分析（未指定需求文档）\n请结合人工测试目标、`.aqa-context/rules/`、`.aqa-context/code_map/`、`.aqa-context/git/`、`.aqa-context/db/` 与 `.aqa-context/knowledge/`，主动识别高价值业务流程、越权与边界缺陷场景。"
        )
        focus_section = (
            f"\n## 人工补充测试目标 / 用例作用说明（最高优先级聚焦）\n{custom_prompt_clean}\n"
            if custom_prompt_clean
            else ""
        )

        web_ui_mandate_design = _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_design")
        kb_single_hint = (
            f"\n- 项目知识库共 {len(docs_catalog)} 份文档（索引 `.aqa-context/knowledge/INDEX.md`）：请结合文档内容设计用例，在 `trace.doc_refs` 中填写真实文档路径，并在 `rule_codes` 中引用相关业务规则编号。"
            if (not requirement_id and docs_catalog)
            else ""
        )
        target_count = max(0, int(target or 0))
        concurrency = case_design_concurrency or settings.case_design_concurrency
        # 全自动已按覆盖率拆分的子任务不再分组。
        if not enable_kb_sharding:
            concurrency = 1
        # 全自动并行处理多个需求时共用名额，评审也占一个名额，避免嵌套并发相乘。
        slots = shared_slots or asyncio.Semaphore(concurrency)
        reader_limit = 0 if shared_slots is not None or concurrency < 2 else min(settings.evidence_subagents, concurrency)

        async def run_agent(task: AgentTask) -> AgentResult:
            async with slots:
                return await _agent_runner.run_agent(task, settings)

        scope = "" if project_wide else custom_prompt_clean
        if req and not scope:
            scope = "\n".join([req.title, req.summary or "", req.acceptance_criteria_md or ""])
        groups = plan_groups(rules_meta, scope=scope, target=target_count, concurrency=concurrency)
        agent_runs: list[tuple[str, AgentResult]] = []
        group_results: list[dict[str, Any]] = []
        design_errors: list[str] = []
        final_manifest = None

        async def design_group(
            index: int, group: DesignGroup, batch: BatchContext | None, group_ids: list[str],
        ) -> tuple[AgentResult, dict[str, Any] | None]:
            sub_id = f"{task_id}-{group_kind}-{index}" if group.scope else task_id
            label = f"{group_label}设计 {index} · {'、'.join(group.scope)}" if group.scope else "多维度测试设计智能体"
            state, prepare_hook1, base_tools1, extra_read_roots1 = _make_context_setup(
                project_id=project_id,
                cfg=cfg,
                extra_env=extra_env,
                sub_task_id=sub_id,
                batch_context=batch,
                task_id=task_id,
                workflow="case_design",
                model=alias,
                version_id=version_id,
                requirement_id=requirement_id,
                spec_conflicts=spec_conflicts,
            )

            @tool(
                "save_test_cases",
                "批量保存生成的测试用例（每批最多 15 条），自动校验 trace 真实性并关联当前版本与需求，状态为待评审。",
                {
                    "type": "object",
                    "properties": {
                        "test_cases": {
                            "type": "array",
                            "maxItems": 15,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "title": {"type": "string"},
                                    "module": {"type": "string"},
                                    "dimension": {"type": "string", "enum": list(group.dimensions or CASE_DIMENSIONS)},
                                    "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                                    "kinds": {"type": "array", "items": {"type": "string"}},
                                    "surfaces": {"type": "array", "items": {"type": "string"}},
                                    "actor": {"type": "string"},
                                    "actors": {"type": "array", "items": {"type": "string"}},
                                    "preconditions": {"type": "array", "items": {"type": "string"}},
                                    "setup_steps": {"type": "array", "items": {"type": "string"}},
                                    "steps": {"type": "array", "items": {"type": "string"}},
                                    "teardown_steps": {"type": "array", "items": {"type": "string"}},
                                    "expectations": {"type": "array", "items": _EXPECTATION_ITEM_SCHEMA},
                                    "rule_codes": {"type": "array", "items": {"type": "string"}},
                                    "trace": _TRACE_SCHEMA,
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
                return save_cases(args, state, group_ids, group)

            covered = ", ".join(group.dimensions or dimensions)
            target_count = group.target
            coverage_guidance = (
                f"- 覆盖维度：{covered}，目标约 {target_count} 条以上高价值用例；"
                if target_count > 0
                else (
                    f"- 覆盖维度：{covered}；**不设固定生成条数**，请按需求复杂度、业务规则数量、"
                    "接口/页面覆盖范围、状态组合与风险密度自行决定用例数量，覆盖完整与高捕获率优先。"
                )
            )

            prompt = f"""# 多维度测试用例设计（阶段一：主设计）
项目：{cfg.name}（{project_id}）
{target_section}
{focus_section}{web_ui_mandate_design}
## 本次取证顺序
1. 从 `.aqa-context/INDEX.md` 定位当前需求、变更、规则与已有用例，优先处理本范围未覆盖项。
2. 结合 `code_map/coverage_ledger.md` 和 `code_map/code_risk_hints.md` 选择关键路径。只读相关章节与源码，原型图按需调用 `inspect_image`。
3. 已核对的事实复用。存在冲突时调用 `mcp__aqa__report_spec_conflict`，不得按错误实现降低预期。
{group.instructions(index, groups)}{coverage_guidance}
- 写操作用例必须写清 `setup_steps` 与 `teardown_steps`，每条预期必须具体可判定并给出 `key_values`；
- 每条用例必须填写真实 `trace`（`code_refs`、`api_endpoints`、`db_tables`、`doc_refs`），逐批调用 `mcp__aqa__save_test_cases` 保存。{kb_single_hint}
"""
            task1 = AgentTask(
                workflow="case_design",
                project=cfg,
                model=alias,
                task_id=sub_id,
                prompt=prompt,
                label=label,
                system_append=_compose_workflow_system_append(
                    "你是资深多维度测试设计专家，按 test-design 技能生成并保存可验证用例。",
                    preferred_attr="CASE_DESIGN_SYSTEM",
                ),
                builtin_tools=ALL_BUILTIN_TOOLS,
                evidence_subagents=reader_limit if len(groups) == 1 else 0,
                mcp_tools=[*base_tools1, save_test_cases_tool],
                skills=["test-design"],
                max_turns=settings.max_turns_case_design,
                extra_read_roots=extra_read_roots1,
                prepare_workdir_hook=prepare_hook1,
                on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
            )
            emit_task_event(task_id, "agent_running", f"{label} 正在研读上下文并设计测试用例…")
            return await run_agent(task1), state["manifest"]

        with tempfile.TemporaryDirectory(prefix="aqa-design-") as temp:
            batch = BatchContext(Path(temp), project_id, version_id, requirement_id)
            use_ledger = (
                len(groups) == 1 and not scope and bool(existing_repo_paths) and concurrency > 1 and target_count != 1
            )
            if use_ledger:
                await batch.prepare()
                ledger = batch.root / ".aqa-context/code_map/coverage_ledger.json"
                shards = json.loads(await asyncio.to_thread(ledger.read_text, encoding="utf-8"))["shards"]
                groups = plan_groups(
                    rules_meta, scope=scope, target=target_count, concurrency=concurrency, api_shards=shards,
                )
            if len(groups) == 1 and case_design_concurrency and concurrency > 1:
                groups = plan_dimension_groups(dimensions, target_count, concurrency)
            group_kind, group_label = ("dimension", "测试维度") if groups[0].dimensions else ("module", "业务模块")
            mode = f"{group_kind}s" if len(groups) > 1 else "single"
            if len(groups) == 1:
                res1, final_manifest = await design_group(1, groups[0], batch if use_ledger else None, created_ids)
                agent_runs.append(("多维度测试设计", res1))
                if res1.status == "max_turns" and not created_ids:
                    design_errors.append(f"AI 达到单次最大分析轮数（{settings.max_turns_case_design} 轮）尚未生成用例，可重试或拆分需求")
                elif res1.status not in ("completed", "max_turns"):
                    design_errors.append("; ".join(res1.errors) or res1.status)
            else:
                emit_task_event(task_id, "progress", f"按{group_label}并行设计，共 {len(groups)} 组", {
                    "mode": mode, "groups": [list(group.scope) for group in groups],
                })
                group_ids: list[list[str]] = [[] for _ in groups]
                # 收齐所有结果再进入评审。某组异常时保留其已提交批次和其他组的产出。
                outputs = await asyncio.gather(*(
                    design_group(i, group, batch, group_ids[i - 1]) for i, group in enumerate(groups, 1)
                ), return_exceptions=True)
                for group, ids, output in zip(groups, group_ids, outputs, strict=True):
                    label = "、".join(group.scope)
                    ids = list(dict.fromkeys(ids))
                    created_ids.extend(ids)
                    if isinstance(output, BaseException):
                        if not isinstance(output, Exception):
                            raise output
                        status, detail = "failed", f"{type(output).__name__}: {output}"
                    else:
                        result, manifest = output
                        final_manifest = final_manifest or manifest
                        agent_runs.append((f"{group_label}设计 · {label}", result))
                        status, detail = result.status, "; ".join(result.errors)
                    if status == "completed" and not ids:
                        status, detail = "failed", "未生成用例"
                    if status != "completed":
                        design_errors.append(f"{label}：{detail or status}")
                    group_results.append({
                        mode: list(group.scope), "target": group.target,
                        "count": len(ids), "status": status, "error": detail,
                    })

        created_ids = list(dict.fromkeys(created_ids))
        used_skills: list[str] = ["test-design"]
        critic_review_saved: dict[str, Any] = {}
        critic_status = "deferred" if defer_review else "skipped"
        critic_error = ""

        # 阶段二：内嵌独立红蓝对抗评审与补漏智能体
        if created_ids and not defer_review:
            review_cases_payload: list[dict[str, Any]] = []
            with session_scope() as db:
                stage1_cases = db.scalars(
                    select(TestCaseRow).where(TestCaseRow.id.in_(created_ids)).order_by(TestCaseRow.code)
                ).all()
                for c in stage1_cases:
                    try:
                        tp_c = _case_to_test_point(c)
                        norm_exps_c = [e.model_dump(mode="json") for e in tp_c.expectations]
                    except Exception as exc:  # noqa: BLE001
                        emit_task_event(
                            task_id,
                            "case_conversion_warning",
                            f"红蓝对抗评审跳过损坏用例 {getattr(c, 'code', '') or getattr(c, 'id', '')}：{type(exc).__name__}: {exc}",
                            {"case_id": getattr(c, "id", None), "case_code": getattr(c, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                            db=db,
                        )
                        continue
                    review_cases_payload.append(
                        {
                            "id": c.id,
                            "code": c.code,
                            "title": c.title,
                            "module": c.module,
                            "dimension": c.dimension,
                            "priority": c.priority,
                            "kinds": c.kinds or [],
                            "surfaces": c.surfaces or [],
                            "actor": c.actor,
                            "actors": c.actors or [],
                            "preconditions": c.preconditions or [],
                            "setup_steps": c.setup_steps or [],
                            "steps": c.steps or [],
                            "teardown_steps": c.teardown_steps or [],
                            "expectations": norm_exps_c,
                            "rule_ids": c.rule_ids or [],
                            "trace": c.trace or {},
                            "rationale": c.rationale,
                        }
                    )

            critic_alias = load_models().model_for("case_review", model)
            stage2_task_id = f"{task_id}-critic"
            review_input = {
                "scope_title": req_title or f"用例设计红蓝对抗评审（{len(review_cases_payload)} 条）",
                "checklist": cl_items,
                "prompt_instructions": cl_prompt,
                "auto_fix": True,
                "cases": review_cases_payload,
            }
            ctx_state2, prepare_hook2, base_tools2, extra_read_roots2 = _make_context_setup(
                project_id=project_id,
                cfg=cfg,
                extra_env=extra_env,
                sub_task_id=stage2_task_id,
                task_id=task_id,
                workflow="case_review",
                model=critic_alias,
                version_id=version_id,
                requirement_id=requirement_id,
                extra_files={"review_input.json": review_input},
                spec_conflicts=spec_conflicts,
            )
            critic_submit_tool = _make_submit_review_tool(
                task_id=task_id,
                project_id=project_id,
                project_code=project_code,
                version_id=version_id,
                requirement_id=requirement_id,
                checklist_id=cl_id_resolved,
                alias=critic_alias,
                workflow="case_review",
                auto_fix=True,
                rule_code_to_id=rule_code_to_id,
                default_module=default_module,
                default_actor=default_actor,
                existing_repo_paths=existing_repo_paths,
                ctx_state=ctx_state2,
                review_saved=critic_review_saved,
            )
            web_ui_mandate_critic = _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_review")
            group_review = ""
            if group_results:
                group_review = (
                    f"本轮按{group_label}并行生成，分工与产出为 {json.dumps(group_results, ensure_ascii=False)}。"
                    "请跨组核对重复场景、遗漏的模块和测试维度、状态流转和跨端完整流程，保留不同角色、边界与异常分支。"
                    f"原始测试目标：{custom_prompt_clean}。覆盖维度：{', '.join(dimensions)}。"
                )
            critic_prompt = f"""# 红蓝对抗用例评审与自动补漏（阶段二）
你是独立的对抗评审专家（蓝军 Critic），刚刚有设计智能体生成了 {len(review_cases_payload)} 条待审用例。
- 待评审用例与检查清单位于 `.aqa-context/review_input.json`；
- 全量需求原文、原型图、业务规则、`code_map` 接口权限表、数据库 `account_data_map.md` 与本地源码位于 `.aqa-context/`（先读 `.aqa-context/INDEX.md`）。
{group_review}{web_ui_mandate_critic}
## 对抗核查重点
1. 核查是否存在**白盒顺从偏差**（看着有 Bug 的源码降低了断言预期），若源码违背需求/规则必须修正为抓 Bug 预期并调用 `mcp__aqa__report_spec_conflict`；
2. 核查是否遗漏关键分支、越权/跨部门隔离、状态机非法跃迁、边界异常、跨端同步或高危接口，将漏测场景以**完整结构化对象**写入 `missing_scenarios`（平台将自动实例化落库）；
3. 核查 `actor`/`surfaces`/`kinds`/`setup_steps`/`teardown_steps`/`expectations`/`trace` 准确性：
   - 瑕疵用例判 `needs_revision` 并在 `revised` 中直接给出修订字段（支持全字段修正）；
   - 重复或无效草稿判 `reject`（平台将自动置为 `rejected` 淘汰）；
4. 完成核查后调用 `mcp__aqa__submit_review` 一次性闭环落库。
"""
            task2 = AgentTask(
                workflow="case_review",
                project=cfg,
                model=critic_alias,
                task_id=stage2_task_id,
                prompt=critic_prompt,
                label="红蓝对抗评审与补漏智能体",
                system_append=_compose_workflow_system_append(
                    "你是苛刻的独立红蓝对抗测试评审专家，遵循 case-review 技能，对照需求/规则/源码/库表逐条挑刺、修订并补齐漏测场景。",
                    preferred_attr="CASE_REVIEW_SYSTEM",
                ),
                builtin_tools=ALL_BUILTIN_TOOLS,
                evidence_subagents=reader_limit,
                mcp_tools=[*base_tools2, critic_submit_tool],
                skills=["case-review"],
                max_turns=settings.max_turns_case_review,
                extra_read_roots=extra_read_roots2,
                prepare_workdir_hook=prepare_hook2,
                on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
            )
            emit_task_event(task_id, "critic_started", f"启动阶段二红蓝对抗评审与补漏智能体（模型 {critic_alias}）…")
            res2 = await run_agent(task2)
            critic_status = str(getattr(res2, "status", "") or "failed")
            critic_error = "; ".join(getattr(res2, "errors", None) or [])
            agent_runs.append(("红蓝对抗评审与补漏", res2))
            used_skills.append("case-review")
            if final_manifest is None:
                final_manifest = ctx_state2["manifest"]

        # 补漏用例也要交给后续阶段，但需单独保留来源，避免把新场景当成本轮已评审通过的用例。
        supplemented_ids = list(critic_review_saved.get("supplemented_case_ids") or [])
        all_created_ids = list(dict.fromkeys([*created_ids, *supplemented_ids]))
        final_status = "failed" if design_errors else "completed"
        err_text = "；".join(design_errors)
        design_result: dict[str, Any] = {
            "created_case_ids": all_created_ids,
            "stage1_case_ids": created_ids,
            "supplemented_case_ids": supplemented_ids,
            "count": len(all_created_ids),
            "turns": sum(r.num_turns for _, r in agent_runs),
            "critic_review": critic_review_saved,
            "critic_status": critic_status,
            "critic_error": critic_error,
            "spec_conflicts": spec_conflicts,
            "agent_telemetry": _build_agent_telemetry(agent_runs, used_skills, context_manifest=final_manifest),
        }
        if group_results:
            design_result[f"{group_kind}_groups"] = group_results
            design_result["sharding"] = {
                "enabled": True, "mode": mode, "shards_total": len(group_results),
                "shards_completed": sum(group["status"] == "completed" for group in group_results),
            }
        if not requirement_id and docs_catalog:
            alias_map_single = _build_knowledge_doc_alias_map(docs_catalog)
            rule_alias_single = _build_rule_alias_map(rules_meta)
            single_cov = _compute_kb_coverage(
                docs_catalog, rules_meta, all_created_ids, alias_map_single, rule_alias_single
            )
            single_cov["mode"] = mode
            design_result["coverage"] = single_cov
            design_result.setdefault("sharding", {"enabled": False, "mode": "single"})
        _finish_task(task_id, final_status, design_result, error=err_text)
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")

