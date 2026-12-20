"""AI 用例评审与红蓝对抗自动修订工作流（供 `case_design` 阶段二、`case_import` 与独立 `case_review` 复用）。"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool
from sqlalchemy import select

from aqa.agent import runner as _agent_runner
from aqa.agent.runner import AgentTask
from aqa.case_modes import check_errors, regression_kind
from aqa.common import clip_str
from aqa.config import RuntimeSettings, load_models
from aqa.db.case_batch import CaseBatch
from aqa.db.session import session_scope
from aqa.db.tables import (
    BusinessRuleRow,
    ProjectRow,
    RequirementRow,
    ReviewChecklistRow,
    TestCaseRow,
    TestReviewRow,
)
from aqa.quality_gates import compute_expected_hash
from aqa.workflows.runtime_bridge import (
    _EXPECTATION_ITEM_SCHEMA,
    _MUTABLE_CASE_FIELDS,
    _NON_EMPTY_CASE_FIELDS,
    _TRACE_SCHEMA,
    _VALID_DIMENSIONS,
    _VALID_PRIORITIES,
    ALL_BUILTIN_TOOLS,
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


def _make_submit_review_tool(
    *,
    task_id: str,
    project_id: str,
    project_code: str,
    version_id: str,
    requirement_id: str | None,
    checklist_id: str | None,
    alias: str,
    workflow: str,
    auto_fix: bool,
    rule_code_to_id: dict[str, str],
    default_module: str,
    default_actor: str,
    existing_repo_paths: list[Path],
    ctx_state: dict[str, Any],
    review_saved: dict[str, Any],
    legacy_to_req_id: dict[str, str] | None = None,
    allow_missing_instantiation: bool = True,
    allowed_case_ids: set[str] | list[str] | None = None,
) -> Any:
    allowed_set = (
        {str(x).strip() for x in allowed_case_ids if str(x).strip()}
        if allowed_case_ids is not None
        else None
    )
    _missing_scenario_schema = {
        "type": "object",
        "description": "漏测场景结构化定义（开启 auto_fix 或红蓝对抗阶段将自动实例化为待评审测试用例）",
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
            "rule_ids": {"type": "array", "items": {"type": "string"}},
            "source_legacy_codes": {"type": "array", "items": {"type": "string"}},
            "trace": _TRACE_SCHEMA,
            "rationale": {"type": "string"},
        },
        "required": ["title", "dimension", "priority", "steps", "expectations"],
    }

    @tool(
        "submit_review",
        (
            "提交用例评审结果；开启 auto_fix 或处于红蓝对抗阶段时：对 needs_revision 可在 revised 修订任意字段"
            "（title/module/dimension/priority/kinds/surfaces/actor/actors/preconditions/setup_steps/steps/teardown_steps/expectations/rule_ids/trace/rationale），"
            "verdict='reject' 将把未锁定用例置为 rejected，结构化 missing_scenarios 将自动实例化为待审测试用例。"
        ),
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
                            "revised": {
                                "type": "object",
                                "properties": _missing_scenario_schema["properties"],
                            },
                        },
                        "required": ["test_case_id", "verdict", "issues"],
                    },
                },
                "missing_scenarios": {
                    "type": "array",
                    "items": _missing_scenario_schema,
                },
            },
            "required": ["summary", "items"],
        },
    )
    async def submit_review_tool(args: dict[str, Any]) -> dict[str, Any]:
        valid_db_tables: set[str] = ctx_state.get("valid_db_tables") or set()
        raw_items = args.get("items") or []
        raw_missing = args.get("missing_scenarios") or []

        if auto_fix:
            errors = []
            for idx, item in enumerate(raw_items):
                revised = item.get("revised")
                if isinstance(revised, dict) and "expectations" in revised:
                    errors.extend(check_errors(revised, f"items[{idx}].revised"))
            if allow_missing_instantiation:
                for idx, ms in enumerate(raw_missing):
                    if isinstance(ms, dict):
                        errors.extend(check_errors(ms, f"missing_scenarios[{idx}]"))
            if errors:
                return _text({"accepted": False, "errors": errors}, is_error=True)

        # 校验 revised 与 missing_scenarios 中提供的 trace 真实性（拒绝编造文件/库表）
        if auto_fix and (existing_repo_paths or valid_db_tables):
            trace_errors: list[str] = []
            for idx, item in enumerate(raw_items):
                revised = item.get("revised")
                if isinstance(revised, dict) and revised.get("trace"):
                    errs = _validate_trace_if_needed(
                        revised.get("trace"),
                        has_trace_key=True,
                        repo_paths=existing_repo_paths,
                        valid_db_tables=valid_db_tables,
                        require_when_provided=False,
                    )
                    if errs:
                        trace_errors.append(f"items[{idx}]({item.get('test_case_id')}): {'；'.join(errs)}")
            for idx, ms in enumerate(raw_missing):
                if isinstance(ms, dict) and ms.get("trace"):
                    errs = _validate_trace_if_needed(
                        ms.get("trace"),
                        has_trace_key=True,
                        repo_paths=existing_repo_paths,
                        valid_db_tables=valid_db_tables,
                        require_when_provided=False,
                    )
                    if errs:
                        trace_errors.append(f"missing_scenarios[{idx}]({ms.get('title', '')}): {'；'.join(errs)}")
            if trace_errors:
                return _text({"accepted": False, "errors": trace_errors}, is_error=True)

        updated = 0
        rejected = 0
        supplemented_ids: list[str] = []
        supplemented_items: list[dict[str, str]] = []
        ignored_out_of_scope: list[str] = []
        reviewed_case_ids: list[str] = []
        passed_case_ids: list[str] = []
        revised_case_ids: list[str] = []
        needs_revision_case_ids: list[str] = []
        rejected_case_ids: list[str] = []
        reviewed_hashes: dict[str, str] = {}

        with session_scope() as db2:
            rev = TestReviewRow(
                project_id=project_id,
                version_id=version_id,
                requirement_id=requirement_id,
                checklist_id=checklist_id,
                model=alias,
                summary=args["summary"],
                items=raw_items,
                missing_scenarios=raw_missing,
                created_by=f"aqa-{workflow}",
            )
            db2.add(rev)
            db2.flush()

            for item in raw_items:
                tid = str(item.get("test_case_id") or "").strip()
                if not tid:
                    continue
                tc = db2.get(TestCaseRow, tid)
                if not tc:
                    tc = db2.scalar(
                        select(TestCaseRow).where(
                            TestCaseRow.project_id == project_id,
                            TestCaseRow.version_id == version_id,
                            TestCaseRow.code == tid,
                        )
                    )
                if not tc or tc.project_id != project_id:
                    continue
                # 模型既能返回 ID 也能返回编号，解析成项目内的真实用例后再检查本次评审范围。
                if allowed_set is not None and tc.id not in allowed_set:
                    if tc.id not in ignored_out_of_scope:
                        ignored_out_of_scope.append(tc.id)
                    continue

                verdict = str(item.get("verdict") or "pass")
                tc.review_feedback = {
                    "review_id": rev.id,
                    "verdict": verdict,
                    "issues": item.get("issues") or [],
                    "suggestion": item.get("suggestion", ""),
                }

                changed_any = False
                # 已批准用例可记录评审意见，但自动修订不能改动已锁定内容或将其驳回。
                if auto_fix and tc.status != "approved":
                    if verdict == "reject":
                        tc.status = "rejected"
                        rejected += 1
                    elif isinstance(item.get("revised"), dict) and item["revised"]:
                        revised = dict(item["revised"])
                        if "rule_codes" in revised and "rule_ids" not in revised:
                            mapped_ids = _resolve_rule_ids_from_codes(revised.get("rule_codes"), rule_code_to_id)
                            if mapped_ids:
                                revised["rule_ids"] = mapped_ids
                        if "expectations" in revised and revised["expectations"] is not None:
                            with contextlib.suppress(Exception):
                                _, revised["expectations"] = _repair_case_expectations_in_memory(revised["expectations"])
                        for k in _MUTABLE_CASE_FIELDS:
                            if k not in revised or revised[k] is None:
                                continue
                            val = revised[k]
                            if k in _NON_EMPTY_CASE_FIELDS and not val:
                                continue
                            if k == "dimension" and val not in _VALID_DIMENSIONS:
                                continue
                            if k == "priority" and val not in _VALID_PRIORITIES:
                                continue
                            if k in ("title", "module", "actor"):
                                _max = {"title": 300, "module": 128, "actor": 64}[k]
                                val = clip_str(val, _max)
                            setattr(tc, k, val)
                            changed_any = True
                        if "actor" in revised and revised["actor"] and "actors" not in revised:
                            tc.actors = [revised["actor"]]
                        if changed_any and {"kinds", "expectations", "dimension"}.intersection(revised):
                            tc.regression_kind = regression_kind(tc.kinds, tc.expectations, tc.dimension)
                        if changed_any:
                            updated += 1

                if tc.id not in reviewed_case_ids:
                    reviewed_case_ids.append(tc.id)
                # 锁定阶段会用这里的摘要核对预期。仅提出修改建议、没有实际修订的用例仍需复审。
                if verdict == "pass":
                    if tc.id not in passed_case_ids:
                        passed_case_ids.append(tc.id)
                    reviewed_hashes[tc.id] = compute_expected_hash(tc.expectations)
                elif verdict == "needs_revision":
                    if changed_any:
                        if tc.id not in revised_case_ids:
                            revised_case_ids.append(tc.id)
                        reviewed_hashes[tc.id] = compute_expected_hash(tc.expectations)
                    elif tc.id not in needs_revision_case_ids:
                        needs_revision_case_ids.append(tc.id)
                elif verdict == "reject" and tc.id not in rejected_case_ids:
                    rejected_case_ids.append(tc.id)

            if auto_fix and allow_missing_instantiation and raw_missing:
                batch = CaseBatch(db2, project_id, project_code)
                for ms in raw_missing:
                    if not isinstance(ms, dict):
                        continue
                    title = str(ms.get("title") or ms.get("scenario") or ms.get("name") or "").strip()[:300]
                    if not title:
                        continue
                    dim = str(ms.get("dimension") or "functional").strip()
                    if dim not in _VALID_DIMENSIONS:
                        dim = "functional"
                    prio = str(ms.get("priority") or "P1").strip()
                    if prio not in _VALID_PRIORITIES:
                        prio = "P1"
                    kinds = ms.get("kinds") or (["ui"] if dim == "ux" else ["api"])
                    if not isinstance(kinds, list) or not kinds:
                        kinds = ["api"]
                    actor_val = str(ms.get("actor") or default_actor or "").strip()
                    actors_val = ms.get("actors") if isinstance(ms.get("actors"), list) and ms.get("actors") else ([actor_val] if actor_val else [])
                    steps_val = ms.get("steps") if isinstance(ms.get("steps"), list) and ms.get("steps") else [title]
                    _, exp_val = _repair_case_expectations_in_memory(ms["expectations"])
                    r_ids = list(ms.get("rule_ids") or [])
                    if not r_ids and ms.get("rule_codes"):
                        r_ids = _resolve_rule_ids_from_codes(ms.get("rule_codes"), rule_code_to_id)
                    src_legacy = [str(x).strip() for x in (ms.get("source_legacy_codes") or []) if str(x).strip()]
                    resolved_req_id = requirement_id
                    if not resolved_req_id and legacy_to_req_id and src_legacy:
                        for sc in src_legacy:
                            if sc in legacy_to_req_id:
                                resolved_req_id = legacy_to_req_id[sc]
                                break
                    trace_val = dict(ms.get("trace") or {}) if isinstance(ms.get("trace"), dict) else {}
                    if src_legacy:
                        doc_refs = [str(x).strip() for x in (trace_val.get("doc_refs") or []) if str(x).strip()]
                        for sc in src_legacy:
                            ref_tag = f"legacy:{sc}"
                            if ref_tag not in doc_refs:
                                doc_refs.append(ref_tag)
                        if "imported_cases/legacy_cases.md" not in doc_refs:
                            doc_refs.append("imported_cases/legacy_cases.md")
                        trace_val["doc_refs"] = doc_refs
                        trace_val["legacy_codes"] = src_legacy
                    new_row = batch.add(
                        version_id=version_id,
                        requirement_id=resolved_req_id,
                        title=title,
                        module=clip_str(ms.get("module") or default_module, 128),
                        dimension=dim,
                        priority=prio,
                        kinds=kinds,
                        surfaces=ms.get("surfaces") or [],
                        actor=clip_str(actor_val, 64),
                        actors=actors_val,
                        preconditions=ms.get("preconditions") or [],
                        setup_steps=ms.get("setup_steps") or [],
                        steps=steps_val,
                        teardown_steps=ms.get("teardown_steps") or [],
                        expectations=exp_val,
                        rule_ids=r_ids,
                        trace=trace_val,
                        rationale=str(ms.get("rationale") or "红蓝对抗评审自动补漏"),
                        status="in_review",
                        regression_kind=regression_kind(kinds, exp_val, dim),
                        created_by={
                            "task_id": task_id,
                            "workflow": workflow,
                            "model": alias,
                            "source": "review_missing_scenario",
                            **({"source_legacy_codes": src_legacy} if src_legacy else {}),
                        },
                    )
                    code = new_row.code
                    supplemented_ids.append(new_row.id)
                    supplemented_items.append({"id": new_row.id, "code": code, "title": title})

            prev_passed = list(review_saved.get("passed_case_ids") or [])
            prev_revised = list(review_saved.get("revised_case_ids") or [])
            prev_needs = list(review_saved.get("needs_revision_case_ids") or [])
            prev_rejected = list(review_saved.get("rejected_case_ids") or [])
            prev_reviewed = list(review_saved.get("reviewed_case_ids") or [])
            prev_supp = list(review_saved.get("supplemented_case_ids") or [])
            prev_ignored = list(review_saved.get("ignored_out_of_scope") or [])
            prev_hashes = dict(review_saved.get("reviewed_hashes") or {})
            prev_hashes.update(reviewed_hashes)
            merged_passed = list(dict.fromkeys([*prev_passed, *passed_case_ids]))
            merged_revised = list(dict.fromkeys([*prev_revised, *revised_case_ids]))
            merged_rejected = list(dict.fromkeys([*prev_rejected, *rejected_case_ids]))
            resolved_set = set(merged_passed) | set(merged_revised) | set(merged_rejected)
            merged_needs = [x for x in dict.fromkeys([*prev_needs, *needs_revision_case_ids]) if x not in resolved_set]
            review_saved.update(
                {
                    "review_id": rev.id,
                    "auto_fixed": int(review_saved.get("auto_fixed") or 0) + updated,
                    "rejected": int(review_saved.get("rejected") or 0) + rejected,
                    "supplemented_case_ids": list(dict.fromkeys([*prev_supp, *supplemented_ids])),
                    "supplemented": supplemented_items,
                    "missing": len(raw_missing),
                    "reviewed_case_ids": list(dict.fromkeys([*prev_reviewed, *reviewed_case_ids])),
                    "passed_case_ids": merged_passed,
                    "revised_case_ids": merged_revised,
                    "needs_revision_case_ids": merged_needs,
                    "rejected_case_ids": merged_rejected,
                    "reviewed_hashes": prev_hashes,
                    "ignored_out_of_scope": list(dict.fromkeys([*prev_ignored, *ignored_out_of_scope])),
                }
            )

        emit_task_event(
            task_id,
            "review_submitted",
            f"评审报告已保存（修订 {updated} 条、淘汰 {rejected} 条、自动补漏 {len(supplemented_ids)} 条）",
            review_saved,
        )
        return _text(review_saved)

    return submit_review_tool


async def run_case_review(
    task_id: str,
    project_id: str,
    version_id: str,
    requirement_id: str | None,
    checklist_id: str | None,
    auto_fix: bool,
    model: str | None,
    case_ids: list[str] | None = None,
    allowed_case_ids: set[str] | list[str] | None = None,
) -> None:
    emit_task_event(task_id, "started", "开始 AI 源码+真库级用例评审")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            req = db.get(RequirementRow, requirement_id) if requirement_id else None
            if requirement_id and not req:
                raise KeyError("需求不存在")
            cl = db.get(ReviewChecklistRow, checklist_id) if checklist_id else db.scalar(
                select(ReviewChecklistRow).where(
                    (ReviewChecklistRow.project_id == project_id) | (ReviewChecklistRow.project_id.is_(None))
                ).order_by(ReviewChecklistRow.project_id.desc(), ReviewChecklistRow.is_default.desc())
            )
            if case_ids is not None:
                cases = (
                    db.scalars(
                        select(TestCaseRow).where(
                            TestCaseRow.project_id == project_id,
                            TestCaseRow.version_id == version_id,
                            TestCaseRow.id.in_(case_ids),
                            TestCaseRow.status != "deprecated",
                        )
                    ).all()
                    if case_ids
                    else []
                )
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
            cfg, extra_env = db_to_project_config(db, project_id, version_id)
            ui_surfaces = _collect_active_web_ui_surfaces(db, project_id)
            project_code = proj.code

            cl_items = [i for i in (cl.items if cl else []) if i.get("enabled", True)]
            cl_prompt = cl.prompt_instructions if cl else ""
            cl_id_resolved = cl.id if cl else None
            cases_payload: list[dict[str, Any]] = []
            skipped_review_warns: list[tuple[str, dict[str, Any]]] = []
            for c in cases:
                try:
                    tp_c = _case_to_test_point(c)
                    norm_exps_c = [e.model_dump(mode="json") for e in tp_c.expectations]
                except Exception as exc:  # noqa: BLE001
                    skipped_review_warns.append(
                        (
                            f"评审阶段隔离跳过损坏用例 {getattr(c, 'code', '') or getattr(c, 'id', '')}：{type(exc).__name__}: {exc}",
                            {"case_id": getattr(c, "id", None), "case_code": getattr(c, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                        )
                    )
                    continue
                cases_payload.append(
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
                        "status": c.status,
                    }
                )
            scope_title = req.title if req else f"当前版本综合评审（{len(cases_payload)} 条用例）"

        for warn_msg, warn_data in skipped_review_warns:
            emit_task_event(task_id, "case_conversion_warning", warn_msg, warn_data)

        if not cases_payload:
            _finish_task(task_id, "completed", {"note": "当前范围内暂无可评审的测试用例"})
            return

        alias = load_models().model_for("case_review", model)
        _set_task_model(task_id, alias)
        review_saved: dict[str, Any] = {}
        spec_conflicts: list[dict[str, Any]] = []
        rule_code_to_id = _build_rule_code_map(list(rules))
        default_module = scope_title[:40]
        default_actor = cfg.accounts[0].alias if cfg.accounts else ""
        existing_repo_paths = [r.path for r in cfg.repos if r.path and r.path.exists()]

        review_input = {
            "scope_title": scope_title,
            "checklist": cl_items,
            "prompt_instructions": cl_prompt,
            "auto_fix": auto_fix,
            "cases": cases_payload,
        }
        ctx_state, prepare_hook, base_tools, extra_read_roots = _make_context_setup(
            project_id=project_id,
            cfg=cfg,
            extra_env=extra_env,
            sub_task_id=task_id,
            task_id=task_id,
            workflow="case_review",
            model=alias,
            version_id=version_id,
            requirement_id=requirement_id,
            extra_files={"review_input.json": review_input},
            spec_conflicts=spec_conflicts,
        )
        effective_allowed: set[str] | None = None
        if allowed_case_ids is not None:
            effective_allowed = {str(x).strip() for x in allowed_case_ids if str(x).strip()}
        elif case_ids is not None:
            effective_allowed = {str(x).strip() for x in case_ids if str(x).strip()}
        submit_review_tool = _make_submit_review_tool(
            task_id=task_id,
            project_id=project_id,
            project_code=project_code,
            version_id=version_id,
            requirement_id=requirement_id,
            checklist_id=cl_id_resolved,
            alias=alias,
            workflow="case_review",
            auto_fix=auto_fix,
            rule_code_to_id=rule_code_to_id,
            default_module=default_module,
            default_actor=default_actor,
            existing_repo_paths=existing_repo_paths,
            ctx_state=ctx_state,
            review_saved=review_saved,
            allowed_case_ids=effective_allowed,
        )

        auto_fix_hint = (
            "- **已开启自动修订与自动补漏 (`auto_fix=True`)**：\n"
            "  * 对 `needs_revision` 用例，请在 `revised` 字段中直接给出修正后的完整字段（支持全字段修订含 `actor`/`surfaces`/`kinds`/`rule_ids`/`trace` 等）；\n"
            "  * 对重复或无效草稿请判 `reject`（将自动置为 `rejected`）；\n"
            "  * 对漏测的高价值场景，请以结构化对象形式填入 `missing_scenarios`（平台将自动实例化为待审测试用例）。"
            if auto_fix
            else "- 当前为只读评审模式（`auto_fix=False`），请清晰指出问题、修订建议与漏测场景。"
        )
        web_ui_mandate_review = _build_web_ui_e2e_design_mandate(ui_surfaces, stage="case_review")
        prompt = f"""# AI 源码+真库级测试用例评审
