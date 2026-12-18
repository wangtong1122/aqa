"""五维测试用例设计工作流（`case_design`：主设计阶段 + 内嵌独立红蓝对抗评审补漏阶段）。"""

from __future__ import annotations

from typing import Any

from claude_agent_sdk import tool
from sqlalchemy import select

from aqa.agent import runner as _agent_runner
from aqa.agent.runner import AgentResult, AgentTask
from aqa.common import clip_str
from aqa.config import RuntimeSettings, load_models
from aqa.db.session import session_scope
from aqa.db.tables import (
    BusinessRuleRow,
    KnowledgeDocRow,
    ProjectRow,
    RequirementRow,
    ReviewChecklistRow,
    TestCaseRow,
)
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
    _build_agent_telemetry,
    _build_rule_code_map,
    _build_web_ui_e2e_design_mandate,
    _case_to_test_point,
    _collect_active_web_ui_surfaces,
    _compose_workflow_system_append,
    _finish_task,
    _make_context_setup,
    _next_code,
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
) -> None:
    emit_task_event(task_id, "started", "开始 AI 多维度测试用例生成（含红蓝对抗评审与补漏闭环）")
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
                settings=RuntimeSettings(),
            )
            return

        ctx_state1, prepare_hook1, base_tools1, extra_read_roots1 = _make_context_setup(
            project_id=project_id,
            cfg=cfg,
            extra_env=extra_env,
            sub_task_id=task_id,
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
                                "dimension": {"type": "string", "enum": ["functional", "ux", "unit", "security", "integration"]},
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
            raw_list = list(args.get("test_cases") or [])
            valid_db_tables: set[str] = ctx_state1.get("valid_db_tables") or set()
            trace_errs: list[str] = []
            for idx, raw in enumerate(raw_list):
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
            with session_scope() as db2:
                for raw in raw_list:
                    code = _next_code(db2, TestCaseRow, project_id, f"TP-{project_code}")
                    r_ids = _resolve_rule_ids_from_codes(raw.get("rule_codes"), rule_code_to_id)
                    raw_surfaces = [str(s).strip() for s in (raw.get("surfaces") or []) if str(s).strip()]
                    ui_codes_low = {s["code"].lower() for s in ui_surfaces}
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
                    row = TestCaseRow(
                        code=code,
                        project_id=project_id,
                        version_id=version_id,
                        requirement_id=requirement_id,
                        title=clip_str(raw["title"], 300),
                        module=clip_str(raw.get("module") or default_module, 128),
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
                        regression_kind=("ui" if kinds == ["ui"] else "api"),
                        created_by={"task_id": task_id, "workflow": "case_design", "model": alias},
                    )
                    db2.add(row)
                    db2.flush()
                    created_ids.append(row.id)
                    saved.append({"id": row.id, "code": code, "title": row.title})
            emit_task_event(task_id, "cases_saved", f"已保存 {len(saved)} 条测试用例", {"items": saved})
            return _text({"saved": saved})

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
        target_count = int(target or 0)
        coverage_guidance = (
            f"- 覆盖维度：{', '.join(dimensions)}，目标约 {target_count} 条以上高价值用例；"
            if target_count > 0
            else (
                f"- 覆盖维度：{', '.join(dimensions)}；**不设固定生成条数**，请按需求复杂度、业务规则数量、"
                "接口/页面覆盖范围、状态组合与风险密度自行决定用例数量，覆盖完整与高捕获率优先。"
            )
        )

        prompt = f"""# 多维度测试用例设计（阶段一：主设计）
项目：{cfg.name}（{project_id}）
{target_section}
{focus_section}{web_ui_mandate_design}
## 原生上下文挂载导航（全量无截断）
1. 先读 `.aqa-context/INDEX.md` 了解完整资产清单；
2. 精读需求原文与原型图（可调 `mcp__aqa__inspect_image` 解析原图/流程图）、`.aqa-context/rules/all_rules.md`、`.aqa-context/contracts/contracts.md`、`.aqa-context/assets/defect_patterns.md`、`.aqa-context/assets/test_cases.md`（防重复）；
3. 重点查阅 `.aqa-context/code_map/coverage_ledger.md`（未覆盖后端接口与前端路由账本）与 `.aqa-context/code_map/code_risk_hints.md`（灰盒源码静态高危验证线索，如缺鉴权路由、参数化查询边界、特权字段批量赋值防护、跳转/路径白名单），优先覆盖 0 覆盖接口并通过真实断言验证高危线索；
4. 查阅 `.aqa-context/code_map/`（全仓接口/权限注解/DTO/前端路由）、`.aqa-context/db/`（DDL、状态枚举、账号数据归属 `account_data_map.md`）与 `.aqa-context/repos/` 源码，必要时使用 `Task` 子智能体并行深挖或调用 `probe_api` / `probe_ui_page` 实时探测。

## 真值优先级铁律与设计要求
- **怎么调看源码/`code_map`/库表，测什么严格看需求文档 + 业务规则 + 安全边界基线**：绝不可顺从有缺陷的代码降低预期；若发现需求与源码矛盾或源码缺鉴权/校验，必须按正确预期写抓 Bug 用例，并同步调用 `mcp__aqa__report_spec_conflict` 提单！
{coverage_guidance}
- 写操作用例必须写清 `setup_steps` 与 `teardown_steps`，每条预期必须具体可判定并给出 `key_values`；
- 每条用例必须填写真实 `trace`（`code_refs`、`api_endpoints`、`db_tables`、`doc_refs`），逐批调用 `mcp__aqa__save_test_cases` 保存。{kb_single_hint}
"""
        settings = RuntimeSettings()
        task1 = AgentTask(
            workflow="case_design",
            project=cfg,
            model=alias,
            task_id=task_id,
            prompt=prompt,
            label="多维度测试设计智能体",
            system_append=_compose_workflow_system_append(
                "你是资深多维度测试设计专家。先阅读 test-design 技能，充分利用 .aqa-context/ 全量资产与 Task 子智能体设计高捕获率测试用例。"
            ),
            builtin_tools=ALL_BUILTIN_TOOLS,
            mcp_tools=[*base_tools1, save_test_cases_tool],
            skills=["test-design"],
            max_turns=settings.max_turns_case_design,
            extra_read_roots=extra_read_roots1,
            prepare_workdir_hook=prepare_hook1,
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(task_id, "agent_running", f"模型 {alias} 正在研读全量上下文并设计测试用例…")
        res1 = await _agent_runner.run_agent(task1, settings)

        agent_runs: list[tuple[str, AgentResult]] = [("多维度测试设计", res1)]
        used_skills: list[str] = ["test-design"]
        critic_review_saved: dict[str, Any] = {}
        critic_status = "skipped"
        critic_error = ""
        final_manifest = ctx_state1["manifest"]

        # 阶段二：内嵌独立红蓝对抗评审与补漏智能体
        if len(created_ids) > 0:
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
            critic_prompt = f"""# 红蓝对抗用例评审与自动补漏（阶段二）
你是独立的对抗评审专家（蓝军 Critic），刚刚有设计智能体生成了 {len(review_cases_payload)} 条待审用例。
- 待评审用例与检查清单位于 `.aqa-context/review_input.json`；
- 全量需求原文、原型图、业务规则、`code_map` 接口权限表、数据库 `account_data_map.md` 与本地源码位于 `.aqa-context/`（先读 `.aqa-context/INDEX.md`）。
{web_ui_mandate_critic}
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
                mcp_tools=[*base_tools2, critic_submit_tool],
                skills=["case-review"],
                max_turns=settings.max_turns_case_review,
                extra_read_roots=extra_read_roots2,
                prepare_workdir_hook=prepare_hook2,
                on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
            )
            emit_task_event(task_id, "critic_started", f"启动阶段二红蓝对抗评审与补漏智能体（模型 {critic_alias}）…")
            res2 = await _agent_runner.run_agent(task2, settings)
            critic_status = str(getattr(res2, "status", "") or "failed")
            critic_error = "; ".join(getattr(res2, "errors", None) or [])
            agent_runs.append(("红蓝对抗评审与补漏", res2))
            used_skills.append("case-review")
            if final_manifest is None:
                final_manifest = ctx_state2["manifest"]

        supplemented_ids = list(critic_review_saved.get("supplemented_case_ids") or [])
        all_created_ids = list(created_ids) + [cid for cid in supplemented_ids if cid not in set(created_ids)]
        partial_ok = res1.status == "max_turns" and len(all_created_ids) > 0
        final_status = "completed" if (res1.status == "completed" or partial_ok) else "failed"
        err_text = "" if partial_ok else (
            f"AI 达到单次最大分析轮数（{settings.max_turns_case_design} 轮）尚未生成用例，可重试或拆分需求"
            if res1.status == "max_turns"
            else "; ".join(res1.errors)
        )
        single_result: dict[str, Any] = {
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
        if not requirement_id and docs_catalog:
            alias_map_single = _build_knowledge_doc_alias_map(docs_catalog)
            rule_alias_single = _build_rule_alias_map(rules_meta)
            single_cov = _compute_kb_coverage(
                docs_catalog, rules_meta, all_created_ids, alias_map_single, rule_alias_single
            )
            single_cov["mode"] = "single"
            single_result["coverage"] = single_cov
            single_result["sharding"] = {"enabled": False, "mode": "single"}
        _finish_task(task_id, final_status, single_result, error=err_text)
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")

