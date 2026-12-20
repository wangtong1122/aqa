"""测试执行、多次隔离复现、失败根因诊断与受控自愈工作流（`test_execution` / `failure_triage`）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool
from sqlalchemy import select

from aqa.agent import runner as _agent_runner
from aqa.agent.runner import AgentResult, AgentTask
from aqa.config import ProjectConfig, RuntimeSettings, load_models
from aqa.db.session import session_scope
from aqa.db.tables import (
    DefectRow,
    ProjectRow,
    RunManifestItemRow,
    RunManifestRow,
    TestCaseRow,
    TestResultRow,
    TestRunRow,
    TestScriptRow,
)
from aqa.execution import format_run_for_agent
from aqa.guard.assertions import analyze_script, compare_for_heal, verify_runtime_execution
from aqa.materials import snapshot
from aqa.models import (
    AssertionRef,
    normalize_expectation_id,
)
from aqa.quality_gates import (
    check_result_assertions_complete,
    compute_script_hash,
    create_run_manifest,
    effective_expected_hash,
    extract_param_key,
    finalize_manifest,
    has_cleanup_failure,
    refresh_manifest_summary,
    register_manifest_item,
    select_executable_scripts,
)
from aqa.runtime.db import execution_accounts
from aqa.runtime.trace_dissector import dissect_trace_zip
from aqa.store import Store
from aqa.workflows.defects import (
    _auto_record_auth_replay_defects,
    _collect_failure_trace_and_invariants,
    _upsert_case_defect,
    classify_attempt_outcome,
    classify_diff_type,
    extract_failed_assertion_id,
    finalize_defect_verification,
)
from aqa.workflows.runtime_bridge import (
    ALL_BUILTIN_TOOLS,
    _build_agent_telemetry,
    _case_to_test_point,
    _compose_workflow_system_append,
    _copy_run_evidence,
    _finish_task,
    _make_context_setup,
    _resolve_workdir_file,
    _run_pytest_locked,
    _run_pytest_with_project_cfg,
    _safe_format_expectations_text,
    _set_task_model,
    _src_hash,
    _text,
    db_to_project_config,
    emit_task_event,
)


async def run_test_execution(
    task_id: str,
    project_id: str,
    version_id: str,
    run_id: str,
    case_ids: list[str],
    run_kind: str,
    auto_diagnose: bool,
    model: str | None,
) -> None:
    emit_task_event(task_id, "started", f"开始执行 {len(case_ids)} 条用例（run={run_id}）")
    try:
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError("项目不存在")
            auto_confirm = proj.auto_confirm_repro_defect
            record_video_on_failure = bool(getattr(proj, "record_video_on_failure", True))
            run_row = db.get(TestRunRow, run_id)
            manifest_id: str | None = run_row.manifest_id if run_row else None
            build_id = str((run_row.build_id if run_row else "") or "").strip()
            environment = str((run_row.environment if run_row else "") or "default").strip() or "default"
            triggered_by = str((run_row.triggered_by if run_row else "") or "").strip()

            raw_cases = db.scalars(select(TestCaseRow).where(TestCaseRow.project_id == project_id, TestCaseRow.id.in_(case_ids))).all() if case_ids else []
            if len(raw_cases) != len(set(case_ids)) or any(tc.status != "approved" for tc in raw_cases):
                raise ValueError("用例已删除或未生效，请重新选择已生效的用例执行")
            cases: list[TestCaseRow] = []
            case_by_code: dict[str, TestCaseRow] = {}
            exec_skip_warns: list[tuple[str, dict[str, Any]]] = []
            for c in raw_cases:
                try:
                    tp_c = _case_to_test_point(c)
                    if not all(
                        isinstance(e, dict) and str(e.get("id") or "").strip() for e in (c.expectations or [])
                    ):
                        c.expectations = [e.model_dump(mode="json") for e in tp_c.expectations]
                except Exception as exc:  # noqa: BLE001
                    exec_skip_warns.append(
                        (
                            f"测试执行阶段隔离跳过损坏用例 {getattr(c, 'code', '') or getattr(c, 'id', '')}：{type(exc).__name__}: {exc}",
                            {"case_id": getattr(c, "id", None), "case_code": getattr(c, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                        )
                    )
                    continue
                cases.append(c)
                case_by_code[c.code] = c
                if tp_c.id != c.code:
                    case_by_code.setdefault(tp_c.id, c)

            preferred_kind = "regression_api" if run_kind == "regression" else None
            sel = select_executable_scripts(db, cases, preferred_kind=preferred_kind)
            if run_row and (run_row.scope or {}).get("require_verified") and sel.unverified:
                raise ValueError("脚本状态已变更，请先重新生成并完成验证后再执行")
            script_map: dict[str, TestScriptRow] = dict(sel.runnable)
            missing_dicts = [i.to_dict() for i in sel.missing]
            stale_dicts = [i.to_dict() for i in sel.stale]
            blocked_case_ids = {i.case_id for i in [*sel.missing, *sel.stale]}

            manifest_row: RunManifestRow | None = db.get(RunManifestRow, manifest_id) if manifest_id else None
            if manifest_row is None and cases:
                manifest_row, m_items = create_run_manifest(
                    db,
                    project_id=project_id,
                    version_id=version_id,
                    cases=cases,
                    selection=sel,
                    scope_type="regression" if run_kind == "regression" else "custom",
                    scope_level="partial",
                    build_id=build_id,
                    environment=environment,
                    created_by=triggered_by,
                    preferred_kind=preferred_kind,
                )
                manifest_id = manifest_row.id
                if run_row:
                    run_row.manifest_id = manifest_id
            elif manifest_row is not None:
                m_items = list(
                    db.scalars(select(RunManifestItemRow).where(RunManifestItemRow.manifest_id == manifest_row.id)).all()
                )
            else:
                m_items = []

            if manifest_row is not None and m_items:
                for mit in m_items:
                    if mit.test_case_id in blocked_case_ids:
                        s_st, _, r_c, r_d = sel.script_status_for(mit.test_case_id)
                        mit.script_status = s_st
                        mit.execution_status = "blocked"
                        mit.reason_code = r_c
                        mit.reason_detail = r_d
                refresh_manifest_summary(db, manifest_row, items=m_items)

            if not script_map:
                if manifest_row is not None:
                    manifest_row.status = "blocked"
                if run_row:
                    run_row.status = "failed"
                    run_row.summary = {
                        "total": 0,
                        "error": 0,
                        "blocked": len(blocked_case_ids),
                        "missing_scripts": missing_dicts,
                        "stale_scripts": stale_dicts,
                        "note": "所选用例均无匹配当前版本与预期哈希的可执行脚本",
                    }
                    run_row.finished_at = datetime.now(UTC)
                finalize_defect_verification(db, run_id)
            else:
                cfg, extra_env = db_to_project_config(db, project_id, version_id)
                inputs = (run_row.scope or {}).get("materials") if run_row else None
                if inputs is None:
                    inputs = snapshot(db, [case for case in cases if case.id in script_map])
                    if run_row:
                        run_row.scope = {**(run_row.scope or {}), "materials": inputs}
                if inputs:
                    extra_env["AQA_INPUT_SPEC"] = json.dumps(inputs)
                extra_env["AQA_RECORD_VIDEO"] = "1" if record_video_on_failure else "0"

        for warn_msg, warn_data in exec_skip_warns:
            emit_task_event(task_id, "case_conversion_warning", warn_msg, warn_data)

        if not script_map:
            detail_parts = []
            if missing_dicts:
                detail_parts.append(f"缺失脚本 {len(missing_dicts)} 条")
            if stale_dicts:
                detail_parts.append(f"过期脚本 {len(stale_dicts)} 条")
            suffix = f"（{'，'.join(detail_parts)}）" if detail_parts else ""
            _finish_task(
                task_id,
                "failed",
                {
                    "run_id": run_id,
                    "manifest_id": manifest_id,
                    "missing_scripts": missing_dicts,
                    "stale_scripts": stale_dicts,
                },
                error=f"所选测试用例暂无匹配当前版本与预期哈希的可执行脚本{suffix}，请先重新生成脚本",
            )
            return

        involved_actors = [actor for c in cases if c.id in script_map for actor in [c.actor, *(c.actors or [])]]

        def _exec_main_batch(batch_files: list[Path]) -> Any:
            with execution_accounts(project_id, involved_actors):
                return _run_pytest_with_project_cfg(cfg, extra_env, project_id, batch_files, run_kind, task_id=task_id)

        with tempfile.TemporaryDirectory(prefix="aqa-run-") as tmp:
            files: list[Path] = []
            for sc in script_map.values():
                f = Path(tmp) / sc.filename
                f.write_text(sc.source_code, encoding="utf-8")
                files.append(f)
            emit_task_event(task_id, "executing", f"正在沙箱执行 {len(files)} 个脚本文件…")
            exec_rec = await asyncio.to_thread(_exec_main_batch, files)

        # 写入每条用例的执行详情（按 (test_case_id, param_key) 独立落库并对账冻结清单）
        failed_results: list[tuple[TestResultRow, TestCaseRow, TestScriptRow]] = []
        seen_failed_keys: set[tuple[str, str]] = set()
        result_events: list[str] = []
        not_collected: list[dict[str, Any]] = []
        outcomes_per_case: dict[str, int] = {}
        outcome_pkeys_per_case: dict[str, set[str]] = {}
        for o in exec_rec.outcomes:
            tc_tmp = case_by_code.get(o.test_point_id or "")
            if tc_tmp:
                outcomes_per_case[tc_tmp.id] = outcomes_per_case.get(tc_tmp.id, 0) + 1
        for o in exec_rec.outcomes:
            tc_tmp = case_by_code.get(o.test_point_id or "")
            if tc_tmp:
                pk_tmp = extract_param_key(getattr(o, "nodeid", None), multiple_outcomes=outcomes_per_case[tc_tmp.id] > 1)
                outcome_pkeys_per_case.setdefault(tc_tmp.id, set()).add(pk_tmp)

        touched_pairs: set[tuple[str, str]] = set()
        invalid_passed_count = 0
        with session_scope() as db:
            # pytest 返回时任务可能已取消。先锁批次再写证据，避免迟到回包参与门禁。
            run_row = db.get(TestRunRow, run_id, with_for_update=True)
            if run_row and run_row.status in ("cancelled", "failed"):
                return
            m_row = db.get(RunManifestRow, manifest_id) if manifest_id else None
            m_by_pair: dict[tuple[str, str], RunManifestItemRow] = {}
            if m_row is not None:
                for mit in db.scalars(
                    select(RunManifestItemRow).where(RunManifestItemRow.manifest_id == m_row.id)
                ).all():
                    m_by_pair[(mit.test_case_id, mit.param_key)] = mit

            for o in exec_rec.outcomes:
                tc = case_by_code.get(o.test_point_id or "")
                sc = script_map.get(tc.id) if tc else None
                pk = (
                    extract_param_key(getattr(o, "nodeid", None), multiple_outcomes=outcomes_per_case.get(tc.id, 0) > 1)
                    if tc
                    else "default"
                )
                is_valid = True
                missing_a_ids: list[str] = []
                a_reason = ""
                # pytest 通过后仍要逐项核对锁定预期，缺失断言证据的结果不能计入有效通过数。
                if tc is not None:
                    is_valid, missing_a_ids, a_reason = check_result_assertions_complete(
                        tc,
                        str(o.outcome or ""),
                        o.expectation_results,
                        verification_status=str((sc.verification_status if sc else "passed") or "passed"),
                        strict_empty=True,
                    )
                    if o.outcome == "passed" and not is_valid:
                        invalid_passed_count += 1

                m_item: RunManifestItemRow | None = None
                if m_row is not None and tc is not None:
                    m_item = m_by_pair.get((tc.id, pk))
                    # 清单冻结时可能还不知道参数名。仅在本轮没有真正的 default 结果时，
                    # 才允许首个参数接管尚未使用的占位项，后续参数各自登记。
                    if m_item is None and pk != "default":
                        default_item = m_by_pair.get((tc.id, "default"))
                        if (
                            default_item is not None
                            and (tc.id, "default") not in touched_pairs
                            and "default" not in outcome_pkeys_per_case.get(tc.id, set())
                            and default_item.execution_status in ("planned", "ready", "unverified")
                        ):
                            default_item.param_key = pk
                            db.flush()
                            del m_by_pair[(tc.id, "default")]
                            m_by_pair[(tc.id, pk)] = default_item
                            m_item = default_item
                    if m_item is None:
                        m_item = register_manifest_item(db, m_row, tc, origin="scope", param_key=pk)
                        m_by_pair[(tc.id, pk)] = m_item
                    touched_pairs.add((tc.id, pk))

                res_row = TestResultRow(
                    run_id=run_id,
                    test_case_id=tc.id if tc else None,
                    manifest_item_id=m_item.id if m_item is not None else None,
                    test_case_code=o.test_point_id or "",
                    test_case_version=int(tc.version or 1) if tc is not None else None,
                    locked_hash=effective_expected_hash(tc) if tc is not None else "",
                    script_version=sc.version if sc else 1,
                    script_hash=(sc.script_hash or compute_script_hash(sc.source_code)) if sc is not None else "",
                    param_key=pk,
                    is_valid_for_gate=is_valid,
                    outcome=o.outcome,
                    duration_s=o.duration_s,
                    expectation_results=o.expectation_results,
                    cleanup_results=o.cleanup_results,
                    evidence=o.evidence,
                    error_message=o.message,
                )
                db.add(res_row)
                db.flush()

                if m_item is not None:
                    if sc is not None:
                        m_item.script_version = int(sc.version or 1)
                        m_item.script_hash = sc.script_hash or compute_script_hash(sc.source_code)
                    if o.outcome == "passed":
                        if is_valid:
                            m_item.execution_status = "passed"
                            if has_cleanup_failure(o.cleanup_results):
                                m_item.reason_code = "CLEANUP_FAILED"
                                m_item.reason_detail = "用例执行通过，但清理步骤存在失败"
                            else:
                                m_item.reason_code = ""
                                m_item.reason_detail = ""
                        else:
                            m_item.execution_status = "unverified" if a_reason == "SCRIPT_UNVERIFIED" else "blocked"
                            m_item.reason_code = a_reason or "MISSING_ASSERTIONS"
                            m_item.reason_detail = (
                                f"缺少必测断言 {', '.join(missing_a_ids)}"
                                if missing_a_ids
                                else ("试跑脚本结果不计入门禁" if a_reason == "SCRIPT_UNVERIFIED" else "断言校验未通过")
                            )
                    elif o.outcome == "failed":
                        m_item.execution_status = "failed"
                        m_item.reason_code = "ASSERTION_FAILED"
                        m_item.reason_detail = (o.message or "")[:500]
                    elif o.outcome == "error":
                        m_item.execution_status = "error"
                        m_item.reason_code = "EXECUTION_ERROR"
                        m_item.reason_detail = (o.message or "")[:500]
                    elif o.outcome == "skipped":
                        m_item.execution_status = "skipped"
                        m_item.reason_code = "SKIPPED"
                        m_item.reason_detail = (o.message or "")[:500]

                pk_tag = f"[{pk}]" if pk != "default" else ""
                result_events.append(f"{res_row.test_case_code}{pk_tag} -> {res_row.outcome} ({res_row.duration_s}s)")
                if o.outcome != "passed" and tc and sc and (tc.id, pk) not in seen_failed_keys:
                    seen_failed_keys.add((tc.id, pk))
                    failed_results.append((res_row, tc, sc))

            if m_row is not None:
                # 从清单反查未返回结果的项，防止 pytest 中断或漏收集时仅凭已返回的样本计算通过率。
                for (cid, pk), mit in m_by_pair.items():
                    if cid in script_map and (cid, pk) not in touched_pairs and mit.execution_status in ("planned", "ready", "unverified"):
                        mit.execution_status = "blocked"
                        mit.reason_code = "NOT_COLLECTED"
                        mit.reason_detail = "脚本未被 pytest 收集或执行中途异常中断，未产生结果"
                        not_collected.append(
                            {
                                "case_id": cid,
                                "case_code": mit.test_case_code,
                                "param_key": pk,
                                "reason_code": "NOT_COLLECTED",
                            }
                        )
                db.flush()  # 参数化用例可能新增条目，汇总前先让查询可见。
                finalize_manifest(db, m_row)

            if run_row:
                run_row.status = "completed"
                cur_scope = dict(run_row.scope or {})
                cur_scope["exec_run_id"] = exec_rec.id
                run_row.scope = cur_scope
                meta_file = Store(project_id).path("runs", exec_rec.id, "artifacts_meta.json")
                if meta_file.is_file():
                    try:
                        run_row.artifacts_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        pass
                run_row.summary = {
                    "total": len(exec_rec.outcomes),
                    **exec_rec.summary,
                    "blocked": len(blocked_case_ids) + len(not_collected),
                    "invalid_passed": invalid_passed_count,
                    **({"missing_scripts": missing_dicts} if missing_dicts else {}),
                    **({"stale_scripts": stale_dicts} if stale_dicts else {}),
                    **({"not_collected": not_collected} if not_collected else {}),
                }
                run_row.finished_at = datetime.now(UTC)

        for msg in result_events:
            emit_task_event(task_id, "case_result", msg)

        # 失败多次隔离重跑复现 + 根因诊断 + 缺陷自动沉淀（已验证产品缺陷免重审快通道 + 3 路并发归因）
        created_defects: list[str] = []
        healed_case_ids: set[str] = set()
        diag_runs: list[tuple[str, AgentResult]] = []
        settings = RuntimeSettings()
        repro_times = max(0, int(getattr(settings, "repro_times", 2)))
        main_run_dir = Store(project_id).run_dir(exec_rec.id)
        triage_sem = asyncio.Semaphore(6)
        total_failed = len(failed_results)
        triage_progress = {"done": 0}

        async def _process_one_failed(
            item: tuple[TestResultRow, TestCaseRow, TestScriptRow],
        ) -> tuple[str | None, tuple[str, AgentResult] | None]:
            res_row, tc, sc = item
            pk_res = str(getattr(res_row, "param_key", "") or "default").strip() or "default"
            merged_evidence: list[str] = list(res_row.evidence or [])
            run_tag_main = f"run:{exec_rec.id}"
            if run_tag_main not in merged_evidence:
                merged_evidence.append(run_tag_main)

            primary_aid = extract_failed_assertion_id(res_row.expectation_results, res_row.error_message or "")
            primary_dt = classify_diff_type("", "", res_row.error_message or "")
            primary_outcome = classify_attempt_outcome(res_row.outcome, res_row.error_message or "")
            primary_att_id = f"run:{run_id}:exec:{exec_rec.id}:case:{tc.id}:pk:{pk_res}:att:1"
            primary_attempt: dict[str, Any] = {
                "attempt_id": primary_att_id,
                "run_id": run_id,
                "build_id": build_id,
                "outcome": primary_outcome,
                "assertion_id": primary_aid,
                "diff_type": primary_dt,
                "is_independent_repro": False,
                "is_verified": True,
                "evidence": list(merged_evidence),
                "actual": (res_row.error_message or "")[:1200],
            }

            # 快通道：阶段 5 双跑已验证为 product_defect 且本次属于干净的断言失败（非 error 异常崩溃），直接复用根因并关联已有缺陷单
            # AQA-04: 严禁使用 max(2, ...) 保底或跳过 3 次独立复现门禁，仅写入本次单次已验证观察记录
            if sc.verification_status == "product_defect" and primary_outcome == "failed":
                fast_defect_code: str | None = None
                with session_scope() as db2:
                    existing_def = db2.scalar(
                        select(DefectRow)
                        .where(
                            DefectRow.project_id == project_id,
                            DefectRow.version_id == version_id,
                            DefectRow.test_case_id == tc.id,
                            DefectRow.status.notin_(("closed", "rejected_fp")),
                        )
                        .order_by(DefectRow.created_at.desc())
                    )
                    if existing_def is not None or (sc.verification_note or "").strip():
                        sev_fast = (
                            existing_def.severity
                            if existing_def is not None
                            else ("critical" if tc.priority == "P0" else ("major" if tc.priority == "P1" else "minor"))
                        )
                        dtype_fast = existing_def.defect_type if existing_def is not None else "功能/接口缺陷"
                        rc_fast = (
                            (existing_def.root_cause or "") if existing_def is not None else ""
                        ) or (sc.verification_note or f"命中已验证产品缺陷：{res_row.error_message[:600]}")
                        def_row, _ = _upsert_case_defect(
                            db2,
                            project_id=project_id,
                            version_id=version_id,
                            requirement_id=tc.requirement_id,
                            test_case_id=tc.id,
                            source_run_id=run_id,
                            title=f"[{tc.code}] {tc.title}",
                            severity=sev_fast,
                            defect_type=dtype_fast,
                            auto_confirm=auto_confirm,
                            steps=tc.steps or [],
                            expected=_safe_format_expectations_text(tc.expectations),
                            actual=res_row.error_message[:1200],
                            root_cause=rc_fast,
                            evidence=merged_evidence,
                            repro_count=1,
                            repro_total=1,
                            source_kind="regression" if run_kind == "regression" else "executable",
                            created_by={"task_id": task_id, "workflow": "test_execution", "model": model or ""},
                            trace=tc.trace if isinstance(tc.trace, dict) else None,
                            attempts=[primary_attempt],
                            build_id=build_id,
                            assertion_id=primary_aid,
                            diff_type=primary_dt,
                            is_verified=True,
                            expectation_results=res_row.expectation_results,
                        )
                        r_db = db2.get(TestResultRow, res_row.id)
                        if r_db:
                            r_db.diagnosis_category = "product_defect"
                            r_db.diagnosis_reasoning = def_row.root_cause
                            r_db.evidence = merged_evidence
                        fast_defect_code = def_row.code
                if fast_defect_code:
                    emit_task_event(
                        task_id,
                        "triage_reused",
                        f"{tc.code} 命中阶段 5 已实证产品缺陷 {fast_defect_code}，免重审直接关联本次运行证据",
                        {"case_code": tc.code, "defect_code": fast_defect_code},
                    )
                    triage_progress["done"] += 1
                    emit_task_event(
                        task_id,
                        "progress",
                        f"[根因诊断 {triage_progress['done']}/{total_failed}] 用例 {tc.code} -> product_defect",
                        {
                            "done": triage_progress["done"],
                            "total": total_failed,
                            "case_code": tc.code,
                            "verdict": "product_defect",
                            "defect_code": fast_defect_code,
                        },
                    )
                    return fast_defect_code, None

            async with triage_sem:
                repro_count = 1 if primary_outcome == "failed" else 0
                repro_total = 1 + repro_times
                evidence_dirs: dict[str, Path] = {exec_rec.id: main_run_dir}
                attempts_list: list[dict[str, Any]] = [primary_attempt]
                repro_summaries: list[dict[str, Any]] = [
                    {
                        "run_id": exec_rec.id,
                        "attempt": 1,
                        "outcome": primary_outcome,
                        "assertion_id": primary_aid,
                        "error_message": (res_row.error_message or "")[:1200],
                    }
                ]

                # 单条隔离复现、自愈不应重复下载整批文件，也不暴露其他用例的物料。
                case_env = dict(extra_env)
                if inputs:
                    case_env["AQA_INPUT_SPEC"] = json.dumps({tc.code: inputs[tc.code]} if tc.code in inputs else {})
                for attempt in range(2, repro_total + 1):
                    with tempfile.TemporaryDirectory(prefix="aqa-repro-") as rtmp:
                        rf = Path(rtmp) / sc.filename
                        rf.write_text(sc.source_code, encoding="utf-8")
                        r_rec = await asyncio.to_thread(
                            _run_pytest_locked,
                            cfg,
                            case_env,
                            project_id,
                            [rf],
                            "repro",
                            actor=tc.actor,
                            actors=tc.actors,
                            task_id=task_id,
                        )
                    evidence_dirs[r_rec.id] = Store(project_id).run_dir(r_rec.id)
                    r_cands = [o for o in (r_rec.outcomes or []) if o.test_point_id == tc.code]
                    if len(r_cands) > 1 and pk_res != "default":
                        r_out = next(
                            (o for o in r_cands if extract_param_key(getattr(o, "nodeid", None), multiple_outcomes=True) == pk_res),
                            r_cands[0],
                        )
                    elif r_cands:
                        r_out = r_cands[0]
                    else:
                        r_out = r_rec.outcomes[0] if r_rec.outcomes else None
                    raw_out = r_out.outcome if r_out else ("passed" if r_rec.exit_code == 0 else "error")
                    r_msg = (r_out.message if r_out else "") or ""
                    r_outcome = classify_attempt_outcome(raw_out, r_msg)
                    r_aid = extract_failed_assertion_id(r_out.expectation_results if r_out else None, r_msg)
                    r_dt = classify_diff_type("", "", r_msg) if r_outcome == "failed" else ""
                    if r_outcome == "failed" and (
                        (primary_aid and r_aid and r_aid != primary_aid)
                        or (not primary_aid and primary_dt != "other" and r_dt not in ("", "other") and r_dt != primary_dt)
                    ):
                        r_outcome = "different_assertion"
                    if r_outcome == "failed":
                        repro_count += 1
                    att_ev: list[str] = []
                    if r_out and r_out.evidence:
                        for ev_p in r_out.evidence:
                            if ev_p not in att_ev:
                                att_ev.append(ev_p)
                            if ev_p not in merged_evidence:
                                merged_evidence.append(ev_p)
                    run_tag = f"run:{r_rec.id}"
                    if run_tag not in att_ev:
                        att_ev.append(run_tag)
                    if run_tag not in merged_evidence:
                        merged_evidence.append(run_tag)
                    attempts_list.append(
                        {
                            "attempt_id": f"run:{run_id}:repro:{r_rec.id}:case:{tc.id}:pk:{pk_res}:att:{attempt}",
                            "run_id": run_id,
                            "build_id": build_id,
                            "outcome": r_outcome,
                            "assertion_id": r_aid,
                            "diff_type": r_dt or primary_dt,
                            "is_independent_repro": True,
                            "is_verified": True,
                            "evidence": att_ev,
                            "actual": r_msg[:1200],
                            "matched_primary": (r_outcome == "failed"),
                        }
                    )
                    repro_summaries.append(
                        {
                            "run_id": r_rec.id,
                            "attempt": attempt,
                            "outcome": r_outcome,
                            "assertion_id": r_aid,
                            "error_message": r_msg[:1200],
                        }
                    )

                if repro_times > 0:
                    emit_task_event(
                        task_id,
                        "repro_completed",
                        f"{tc.code} 隔离重跑复现完成：失败 {repro_count}/{repro_total} 次",
                        {"case_code": tc.code, "repro_count": repro_count, "repro_total": repro_total},
                    )

                category = "product_defect"
                defect_type = "其他"
                severity = "critical" if tc.priority == "P0" else ("major" if tc.priority == "P1" else "minor")
                root_cause = f"断言未通过（复现 {repro_count}/{repro_total}）：{res_row.error_message[:600]}"
                healed_ver: int | None = None
                diag_entry: tuple[str, AgentResult] | None = None

                if auto_diagnose and settings.task_token_secret:
                    emit_task_event(
                        task_id,
                        "triage_started",
                        f"开始 AI 根因诊断：{tc.code}（{tc.title}，复现 {repro_count}/{repro_total}）",
                        {"case_code": tc.code, "case_title": tc.title, "repro_count": repro_count, "repro_total": repro_total},
                    )
                    diag, diag_res = await _ai_diagnose_failure(
                        task_id,
                        project_id,
                        tc,
                        sc,
                        res_row,
                        model,
                        version_id=version_id,
                        cfg=cfg,
                        extra_env=case_env,
                        repro_count=repro_count,
                        repro_total=repro_total,
                        repro_summaries=repro_summaries,
                        evidence_dirs=evidence_dirs,
                    )
                    diag_entry = (f"根因诊断 {tc.code}", diag_res)
                    category = diag.get("category") or category
                    defect_type = diag.get("defect_type") or defect_type
                    severity = diag.get("severity") or severity
                    root_cause = diag.get("root_cause") or root_cause
                    healed_ver = diag.get("healed_script_version")
                    if healed_ver is not None:
                        healed_case_ids.add(tc.id)

                created_defect_msg: str | None = None
                defect_event_kind = "defect_created"
                defect_code_out: str | None = None
                with session_scope() as db2:
                    r_db = db2.get(TestResultRow, res_row.id)
                    if r_db:
                        r_db.diagnosis_category = category
                        r_db.diagnosis_reasoning = root_cause
                        r_db.healed_script_version = healed_ver
                        r_db.evidence = merged_evidence
                    if category == "expectation_outdated":
                        tc_db = db2.get(TestCaseRow, tc.id)
                        if tc_db:
                            tc_db.status = "rule_changed"
                    elif category == "product_defect":
                        defect, is_new = _upsert_case_defect(
                            db2,
                            project_id=project_id,
                            version_id=version_id,
                            requirement_id=tc.requirement_id,
                            test_case_id=tc.id,
                            source_run_id=run_id,
                            title=f"[{tc.code}] {tc.title}",
                            severity=severity,
                            defect_type=defect_type,
                            auto_confirm=auto_confirm,
                            steps=tc.steps,
                            expected=_safe_format_expectations_text(tc.expectations),
                            actual=res_row.error_message[:1200],
                            root_cause=root_cause,
                            evidence=merged_evidence,
                            repro_count=repro_count,
                            repro_total=repro_total,
                            source_kind="regression" if run_kind == "regression" else "executable",
                            created_by={"task_id": task_id, "workflow": "test_execution", "model": model or ""},
                            trace=tc.trace if isinstance(tc.trace, dict) else None,
                            attempts=attempts_list,
                            build_id=build_id,
                            assertion_id=primary_aid,
                            diff_type=(
                                classify_diff_type(defect_type, _safe_format_expectations_text(tc.expectations), res_row.error_message[:1200])
                                if defect_type != "其他"
                                else primary_dt
                            ),
                            is_verified=True,
                            expectation_results=res_row.expectation_results,
                        )
                        defect_code_out = defect.code
                        if is_new:
                            created_defect_msg = f"已自动记录缺陷 {defect.code}（{defect_type}，复现 {repro_count}/{repro_total}）"
                        else:
                            defect_event_kind = "defect_updated"
                            created_defect_msg = f"已归并更新缺陷 {defect.code}（{defect_type}，复现 {repro_count}/{repro_total}）"
                if created_defect_msg:
                    emit_task_event(task_id, defect_event_kind, created_defect_msg)
                triage_progress["done"] += 1
                emit_task_event(
                    task_id,
                    "progress",
                    f"[根因诊断 {triage_progress['done']}/{total_failed}] 用例 {tc.code} -> {category}",
                    {
                        "done": triage_progress["done"],
                        "total": total_failed,
                        "case_code": tc.code,
                        "verdict": category,
                        "defect_code": defect_code_out,
                    },
                )
                return defect_code_out, diag_entry

        if failed_results:
            async def _safe_process_one_failed(
                it: tuple[TestResultRow, TestCaseRow, TestScriptRow],
            ) -> tuple[str | None, tuple[str, AgentResult] | None]:
                try:
                    return await _process_one_failed(it)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    _res_r, _tc_r, _ = it
                    bad_code = str(getattr(_tc_r, "code", "") or getattr(_res_r, "test_case_code", "<unknown>"))
                    emit_task_event(
                        task_id,
                        "case_conversion_warning",
                        f"失败用例 {bad_code} 根因诊断发生非阻断异常（已隔离跳过）：{type(exc).__name__}: {exc}",
                        {"case_code": bad_code, "error": f"{type(exc).__name__}: {exc}"},
                    )
                    return None, None

            triage_outputs = await asyncio.gather(*(_safe_process_one_failed(it) for it in failed_results))
            for dcode_out, diag_entry in triage_outputs:
                if dcode_out and dcode_out not in created_defects:
                    created_defects.append(dcode_out)
                if diag_entry is not None:
                    diag_runs.append(diag_entry)

        # 零配置跨账号差分越权自动扫描（复用本次执行采集的 http.jsonl）
        ev_root = main_run_dir / "evidence"
        http_logs = sorted(ev_root.rglob("http.jsonl")) if ev_root.exists() else []
        replay_created = await _auto_record_auth_replay_defects(
            task_id=task_id,
            project_id=project_id,
            version_id=version_id,
            cfg=cfg,
            http_log_paths=http_logs,
            auto_confirm=auto_confirm,
            source_meta={"task_id": task_id, "workflow": "test_execution", "run_id": run_id, "model": model or ""},
        )
        for _did, dcode in replay_created:
            if dcode not in created_defects:
                created_defects.append(dcode)

        verification_result: dict[str, Any] | None = None
        with session_scope() as db_ver:
            ver_row = finalize_defect_verification(db_ver, run_id, healed_case_ids=healed_case_ids)
            if ver_row is not None:
                verification_result = {
                    "id": ver_row.id,
                    "defect_id": ver_row.defect_id,
                    "status": ver_row.status,
                    "summary": ver_row.summary,
                }

        finish_payload: dict[str, Any] = {
            "run_id": run_id,
            "manifest_id": manifest_id,
            "failed": len(failed_results),
            "defects": created_defects,
            "auth_replay_defects": len(replay_created),
            "missing_scripts": missing_dicts,
            "stale_scripts": stale_dicts,
            "not_collected": not_collected,
            **({"defect_verification": verification_result} if verification_result else {}),
        }
        if diag_runs:
            finish_payload["agent_telemetry"] = _build_agent_telemetry(diag_runs, ["triage", "pytest-script"])
        _finish_task(task_id, "completed", finish_payload)
    except Exception as exc:  # noqa: BLE001
        with session_scope() as db:
            run_row = db.get(TestRunRow, run_id, with_for_update=True)
            if run_row and run_row.status != "cancelled":
                run_row.status = "failed"
                run_row.finished_at = datetime.now(UTC)
        _finish_task(task_id, "failed", {}, error=f"{type(exc).__name__}: {exc}")


async def _ai_diagnose_failure(
    task_id: str,
    project_id: str,
    tc: TestCaseRow,
    sc: TestScriptRow,
    res_row: TestResultRow,
    model: str | None,
    *,
    version_id: str | None = None,
    cfg: ProjectConfig | None = None,
    extra_env: dict[str, str] | None = None,
    repro_count: int = 1,
    repro_total: int = 1,
    repro_summaries: list[dict[str, Any]] | None = None,
    evidence_dirs: dict[str, Path] | None = None,
) -> tuple[dict[str, Any], AgentResult]:
    if cfg is None or extra_env is None:
        with session_scope() as db:
            cfg, extra_env = db_to_project_config(db, project_id, version_id)
    alias = load_models().model_for("failure_triage", model)
    _set_task_model(task_id, alias)
    settings = RuntimeSettings()
    tp = _case_to_test_point(tc)
    old_refs: list[AssertionRef] = []
    for raw_a in sc.assertions or []:
        with contextlib.suppress(Exception):
            ref = AssertionRef.model_validate(raw_a)
            with contextlib.suppress(ValueError):
                ref = ref.model_copy(update={"expectation_id": normalize_expectation_id(ref.expectation_id)})
            old_refs.append(ref)
    diagnosis: dict[str, Any] = {}
    diag_task_id = f"{task_id}-diag-{tc.code}"
    last_heal_run_by_hash: dict[str, Any] = {}

    trace_file, frontend_invariants = _collect_failure_trace_and_invariants(
        tc.code,
        sc.filename,
        res_row.evidence,
        evidence_dirs,
    )
    trace_dissection: dict[str, Any] | None = None
    if trace_file is not None:
        with contextlib.suppress(Exception):
            trace_dissection = await asyncio.to_thread(dissect_trace_zip, trace_file, max_actions=20)

    failure_ctx_payload: dict[str, Any] = {
        "case_code": tc.code,
        "case_title": tc.title,
        "module": tc.module,
        "priority": tc.priority,
        "actor": tc.actor,
        "expectations": tc.expectations or [],
        "trace": tc.trace or {},
        "repro_count": repro_count,
        "repro_total": repro_total,
        "repro_summaries": repro_summaries or [],
        "error_message": res_row.error_message,
        "expectation_results": res_row.expectation_results or [],
        "cleanup_results": res_row.cleanup_results or [],
        "evidence": res_row.evidence or [],
        "script_filename": sc.filename,
        "script_version": sc.version,
    }
    if trace_dissection is not None:
        failure_ctx_payload["trace_dissection"] = trace_dissection
    if frontend_invariants:
        failure_ctx_payload["frontend_invariants"] = frontend_invariants
    ctx_state, prepare_hook, base_tools, extra_read_roots = _make_context_setup(
        project_id=project_id,
        cfg=cfg,
        extra_env=extra_env,
        sub_task_id=diag_task_id,
        task_id=task_id,
        workflow="failure_triage",
        model=alias,
        version_id=version_id or tc.version_id,
        requirement_id=tc.requirement_id,
        evidence_dirs=evidence_dirs,
        extra_files={"failure_context.json": failure_ctx_payload},
    )

    async def _exec_heal_source(src: str, run_kind: str = "script_trial") -> tuple[Any, Path]:
        with tempfile.TemporaryDirectory(prefix="aqa-heal-") as tmp:
            fp = Path(tmp) / sc.filename
            fp.write_text(src, encoding="utf-8")
            rec = await asyncio.to_thread(
                _run_pytest_locked,
                cfg,
                extra_env,
                project_id,
                [fp],
                run_kind,
                actor=tc.actor,
                actors=tc.actors,
                task_id=diag_task_id,
            )
        ev_dir = _copy_run_evidence(project_id, rec.id, ctx_state["workdir"])
        return rec, ev_dir

    @tool(
        "run_tests",
        "沙箱隔离试跑修复后的自愈脚本（传 file_path 或 source_code），拷贝运行证据到 evidence/<run_id>/ 并核验运行期断言命中。",
        {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "source_code": {"type": "string"},
            },
        },
    )
    async def heal_run_tests_tool(args: dict[str, Any]) -> dict[str, Any]:
        src = args.get("source_code")
        if not src:
            rel = str(args.get("file_path") or sc.filename).strip()
            try:
                fp = _resolve_workdir_file(ctx_state["workdir"], rel)
            except ValueError:
                return _text(f"文件路径越界：{rel}", is_error=True)
            if not fp.exists():
                return _text(f"未找到脚本文件：{rel}", is_error=True)
            src = fp.read_text(encoding="utf-8")

        rec, ev_dir = await _exec_heal_source(src, "script_trial")
        last_heal_run_by_hash[_src_hash(src)] = rec
        runtime_errs = verify_runtime_execution(tp, rec)
        return _text(
            {
                "run_id": rec.id,
                "exit_code": rec.exit_code,
                "summary": rec.summary,
                "runtime_errors": runtime_errs,
                "evidence_dir": str(ev_dir),
                "report": format_run_for_agent(rec),
            }
        )

    @tool(
        "submit_diagnosis",
        "提交失败根因诊断；若为 script_issue 并提供 healed_source_code，须通过断言防篡改守卫 + 连续 2 次幂等实跑全绿方可保存自愈版本。",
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
        healed_ver: int | None = None
        if args["category"] == "script_issue" and args.get("healed_source_code"):
            healed_src = str(args["healed_source_code"])
            new_analysis = analyze_script(healed_src, tp)
            if not new_analysis.ok:
                emit_task_event(
                    task_id,
                    "guard_feedback",
                    f"{tc.code} 自愈脚本未通过 AST 断言守卫：{'；'.join(new_analysis.errors[:3])}",
                    {"case_code": tc.code, "errors": new_analysis.errors},
                )
                return _text({"accepted": False, "errors": new_analysis.errors}, is_error=True)
            # 新脚本覆盖全部预期仍可能削弱原断言，还需逐项对照修复前的断言。
            problems = compare_for_heal(old_refs, new_analysis.assertions)
            if problems:
                emit_task_event(
                    task_id,
                    "guard_feedback",
                    f"{tc.code} 自愈脚本试图削弱或修改断言，已被防篡改守卫拦截",
                    {"case_code": tc.code, "problems": problems},
                )
                return _text(
                    {"accepted": False, "reason": "自愈不允许修改断言，请改判 expectation_outdated", "problems": problems},
                    is_error=True,
                )

            required_runs = max(1, int(getattr(settings, "script_idempotency_runs", 2) or 2))
            digest = _src_hash(healed_src)
            run1 = last_heal_run_by_hash.get(digest)
            errs1 = verify_runtime_execution(tp, run1) if run1 is not None else ["尚未实跑"]
            ev_dir1: Path | None = None
            if run1 is None or errs1:
                run1, ev_dir1 = await _exec_heal_source(healed_src, "script_trial")
                last_heal_run_by_hash[digest] = run1
                errs1 = verify_runtime_execution(tp, run1)
            if errs1:
                emit_task_event(
                    task_id,
                    "guard_feedback",
                    f"{tc.code} 自愈脚本第 1 次实跑未通过运行期门禁：{'；'.join(errs1[:3])}",
                    {"case_code": tc.code, "run_id": run1.id, "errors": errs1},
                )
                return _text(
                    {
                        "accepted": False,
                        "stage": "heal_trial_1",
                        "run_id": run1.id,
                        "errors": errs1,
                        "evidence_dir": str(ev_dir1 or (ctx_state["workdir"] / "evidence" / run1.id)),
                        "report": format_run_for_agent(run1),
                    },
                    is_error=True,
                )

            for trial_idx in range(2, required_runs + 1):
                run_n, ev_dir_n = await _exec_heal_source(healed_src, "script_trial")
                errs_n = verify_runtime_execution(tp, run_n)
                if errs_n:
                    last_heal_run_by_hash.pop(digest, None)
                    emit_task_event(
                        task_id,
                        "guard_feedback",
                        f"{tc.code} 自愈脚本连续第 {trial_idx} 次幂等实跑失败：{'；'.join(errs_n[:3])}",
                        {"case_code": tc.code, "run_id": run_n.id, "errors": errs_n},
                    )
                    return _text(
                        {
                            "accepted": False,
                            "stage": f"heal_idempotency_trial_{trial_idx}",
                            "run_id": run_n.id,
                            "errors": errs_n,
                            "evidence_dir": str(ev_dir_n),
                            "report": format_run_for_agent(run_n),
                        },
                        is_error=True,
                    )

            with session_scope() as db2:
                prev_v = db2.scalars(
                    select(TestScriptRow.version).where(TestScriptRow.test_case_id == tc.id).order_by(TestScriptRow.version.desc())
                ).first()
                ver = max(prev_v or sc.version, sc.version) + 1
                db2.add(
                    TestScriptRow(
                        test_case_id=tc.id,
                        test_case_version=tc.version,
                        expected_hash=effective_expected_hash(tc),
                        script_hash=compute_script_hash(healed_src),
                        kind=sc.kind,
                        version=ver,
                        filename=sc.filename,
                        source_code=healed_src,
                        assertions=[a.model_dump() for a in new_analysis.assertions],
                        verification_status="passed",
                        verification_note=f"AI 自愈连续 {required_runs} 次幂等实跑 100% 命中通过",
                        change_reason=f"AI 自动自愈：{args['root_cause'][:120]}",
                        created_by={"task_id": task_id, "model": alias, "materials": (sc.created_by or {}).get("materials", [])},
                    )
                )
                healed_ver = ver

        diagnosis.update({**args, "healed_script_version": healed_ver})
        heal_note = f"（已通过双跑幂等生成自愈脚本 v{healed_ver}）" if healed_ver else ""
        emit_task_event(
            task_id,
            "triage_submitted",
            f"{tc.code} 根因判定为 {args['category']}{heal_note}：{str(args.get('root_cause') or '')[:140]}",
            {"case_code": tc.code, "category": args["category"], "healed_script_version": healed_ver, "root_cause": args.get("root_cause", "")},
        )
        return _text({"recorded": True, "healed_script_version": healed_ver})

    prompt = f"""# 测试失败深度根因诊断与自愈