评审范围：{scope_title}（共 {len(cases_payload)} 条待评审用例）

## 原生上下文与评审输入（全量无截断）
- 本次待评审用例明细与自定义检查清单已完整写入 `.aqa-context/review_input.json`，请首先读取该文件与 `.aqa-context/INDEX.md`；
- 对照 `.aqa-context/requirements/`（含原型图，可调 `inspect_image`）、`.aqa-context/rules/`、`.aqa-context/code_map/`、`.aqa-context/db/` 与 `.aqa-context/repos/` 源码逐条核验；
- 若发现源码违背需求/规则或存在静态鉴权/边界漏洞，调用 `mcp__aqa__report_spec_conflict` 登记冲突单，并严禁将用例预期改弱迎合缺陷代码。
{web_ui_mandate_review}
## 输出要求
{auto_fix_hint}
- 评审完成后调用 `mcp__aqa__submit_review` 提交最终报告。
"""
        settings = RuntimeSettings()
        task = AgentTask(
            workflow="case_review",
            project=cfg,
            model=alias,
            task_id=task_id,
            prompt=prompt,
            label="用例评审智能体",
            system_append=_compose_workflow_system_append(
                "你是资深测试评审专家，请遵循 case-review 技能，结合全量 .aqa-context/ 资产对照检查清单严格评审。",
                preferred_attr="CASE_REVIEW_SYSTEM",
            ),
            builtin_tools=ALL_BUILTIN_TOOLS,
            mcp_tools=[*base_tools, submit_review_tool],
            skills=["case-review"],
            max_turns=settings.max_turns_case_review,
            extra_read_roots=extra_read_roots,
            prepare_workdir_hook=prepare_hook,
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(task_id, "agent_running", f"模型 {alias} 正在对照全量上下文与检查清单评审用例…")
        res = await _agent_runner.run_agent(task, settings)
        partial_ok = res.status == "max_turns" and bool(review_saved)
        final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
        _finish_task(
            task_id,
            final_status,
            {
                **review_saved,
                "spec_conflicts": spec_conflicts,
                "turns": res.num_turns,
                "agent_telemetry": _build_agent_telemetry([("用例评审", res)], ["case-review"], context_manifest=ctx_state["manifest"]),
            },
            error="" if partial_ok else "; ".join(res.errors),
        )
    except Exception as exc:  # noqa: BLE001
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")