失败用例：{tc.code}（{tc.title}）
隔离复现率：**{repro_count}/{repro_total} 次失败**（`{repro_total}/{repro_total}` 倾向稳定必现；部分失败请排查竞态/环境/脏数据）

## 完整证据与上下文挂载
- 失败明细、多次复现摘要、以及预解析的 Playwright `trace_dissection`（若存在 `trace-*.zip`）与 `frontend_invariants`（前端隐性 DOM/控制台/网络异常）：`.aqa-context/failure_context.json`；
- 主运行及全部复现重跑的完整证据（`http.jsonl`、`db.jsonl`、`trace-*.zip`、`screenshot-*.png`、`dom-*.html`、`stdout.txt`、`outcomes.json`）：`.aqa-context/evidence/`；
- 本地源码、`code_map`、Git 历史/Diff、只读数据库与需求原型图：`.aqa-context/`（先读 `.aqa-context/INDEX.md`）；
- 当前脚本源码：
```python
{sc.source_code}
```

## 诊断与自愈步骤
1. 先精读 `.aqa-context/failure_context.json` 中的 `trace_dissection` 与 `frontend_invariants`；如需解剖 `.aqa-context/evidence/` 中其他复现轮次的 `trace-*.zip` 或提取关键帧图片，直接调用 `mcp__aqa__dissect_playwright_trace`，再结合 `http.jsonl` / `db.jsonl` 与 `mcp__aqa__inspect_image` 核验；
2. 调用 `mcp__aqa__git_inspect`（`log`/`diff`/`blame`）与 `query_readonly_db` 定位到具体代码行 `repo:file:line` 或引入 Commit；
3. 若判定为 `script_issue`（如定位器变更、数据准备问题），修复脚本并先用 `mcp__aqa__run_tests` 验证通过，再调用 `mcp__aqa__submit_diagnosis` 提交 `healed_source_code`（不得修改任何断言，且平台将自动执行连续 2 次幂等双跑校验）；
4. 若判定为 `product_defect` / `env_issue` / `expectation_outdated`，直接调用 `mcp__aqa__submit_diagnosis` 给出精准代码级根因。
"""
    task = AgentTask(
        workflow="failure_triage",
        project=cfg,
        model=alias,
        task_id=diag_task_id,
        prompt=prompt,
        label=f"根因诊断 {tc.code}",
        system_append=_compose_workflow_system_append(
            "你是资深测试失败根因诊断与自愈专家，遵循 triage 与 pytest-script 技能，善用 .aqa-context/ 证据、inspect_image 与 git_inspect 精准归因。"
        ),
        builtin_tools=ALL_BUILTIN_TOOLS,
        mcp_tools=[*base_tools, heal_run_tests_tool, submit_diag],
        skills=["triage", "pytest-script"],
        max_turns=settings.max_turns_failure_triage,
        extra_read_roots=extra_read_roots,
        prepare_workdir_hook=prepare_hook,
        on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
    )
    res = await _agent_runner.run_agent(task, settings)
    return diagnosis, res

