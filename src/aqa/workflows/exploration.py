"""AI 深度灰盒自主探索工作流（`exploration`：浏览器会话工具、哨兵硬缺陷保底沉淀与越权复扫）。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool
from sqlalchemy import select

from aqa import exploration as _exploration_mod
from aqa.agent import runner as _agent_runner
from aqa.agent.runner import AgentTask
from aqa.case_modes import check_errors, regression_kind
from aqa.common import clip_str
from aqa.config import RuntimeSettings, load_models
from aqa.context.hub import _normalize_cov_path
from aqa.db.session import session_scope
from aqa.db.tables import (
    AgentTaskRow,
    BusinessRuleRow,
    DefectRow,
    ExplorationSessionRow,
    ProjectRow,
    TestCaseRow,
    TestScriptRow,
)
from aqa.execution import format_run_for_agent
from aqa.exploration import PERSONA_PROMPTS
from aqa.guard.assertions import analyze_script, verify_runtime_execution
from aqa.quality_gates import compute_script_hash, effective_expected_hash
from aqa.runtime.db import actor_session_lock
from aqa.store import exploration_directory
from aqa.workflows.defects import (
    _auto_record_auth_replay_defects,
    _classify_a11y_subtype,
    _classify_defect_symptom_class,
    _effective_endpoint_anchors,
    _extract_defect_root_signature,
    _find_cross_stage_duplicate_defect,
    _merge_into_existing_defect,
    _normalize_api_or_route_anchor,
    classify_diff_type,
    compute_defect_fingerprint,
    recompute_defect_repro,
    record_defect_observation,
)
from aqa.workflows.runtime_bridge import (
    _EXPECTATION_ITEM_SCHEMA,
    _TRACE_SCHEMA,
    ALL_BUILTIN_TOOLS,
    _build_agent_telemetry,
    _build_rule_code_map,
    _case_to_test_point,
    _compose_workflow_system_append,
    _copy_run_evidence,
    _finish_task,
    _make_context_setup,
    _next_code,
    _repair_case_expectations_in_memory,
    _resolve_rule_ids_from_codes,
    _resolve_workdir_file,
    _run_pytest_locked,
    _set_task_model,
    _src_hash,
    _text,
    _validate_trace_if_needed,
    db_to_project_config,
    emit_task_event,
)
from aqa.workflows.step_review import INTENT_FIELDS, review_step


def _get_persona_prompt_text(persona: str, default_key: str = "flow_walker") -> str:
    """动态读取 `aqa.exploration.PERSONA_PROMPTS`（保留运行时 monkeypatch 友好性）。"""
    ext_map = getattr(_exploration_mod, "PERSONA_PROMPTS", PERSONA_PROMPTS)
    if isinstance(ext_map, dict) and ext_map:
        return str(ext_map.get(persona) or ext_map.get(default_key) or PERSONA_PROMPTS.get(persona, ""))
    return str(PERSONA_PROMPTS.get(persona) or PERSONA_PROMPTS.get(default_key, ""))


def _normalize_sentinel_route_key(raw_url_or_route: str) -> tuple[str, str]:
    """返回 (canonical_route_key, display_route)，例如 ('/checkout', '/checkout') 或 ('/', '/')。"""
    raw = str(raw_url_or_route or "/").strip() or "/"
    norm_ui = raw
    with contextlib.suppress(ImportError):
        from aqa.runtime.ui_perception import normalize_ui_route

        norm_ui = normalize_ui_route(raw)
    anchor = _normalize_api_or_route_anchor(norm_ui) or _normalize_api_or_route_anchor(raw)
    if anchor:
        return anchor, anchor
    return "/", "/"


def _classify_hard_sentinel_for_persistence(
    anom: dict[str, Any],
    *,
    include_a11y_audit: bool,
) -> dict[str, Any] | None:
    """筛选零误报高确信度 DOM 哨兵异常（破图、空交互控件、运行时脏占位符、>=50% 严重移动端碰撞，及按需开启的 a11y_*）。"""
    if not isinstance(anom, dict):
        return None
    kind = str(anom.get("kind") or "").strip().lower()
    cat = str(anom.get("category") or "").strip().lower()
    tier = str(anom.get("tier") or "").strip().lower()
    detail = str(anom.get("detail") or "").strip()
    sig = str(anom.get("signature") or "").strip()
    raw_route = str(anom.get("route") or anom.get("url") or anom.get("_step_url") or "/")
    route_key, disp_route = _normalize_sentinel_route_key(raw_route)

    is_a11y = tier == "a11y" or kind.startswith("a11y_") or cat.startswith("a11y")
    if is_a11y:
        if not include_a11y_audit:
            return None
        canon_cat = kind if kind.startswith("a11y_") else "a11y_violation"
        sel = str(anom.get("selector") or anom.get("src") or anom.get("placeholder") or sig or "element").strip()
        token = sel[:160]
        if kind == "a11y_low_contrast":
            ratio = anom.get("contrast_ratio")
            ratio_txt = f" ({ratio}:1 < 4.5:1)" if ratio is not None else ""
            title = f"[Route {disp_route}] Low text contrast{ratio_txt} on {sel[:64]}"
            expected = "Visible interactive text and labels meet WCAG AA 4.5:1 minimum contrast ratio"
        elif kind == "a11y_missing_form_label":
            title = f"[Route {disp_route}] Form control {sel[:64]} lacks accessible label"
            expected = "Every visible form control has an associated <label>, aria-label, or aria-labelledby"
        elif kind == "a11y_missing_img_alt":
            title = f"[Route {disp_route}] Visible image {sel[:64]} lacks alt attribute"
            expected = "Non-decorative visible <img> elements provide an informative alt attribute"
        else:
            title = f"[Route {disp_route}] Ungrouped controls or WCAG violation on {sel[:64]}"
            expected = "Related form/filter controls use semantic <fieldset>/<legend> or role='group'"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": canon_cat,
            "token": token,
            "selector": sel,
            "distinct_hint": sel,
            "title": title[:300],
            "severity": "minor",
            "defect_type": "无障碍(WCAG)缺陷",
            "expected": expected,
            "actual": (detail or title)[:1000],
        }

    if kind in ("broken_image", "hidden_card_image") or cat in ("broken_image", "broken_asset"):
        src_val = str(anom.get("src") or "").strip()
        sel = str(anom.get("selector") or "img").strip()
        token = (src_val or sel or sig or "img")[:160]
        src_name = Path(src_val.split("?", 1)[0]).name if src_val else ""
        label_part = src_name or sel[:48]
        title = f"[Route {disp_route}] Broken or unexpectedly hidden image ({label_part}) on {sel[:48]}"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": "broken_image",
            "token": token,
            "selector": sel,
            "distinct_hint": src_name or sel,
            "title": title[:300],
            "severity": "minor",
            "defect_type": "UI/视觉资源异常",
            "expected": "Visible content and card images load cleanly with non-zero natural dimensions",
            "actual": (detail or f"Image failed to render on {disp_route}: {sel} src={src_val}")[:1000],
        }

    if kind == "empty_interactive_control" or cat in ("empty_interactive_control", "empty_control"):
        sel = str(anom.get("selector") or "button").strip()
        href_val = str(anom.get("href") or "").strip()
        token = (f"{sel}:{href_val}".strip(":") or sig or "control")[:160]
        title = f"[Route {disp_route}] Empty interactive control ({sel[:64]}) lacks visible text and label"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": "empty_interactive_control",
            "token": token,
            "selector": sel,
            "distinct_hint": sel,
            "title": title[:300],
            "severity": "major",
            "defect_type": "UI/交互控件缺陷",
            "expected": "Interactive buttons and links render visible label text or accessible aria-label/title",
            "actual": (detail or title)[:1000],
        }

    if kind in ("dirty_placeholder", "dirty_placeholder_text", "dirty_select_option") or cat in (
        "dirty_placeholder_text",
        "dirty_placeholder",
        "runtime_placeholder",
    ):
        sel = str(anom.get("selector") or "element").strip()
        leak_txt = str(anom.get("snippet") or anom.get("option_text") or anom.get("pattern") or "").strip()
        token = (f"{sel}:{leak_txt[:80]}".strip(":") or sig or "placeholder")[:160]
        preview = (leak_txt[:48] or "runtime placeholder").replace("\n", " ")
        title = f"[Route {disp_route}] Leaked runtime placeholder '{preview}' in {sel[:48]}"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": "dirty_placeholder_text",
            "token": token,
            "selector": sel,
            "distinct_hint": leak_txt[:48] or sel,
            "title": title[:300],
            "severity": "major",
            "defect_type": "功能/占位符泄漏",
            "expected": "UI renders valid domain data without leaked undefined/NaN/Error/Missing value/i18n keys",
            "actual": (detail or title)[:1000],
        }

    if kind in ("responsive_collision", "responsive_element_overlap") or (
        cat in ("responsive_collision", "responsive")
        and ("overlap" in kind or "collision" in kind or anom.get("overlap_pct") is not None)
    ):
        raw_pct = anom.get("overlap_pct")
        if raw_pct is None and detail:
            m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", detail)
            if m_pct:
                raw_pct = m_pct.group(1)
        try:
            pct_val = float(raw_pct) if raw_pct is not None else 0.0
        except (TypeError, ValueError):
            pct_val = 0.0
        if pct_val < 50.0:
            return None
        pair_desc = (
            f"{anom.get('element_a') or ''} vs {anom.get('element_b') or ''}".strip(" vs")
            or str(anom.get("selector") or sig or "controls")
        )
        token = (sig or pair_desc)[:160]
        title = f"[Route {disp_route}] Severe mobile responsive collision ({round(pct_val)}% overlap) on {pair_desc[:64]}"
        return {
            "route_key": route_key,
            "display_route": disp_route,
            "category": "responsive_collision",
            "token": token,
            "selector": str(anom.get("selector") or pair_desc)[:80],
            "distinct_hint": pair_desc[:48],
            "title": title[:300],
            "severity": "minor",
            "defect_type": "响应式布局缺陷",
            "expected": "Interactive controls and labels do not collide (>=50% overlap) at 390x844 mobile viewport",
            "actual": (detail or title)[:1000],
        }

    return None


def _auto_persist_hard_sentinel_defects(
    *,
    browser_session: Any,
    task_id: str,
    session_id: str,
    project_id: str,
    version_id: str,
    req_id: str | None,
    alias: str,
    auto_confirm: bool,
    shot_dir: Path,
    start_path: str,
    include_a11y_audit: bool,
    defect_ids: list[str],
    max_per_session: int = 12,
) -> list[str]:
    """探索结束兜底持久化：将 passive_observer / step_logs 中已检出但因步数耗尽未上报的高确信度 DOM 硬缺陷落库。"""
    if browser_session is None:
        return []

    sig_to_step_meta: dict[str, tuple[int, str, str]] = {}
    step_anomalies: list[dict[str, Any]] = []
    for st in getattr(browser_session, "steps", None) or []:
        st_no = int(getattr(st, "step", 0) or 0)
        st_shot = str(getattr(st, "screenshot", "") or "")
        st_url = str(getattr(st, "url", "") or start_path or "/")
        for ua in getattr(st, "ui_anomalies", None) or []:
            if not isinstance(ua, dict):
                continue
            ua_sig = str(ua.get("signature") or "").strip()
            if ua_sig and ua_sig not in sig_to_step_meta:
                sig_to_step_meta[ua_sig] = (st_no, st_shot, st_url)
            step_anomalies.append({**ua, "_step": st_no, "_screenshot": st_shot, "_step_url": st_url})

    collected_raw: list[dict[str, Any]] = []
    observers: list[Any] = []
    primary_obs = getattr(browser_session, "_passive_observer", None) or getattr(
        browser_session, "passive_observer", None
    )
    if primary_obs is not None:
        observers.append(primary_obs)
    for tab_item in getattr(browser_session, "_tabs", None) or []:
        if isinstance(tab_item, dict):
            t_obs = tab_item.get("observer") or tab_item.get("passive_observer")
            if t_obs is not None and t_obs not in observers:
                observers.append(t_obs)
    for obs in observers:
        for item in list(getattr(obs, "anomaly_history", None) or []) + list(
            getattr(obs, "dom_anomalies", None) or []
        ):
            if isinstance(item, dict):
                collected_raw.append(item)
    collected_raw.extend(step_anomalies)

    if not collected_raw:
        return []

    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen_triples: set[tuple[str, str, str]] = set()
    for raw_anom in collected_raw:
        classified = _classify_hard_sentinel_for_persistence(
            raw_anom,
            include_a11y_audit=include_a11y_audit,
        )
        if classified is None:
            continue
        # 同一异常可能同时出现在步骤记录和被动观测里。保留路由维度，避免误删不同页面上的同类问题。
        triple = (classified["route_key"], classified["category"], classified["token"].lower())
        if triple in seen_triples:
            continue
        seen_triples.add(triple)
        candidates.append((raw_anom, classified))

    if not candidates:
        return []

    created_ids: list[str] = []
    created_events: list[tuple[str, str, str]] = []
    has_http_log = (shot_dir / "http.jsonl").exists()

    with session_scope() as db:
        existing_rows = db.scalars(
            select(DefectRow).where(
                DefectRow.project_id == project_id,
                DefectRow.version_id == version_id,
                DefectRow.status.notin_(("closed", "rejected_fp")),
            )
        ).all()

        existing_meta: list[tuple[set[str], str, str | None, str]] = []
        for row in existing_rows:
            ex_anchors, _ = _extract_defect_root_signature(
                row.title or "",
                row.defect_type or "",
                list(row.steps or []),
                row.actual or "",
                row.root_cause or "",
                list(row.evidence or []),
            )
            ex_routes = {a for a in _effective_endpoint_anchors(ex_anchors) if a.startswith("/")}
            if not ex_routes:
                ex_routes = {"/"}
            ex_sym = _classify_defect_symptom_class(row.title or "", row.defect_type or "", row.actual or "")
            ex_a11y = (
                _classify_a11y_subtype(row.title or "", row.defect_type or "", row.actual or "")
                if ex_sym == "a11y_contrast_or_label"
                else None
            )
            ex_blob = f"{row.title or ''} {row.actual or ''} {' '.join(str(e) for e in (row.evidence or []))}".lower()
            existing_meta.append((ex_routes, ex_sym, ex_a11y, ex_blob))

        for raw_anom, info in candidates:
            if len(created_ids) >= max_per_session:
                break
            r_key = info["route_key"]
            c_cat = info["category"]
            in_sym = _classify_defect_symptom_class(info["title"], info["defect_type"], info["actual"])
            in_a11y = (
                _classify_a11y_subtype(info["title"], info["defect_type"], info["actual"])
                if in_sym == "a11y_contrast_or_label"
                else None
            )
            hint_low = str(info.get("distinct_hint") or "").strip().lower()

            already_covered = False
            for ex_routes, ex_sym, ex_a11y, ex_blob in existing_meta:
                if r_key not in ex_routes:
                    continue
                if hint_low and len(hint_low) >= 4 and hint_low in ex_blob:
                    already_covered = True
                    break
                if c_cat == "broken_image" and ex_sym == "broken_image":
                    already_covered = True
                    break
                if c_cat == "responsive_collision" and ex_sym == "responsive_layout":
                    already_covered = True
                    break
                if (
                    c_cat.startswith("a11y")
                    and ex_sym == "a11y_contrast_or_label"
                    and (not in_a11y or not ex_a11y or in_a11y == ex_a11y)
                ):
                    already_covered = True
                    break
                if c_cat == "empty_interactive_control" and (
                    ex_sym == "typo_or_copy"
                    or any(k in ex_blob for k in ("empty", "空按钮", "无文本", "空链接"))
                ):
                    already_covered = True
                    break
                if c_cat == "dirty_placeholder_text" and any(
                    k in ex_blob
                    for k in ("missing value", "undefined", "nan", "[object object]", "not found", "placeholder", "占位符", "i18n")
                ):
                    already_covered = True
                    break

            if already_covered:
                continue

            raw_sig = str(raw_anom.get("signature") or "").strip()
            st_no, st_shot, st_url = sig_to_step_meta.get(
                raw_sig,
                (
                    int(raw_anom.get("_step") or len(getattr(browser_session, "steps", []) or []) or 1),
                    str(raw_anom.get("_screenshot") or ""),
                    str(raw_anom.get("_step_url") or raw_anom.get("url") or raw_anom.get("route") or start_path or "/"),
                ),
            )
            ev_list: list[str] = []
            if st_shot:
                ev_list.append(f"exploration:{session_id}/{st_shot}")
            elif getattr(browser_session, "steps", None) and getattr(browser_session.steps[-1], "screenshot", ""):
                ev_list.append(f"exploration:{session_id}/{browser_session.steps[-1].screenshot}")
            if has_http_log:
                ev_list.append(f"exploration:{session_id}/http.jsonl")
            clean_ua = {k: v for k, v in raw_anom.items() if not str(k).startswith("_")}
            ev_list.append(f"ui_anomaly: {json.dumps(clean_ua, ensure_ascii=False)[:240]}")

            steps_list = [f"访问路由 {info['display_route']}（探索步骤 {max(1, st_no)}，URL: {st_url}）并检查 DOM/布局渲染状态"]
            anchor_ev = [*ev_list, st_url]
            anchors, bucket = _extract_defect_root_signature(
                info["title"],
                info["defect_type"],
                steps_list,
                info["actual"],
                "",
                anchor_ev,
            )
            norm_title = re.sub(r"\s+", " ", info["title"].lower())
            dup = _find_cross_stage_duplicate_defect(
                db,
                project_id,
                version_id,
                anchors,
                bucket,
                norm_title,
                incoming_source_kind="exploration",
                incoming_defect_type=info["defect_type"],
                incoming_actual=info["actual"],
            )
            if dup is not None:
                continue

            # AQA-04: 单次硬哨兵发现禁止直接 auto_confirm，先以 pending_confirm + 未独立复现观察落库
            sent_dt = classify_diff_type(info["defect_type"], info["expected"], info["actual"])
            sent_fp = compute_defect_fingerprint(
                anchors=anchors,
                bucket=bucket,
                diff_type=sent_dt,
                defect_type=info["defect_type"],
                symptom_class=in_sym,
                title=info["title"],
                actual=info["actual"],
            )
            dcode = _next_code(db, DefectRow, project_id, "DEF")
            d = DefectRow(
                code=dcode,
                project_id=project_id,
                version_id=version_id,
                requirement_id=req_id,
                title=info["title"],
                severity=info["severity"],
                defect_type=info["defect_type"],
                status="pending_confirm",
                steps=steps_list,
                expected=info["expected"],
                actual=info["actual"],
                root_cause=f"PassivePageObserver DOM/Layout Sentinel 自动检出高确信度异常 ({c_cat})",
                evidence=ev_list,
                repro_count=1,
                repro_total=1,
                fingerprint=sent_fp,
                related_defect_ids=[],
                source_kind="exploration",
                created_by={
                    "task_id": task_id,
                    "workflow": "exploration",
                    "model": alias,
                    "session_id": session_id,
                    "auto_sentinel_fallback": True,
                },
            )
            db.add(d)
            db.flush()
            record_defect_observation(
                db,
                d,
                attempt_id=f"exp:{session_id}:sentinel:{len(created_ids)}:{sent_fp[:16]}",
                source_kind="exploration",
                outcome="failed",
                diff_type=sent_dt,
                fingerprint=sent_fp,
                is_independent_repro=False,
                is_verified=False,
                title=info["title"],
                defect_type=info["defect_type"],
                steps=steps_list,
                expected=info["expected"],
                actual=info["actual"],
                root_cause=d.root_cause,
                evidence=ev_list,
                created_by=dict(d.created_by or {}),
            )
            created_ids.append(d.id)
            if d.id not in defect_ids:
                defect_ids.append(d.id)
            created_events.append((dcode, info["severity"], info["title"]))
            existing_meta.append(
                (
                    {r_key},
                    in_sym,
                    in_a11y,
                    f"{info['title']} {info['actual']} {' '.join(ev_list)}".lower(),
                )
            )

        if created_ids:
            es_row = db.get(ExplorationSessionRow, session_id)
            if es_row:
                es_row.defect_ids = list(defect_ids)

    for dcode, sev, dtitle in created_events:
        emit_task_event(
            task_id,
            "finding",
            f"哨兵兜底自动落库未上报硬缺陷 {dcode} [{sev}]: {dtitle}",
            {"defect_code": dcode, "auto_sentinel_fallback": True},
        )
    return created_ids


async def run_exploration(
    task_id: str,
    session_id: str,
    model: str | None,
    *,
    include_a11y_audit: bool | None = None,
    options: dict[str, Any] | None = None,
) -> None:
    """运行 AI 深度灰盒自主探索：全量 .aqa-context/ + 弹窗优先分层快照 + 全量 XHR 抓包 + 当场实证与用例/脚本沉淀。"""
    from concurrent.futures import ThreadPoolExecutor

    from aqa.exploration import AmbiguousLocatorError, BrowserExplorerSession, StaleSnapshotRefError

    emit_task_event(task_id, "started", "正在初始化浏览器与灰盒自主探索全量上下文…")
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aqa-explorer")
    loop = asyncio.get_running_loop()
    browser_session: BrowserExplorerSession | None = None
    defect_ids: list[str] = []

    try:
        with session_scope() as db:
            es = db.get(ExplorationSessionRow, session_id)
            if not es:
                raise KeyError(f"探索会话不存在: {session_id}")
            proj = db.get(ProjectRow, es.project_id)
            if not proj:
                raise KeyError("项目不存在")
            task_row = db.get(AgentTaskRow, task_id)
            task_payload = dict(task_row.payload or {}) if task_row and isinstance(task_row.payload, dict) else {}
            cfg, extra_env = db_to_project_config(db, es.project_id, es.version_id)
            rules = db.scalars(
                select(BusinessRuleRow).where(BusinessRuleRow.project_id == es.project_id, BusinessRuleRow.status == "active")
            ).all()

            if owner := os.getenv("AQA_SANDBOX_TASK_ID"):
                es.artifacts_meta = {**(es.artifacts_meta or {}), "sandbox_task_id": owner}
            shot_dir = exploration_directory(es)
            project_id, project_code, version_id = es.project_id, proj.code, es.version_id
            req_id = es.requirement_id
            surface_code, actor, start_path = es.surface_code, es.actor or None, es.start_path or "/"
            max_steps, allow_destructive = es.max_steps, es.allow_destructive
            charter, persona, title = es.charter, es.persona, es.title
            auto_confirm = proj.auto_confirm_repro_defect
            record_video_on_failure = bool(getattr(proj, "record_video_on_failure", True))

        if include_a11y_audit is not None:
            effective_include_a11y = bool(include_a11y_audit)
        elif isinstance(options, dict) and ("include_a11y_audit" in options or "include_a11y" in options):
            effective_include_a11y = bool(options.get("include_a11y_audit") or options.get("include_a11y"))
        else:
            effective_include_a11y = bool(
                task_payload.get("include_a11y_audit") or task_payload.get("include_a11y", False)
            )

        session_kwargs: dict[str, Any] = {
            "max_steps": max_steps,
            "allow_destructive": allow_destructive,
        }
        with contextlib.suppress(TypeError, ValueError):
            sig_params = inspect.signature(BrowserExplorerSession).parameters
            if "persona" in sig_params:
                session_kwargs["persona"] = persona
            if "include_a11y" in sig_params:
                session_kwargs["include_a11y"] = effective_include_a11y
            if "record_video" in sig_params:
                session_kwargs["record_video"] = record_video_on_failure
        browser_session = BrowserExplorerSession(
            cfg, surface_code, shot_dir, **session_kwargs
        )

        # 1. 启动浏览器并登录起始页面（按测试账号加会话互斥锁防 SSO 互踢）
        emit_task_event(task_id, "browser_start", f"正在打开 {surface_code} 并以账号 {actor or '匿名'} 登录…")

        def _start_locked() -> dict[str, Any]:
            assert browser_session is not None
            with actor_session_lock(project_id, actor):
                return browser_session.start(actor=actor, start_path=start_path)

        defect_ids: list[str] = []
        case_ids: list[str] = []
        spec_conflicts: list[dict[str, Any]] = []
        exp_runs_by_hash: dict[str, Any] = {}
        rule_code_to_id = _build_rule_code_map(list(rules))
        existing_repo_paths = [r.path for r in cfg.repos if r.path and r.path.exists()]

        alias = load_models().model_for("exploration", model)
        _set_task_model(task_id, alias)
        settings = RuntimeSettings()

        ctx_state, prepare_hook, base_tools, extra_read_roots = _make_context_setup(
            project_id=project_id,
            cfg=cfg,
            extra_env=extra_env,
            sub_task_id=task_id,
            task_id=task_id,
            workflow="exploration",
            model=alias,
            version_id=version_id,
            requirement_id=req_id,
            extra_allowed_roots=[shot_dir],
            spec_conflicts=spec_conflicts,
        )
        if shot_dir not in extra_read_roots:
            extra_read_roots.append(shot_dir)

        # 登录与准备只读上下文彼此独立，浏览器操作始终在同一专用线程上执行。
        init_snap, manifest = await asyncio.gather(
            loop.run_in_executor(pool, _start_locked), prepare_hook(ctx_state["workdir"]),
        )

        step_logs: list[dict[str, Any]] = []

        def _sync_progress(intent: dict[str, Any] | None = None) -> None:
            assert browser_session is not None
            with session_scope() as db2:
                row = db2.get(ExplorationSessionRow, session_id)
                if row:
                    row.steps_executed = len(browser_session.steps)
                    row.pages_visited = list(browser_session.visited_urls)
                    # 追加新步骤，批量工具产生的多个快照共享本次操作目标。
                    for step in browser_session.steps[len(step_logs):]:
                        entry = step.to_dict()
                        previous = step_logs[-1] if step_logs else None
                        entry["review"] = review_step(entry, previous, intent or {})
                        step_logs.append(entry)
                    row.step_logs = list(step_logs)

        _sync_progress({"purpose": "打开探索起点", "expected": "显示目标系统页面"})
        emit_task_event(
            task_id,
            "step",
            f"第 1 步已进入：{init_snap['url']}（发现 {len(init_snap.get('interactive_elements') or [])} 个可交互控件）",
        )

        browser_lock = asyncio.Lock()

        async def _call_browser(fn: Any, label: str, intent: dict | None = None) -> dict[str, Any]:
            # 任务可能同时发出多条工具调用。浏览器与步骤索引必须按相同顺序提交。
            async with browser_lock:
                return await _execute_browser_action(fn, label, intent)

        async def _execute_browser_action(fn: Any, label: str, intent: dict | None) -> dict[str, Any]:
            assert browser_session is not None
            try:
                start = len(step_logs)
                snap = await loop.run_in_executor(pool, fn)
                _sync_progress(intent)
                snap_dict = snap if isinstance(snap, dict) else {}
                errs = (
                    len(snap_dict.get("console_errors") or [])
                    + len(snap_dict.get("failed_requests") or [])
                    + len(snap_dict.get("business_errors") or [])
                    + len(snap_dict.get("ui_anomalies") or [])
                )
                step_val = snap_dict.get("step", len(browser_session.steps))
                url_val = snap_dict.get("url", "")
                review = step_logs[-1]["review"] if len(step_logs) > start else {}
                emit_task_event(
                    task_id,
                    "step",
                    f"第 {step_val}/{max_steps} 步 {label} -> {url_val}" + (f" [捕获 {errs} 个异常]" if errs else ""),
                    {"step": step_val, "review": review, "url": url_val, "screenshot": snap_dict.get("screenshot")},
                )
                return _text(snap)
            except AmbiguousLocatorError as exc:
                _sync_progress(intent)
                emit_task_event(task_id, "guard_or_err", f"{label} 定位歧义（{len(exc.candidates)} 候选）：{exc}")
                return _text(
                    {"ok": False, "error_code": "AMBIGUOUS_LOCATOR", "message": str(exc), "candidates": exc.candidates},
                    is_error=True,
                )
            except StaleSnapshotRefError as exc:
                _sync_progress(intent)
                emit_task_event(task_id, "guard_or_err", f"{label} 快照引用过期：{exc}")
                return _text(
                    {"ok": False, "error_code": "STALE_SNAPSHOT_REF", "message": str(exc)},
                    is_error=True,
                )
            except Exception as exc:  # noqa: BLE001
                _sync_progress(intent)
                emit_task_event(task_id, "guard_or_err", f"{label} 失败/被拦截：{exc}")
                return _text(f"{label} 未执行：{exc}", is_error=True)

        _LOC_PROPS: dict[str, Any] = {
            **INTENT_FIELDS,
            "target": {"type": "string"},
            "row_key": {"type": "string", "description": "表格行/列表项唯一关键字，先缩小到该行再匹配"},
            "scope": {"type": "string", "description": "容器选择器，或传 'modal' 仅在当前弹窗内查找"},
            "role": {"type": "string", "description": "ARIA 角色，如 button/link/textbox/combobox"},
            "name": {"type": "string", "description": "配合 role 使用的可访问名称"},
            "label": {"type": "string", "description": "表单 label 文案"},
            "test_id": {"type": "string", "description": "data-testid 属性"},
            "exact": {"type": "boolean"},
            "snapshot_version": {"type": "integer", "description": "可选：校验快照编号防止点击过期元素"},
        }

        def _extract_loc_kwargs(args: dict[str, Any]) -> dict[str, Any]:
            keys = ("row_key", "scope", "role", "name", "label", "test_id", "exact", "snapshot_version")
            return {k: args[k] for k in keys if k in args and args[k] is not None and args[k] != ""}

        @tool(
            "browser_snapshot",
            "获取当前页面分层快照（默认同页增量 delta，传 full=true 获取全量）；支持 scope_selector 局部深挖与分页。",
            {
                "type": "object",
                "properties": {
                    "scope_selector": {"type": "string"},
                    "element_offset": {"type": "integer"},
                    "element_limit": {"type": "integer"},
                    "full": {"type": "boolean", "description": "为 true 时强制返回全量快照"},
                },
            },
        )
        async def t_snapshot(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            scope_sel = str(args.get("scope_selector") or "")
            offset = int(args.get("element_offset") or 0)
            limit = int(args.get("element_limit") or 200)
            force_full = bool(args.get("full", False))

            def _do_snap() -> dict[str, Any]:
                assert browser_session is not None
                try:
                    return browser_session.snapshot(
                        action="snapshot",
                        scope_selector=scope_sel,
                        element_offset=offset,
                        element_limit=limit,
                        force_full=force_full,
                    )
                except TypeError:
                    return browser_session.snapshot(action="snapshot")

            return await _call_browser(_do_snap, "快照")

        @tool(
            "browser_goto",
            "在白名单域名内跳转到指定相对路径或 URL（如 /#/person-rate）。",
            {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        )
        async def t_goto(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.goto(args["path"]), f"跳转 {args['path']}")

        @tool(
            "browser_click",
            "点击页面元素：支持 snapshot 编号、可见文本、CSS 选择器或语义定位（row_key/scope/role/name/label/test_id）。命中多候选会返回消歧列表。",
            {
                "type": "object",
                "properties": {
                    **_LOC_PROPS,
                    "wait_response_url": {"type": "string", "description": "点击前预登记等待的接口 URL 子串"},
                    "wait_selector": {"type": "string"},
                    "wait_url": {"type": "string"},
                },
            },
        )
        async def t_click(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            kw = _extract_loc_kwargs(args)
            for wk in ("wait_response_url", "wait_selector", "wait_url"):
                if args.get(wk):
                    kw[wk] = args[wk]
            tgt = str(args.get("target") or "")
            return await _call_browser(
                lambda: browser_session.click(tgt, **kw) if kw else browser_session.click(tgt),
                f"点击 {tgt or kw.get('name') or kw.get('row_key') or ''}",
                args,
            )

        @tool(
            "browser_click_xy",
            "按视口坐标 (x, y) 点击页面元素（适用于 Canvas 图表、无文本图标、SVG 或 iframe 内控件；仍受危险按钮守卫保护）。",
            {
                "type": "object",
                "properties": {
                    **INTENT_FIELDS,
                    "x": {"type": "integer", "description": "视口 X 坐标（像素）"},
                    "y": {"type": "integer", "description": "视口 Y 坐标（像素）"},
                },
                "required": ["x", "y"],
            },
        )
        async def t_click_xy(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            xi, yi = int(args["x"]), int(args["y"])
            return await _call_browser(lambda: browser_session.click_xy(xi, yi), f"坐标点击 ({xi},{yi})", args)

        @tool(
            "browser_fill",
            "在输入框填写文本（支持 target 或语义定位参数；测试数据请带 [AQA-TEST] 前缀）。",
            {"type": "object", "properties": {**_LOC_PROPS, "value": {"type": "string"}}, "required": ["value"]},
        )
        async def t_fill(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            kw = _extract_loc_kwargs(args)
            tgt = str(args.get("target") or "")
            return await _call_browser(
                lambda: browser_session.fill(tgt, args["value"], **kw) if kw else browser_session.fill(tgt, args["value"]),
                f"填写 {tgt or kw.get('label') or ''}",
                args,
            )

        @tool(
            "browser_select",
            "选择原生 <select> 或组件库下拉框的选项（支持 target 或语义定位参数）。",
            {"type": "object", "properties": {**_LOC_PROPS, "value": {"type": "string"}}, "required": ["value"]},
        )
        async def t_select(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            kw = _extract_loc_kwargs(args)
            tgt = str(args.get("target") or "")
            return await _call_browser(
                lambda: browser_session.select_option(tgt, args["value"], **kw) if kw else browser_session.select_option(tgt, args["value"]),
                f"下拉选择 {tgt}={args['value']}",
                args,
            )

        @tool(
            "browser_hover",
            "将鼠标悬停在目标元素上以触发悬浮菜单、Tooltip 或操作气泡（支持语义定位参数）。",
            {"type": "object", "properties": {**_LOC_PROPS}},
        )
        async def t_hover(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            kw = _extract_loc_kwargs(args)
            tgt = str(args.get("target") or "")
            return await _call_browser(
                lambda: browser_session.hover(tgt, **kw) if kw else browser_session.hover(tgt),
                f"悬停 {tgt or kw.get('name') or ''}",
                args,
            )

        @tool(
            "browser_run_steps",
            "按白名单批量执行 1~25 步确定性交互与校验（click/fill/select_option/hover/press/goto/wait_for/assert_visible/assert_text/assert_api/reload_and_check），遇错即停绝不重复提交写操作。",
            {
                "type": "object",
                "properties": {
                    **INTENT_FIELDS,
                    "steps": {"type": "array", "items": {"type": "object"}, "maxItems": 25},
                    "stop_on_error": {"type": "boolean"},
                    "flow_id": {"type": "string"},
                    "snapshot_version": {"type": "integer"},
                    "fixtures": {"type": "object"},
                },
                "required": ["steps"],
            },
        )
        async def t_run_steps(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(
                lambda: browser_session.run_steps(
                    list(args.get("steps") or []),
                    stop_on_error=bool(args.get("stop_on_error", True)),
                    flow_id=str(args.get("flow_id") or ""),
                    snapshot_version=args.get("snapshot_version"),
                    fixtures=args.get("fixtures") if isinstance(args.get("fixtures"), dict) else None,
                ),
                f"批量执行 {len(args.get('steps') or [])} 步",
                args,
            )

        @tool(
            "browser_handle_dialog",
            "预设下一次浏览器原生弹窗（alert/confirm/prompt）的处理方式（accept=true/false, prompt_text）。",
            {
                "type": "object",
                "properties": {
                    "accept": {"type": "boolean"},
                    "prompt_text": {"type": "string"},
                },
            },
        )
        async def t_handle_dialog(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            accept = bool(args.get("accept", True))
            prompt_text = str(args.get("prompt_text") or "")
            try:
                res_obj = await loop.run_in_executor(
                    pool,
                    lambda: browser_session.set_next_dialog_action(accept=accept, prompt_text=prompt_text),
                )
                return _text(res_obj if res_obj is not None else {"configured": True, "accept": accept, "prompt_text": prompt_text})
            except Exception as exc:  # noqa: BLE001
                return _text(f"设置弹窗处理失败：{exc}", is_error=True)

        @tool(
            "browser_upload",
            "向文件上传控件上传工作区内的测试文件（请先在当前工作目录构造测试文件，再传相对路径）。",
            {"type": "object", "properties": {"target": {"type": "string"}, "file_path": {"type": "string"}}, "required": ["target", "file_path"]},
        )
        async def t_upload(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            try:
                resolved = _resolve_workdir_file(ctx_state["workdir"], str(args["file_path"]))
            except ValueError:
                return _text(f"上传文件路径越界，仅允许上传工作区内构造的测试文件：{args['file_path']}", is_error=True)
            if not resolved.exists():
                return _text(f"工作区内未找到上传文件：{args['file_path']}", is_error=True)
            return await _call_browser(
                lambda: browser_session.upload_file(args["target"], str(resolved)),
                f"上传文件 {resolved.name}",
            )

        @tool(
            "browser_network_log",
            "检索本次浏览器会话捕获的 XHR/Fetch 请求与脱敏 JSON 响应明细（可按 URL 关键字过滤，支持审查 HTTP 200 业务异常码与敏感字段越权泄露）。",
            {
                "type": "object",
                "properties": {
                    "url_filter": {"type": "string"},
                    "include_body": {"type": "boolean"},
                    "limit": {"type": "integer"},
                },
            },
        )
        async def t_network_log(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            url_filter = str(args.get("url_filter") or "")
            include_body = bool(args.get("include_body", True))
            limit = int(args.get("limit") or 20)
            try:
                logs = await loop.run_in_executor(
                    pool,
                    lambda: browser_session.get_network_logs(url_filter=url_filter, include_body=include_body, limit=limit),
                )
                return _text({"count": len(logs), "logs": logs})
            except Exception as exc:  # noqa: BLE001
                return _text(f"读取网络日志失败：{exc}", is_error=True)

        @tool(
            "browser_press",
            "向当前焦点发送按键（如 Enter / Escape / Tab）。",
            {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
        )
        async def t_press(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            return await _call_browser(lambda: browser_session.press(args["key"]), f"按键 {args['key']}")

        @tool(
            "browser_scroll",
            "滚动当前页面（direction: down 或 up）。",
            {"type": "object", "properties": {"direction": {"type": "string", "enum": ["down", "up"]}}},
        )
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

            def _do_switch() -> dict[str, Any]:
                assert browser_session is not None
                with actor_session_lock(project_id, args["alias"]):
                    return browser_session.switch_actor(args["alias"], args.get("surface_code"), args.get("path", "/"))

            return await _call_browser(_do_switch, f"切换账号 {args['alias']}")

        @tool(
            "browser_open_second_tab",
            "在当前会话中打开副标签页（可用于双标签页陈旧状态并发测试：Tab 0 保留未保存表单/弹窗打开，在副标签页以同一账号或指定对端 actor 修改/删除/锁定/关闭底层数据，再切回 Tab 0 提交验证）。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "新标签页导航路径或同源 URL（默认空）"},
                    "actor": {"type": "string", "description": "可选：副标签页登录账号别名（留空或同当前账号则共享当前会话 Cookie）"},
                },
            },
        )
        async def t_open_second_tab(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            tab_path = str(args.get("path") or "")
            tab_actor = str(args.get("actor") or "")
            return await _call_browser(
                lambda: browser_session.open_second_tab(path=tab_path, actor=tab_actor),
                f"打开副标签页 ({tab_actor or '当前账号'}:{tab_path or '/'})",
            )

        @tool(
            "browser_switch_tab",
            "切换到指定索引的标签页（tab_index=0 为主标签页；切换时自动保持原标签页未保存表单/弹窗的陈旧 DOM 状态不刷新）。",
            {
                "type": "object",
                "properties": {
                    "tab_index": {"type": "integer", "description": "目标标签页索引（默认 0 切回主标签页）"},
                },
            },
        )
        async def t_switch_tab(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            raw_idx = args.get("tab_index", 0)
            tab_idx = int(0 if raw_idx is None else raw_idx)
            return await _call_browser(
                lambda: browser_session.switch_tab(tab_index=tab_idx),
                f"切换至标签页 #{tab_idx}",
            )

        @tool(
            "browser_close_tab",
            "关闭非主标签页的副标签页并自动切回主标签页 Tab 0（tab_index 默认 -1 关闭最新副标签页）。",
            {
                "type": "object",
                "properties": {
                    "tab_index": {"type": "integer", "description": "要关闭的副标签页索引（默认 -1）"},
                },
            },
        )
        async def t_close_tab(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            raw_idx = args.get("tab_index", -1)
            tab_idx = int(-1 if raw_idx is None else raw_idx)
            return await _call_browser(
                lambda: browser_session.close_tab(tab_index=tab_idx),
                f"关闭副标签页 ({tab_idx})",
            )

        @tool(
            "browser_check_responsive_layout",
            "临时切换至移动端视口（默认 390x844）检测当前页面是否存在横向滚动溢出、同排控件碰撞重叠或文字溢出遮挡，并在检测后无条件恢复原桌面视口。",
            {
                "type": "object",
                "properties": {
                    "width": {"type": "integer", "description": "检测视口宽度（像素），默认 390"},
                    "height": {"type": "integer", "description": "检测视口高度（像素），默认 844"},
                },
            },
        )
        async def t_check_responsive_layout(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            w = max(240, min(2560, int(args.get("width") or 390)))
            h = max(320, min(2560, int(args.get("height") or 844)))
            if hasattr(browser_session, "check_responsive_layout"):
                return await _call_browser(
                    lambda: browser_session.check_responsive_layout(width=w, height=h),
                    f"响应式布局检测 ({w}x{h})",
                )
            return await _call_browser(
                lambda: browser_session.snapshot(action="snapshot"),
                f"响应式布局快照 ({w}x{h})",
            )

        @tool(
            "run_tests",
            "当场在沙箱运行最小复现 pytest 脚本（传 file_path 或 source_code）以实证高价值缺陷或验证沉淀脚本。",
            {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "source_code": {"type": "string"},
                },
            },
        )
        async def t_run_tests(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            src = args.get("source_code")
            fname = "test_exploration_repro.py"
            if not src:
                rel = str(args.get("file_path") or "").strip()
                if not rel:
                    return _text("请提供 file_path 或 source_code", is_error=True)
                try:
                    fp = _resolve_workdir_file(ctx_state["workdir"], rel)
                except ValueError:
                    return _text(f"文件路径越界：{rel}", is_error=True)
                if not fp.exists():
                    return _text(f"未找到脚本文件：{rel}", is_error=True)
                src = fp.read_text(encoding="utf-8")
                fname = fp.name

            cur_actor = browser_session._current_actor or actor
            with tempfile.TemporaryDirectory(prefix="aqa-exp-test-") as tmp:
                tf = Path(tmp) / fname
                tf.write_text(src, encoding="utf-8")
                rec = await asyncio.to_thread(
                    _run_pytest_locked,
                    cfg,
                    extra_env,
                    project_id,
                    [tf],
                    "script_trial",
                    actor=cur_actor,
                    task_id=task_id,
                )
            ev_dir = _copy_run_evidence(project_id, rec.id, ctx_state["workdir"])
            exp_runs_by_hash[_src_hash(src)] = rec
            return _text(
                {
                    "run_id": rec.id,
                    "exit_code": rec.exit_code,
                    "summary": rec.summary,
                    "evidence_dir": str(ev_dir),
                    "report": format_run_for_agent(rec),
                }
            )

        @tool(
            "report_finding",
            "上报自主探索中确认发现的真实缺陷，自动挂载最新截图、http.jsonl 网络抓包证据以及控制台/业务错误日志。",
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
                    "step_numbers": {"type": "array", "items": {"type": "integer"}},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                    "repro_count": {"type": "integer"},
                    "repro_total": {"type": "integer"},
                },
                "required": ["title", "severity", "defect_type", "expected", "actual"],
            },
        )
        async def t_report_finding(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            ev: list[str] = []
            # 1. 关联步骤截图
            req_steps = set(args.get("step_numbers") or [])
            if req_steps:
                for st in browser_session.steps:
                    if st.step in req_steps and st.screenshot:
                        ev.append(f"exploration:{session_id}/{st.screenshot}")
            if browser_session.steps and browser_session.steps[-1].screenshot:
                latest_ref = f"exploration:{session_id}/{browser_session.steps[-1].screenshot}"
                if latest_ref not in ev:
                    ev.append(latest_ref)
            # 2. 全量 XHR 抓包 http.jsonl
            if (shot_dir / "http.jsonl").exists():
                ev.append(f"exploration:{session_id}/http.jsonl")
            # 3. 最近一步的控制台/HTTP/业务错误摘要
            if browser_session.steps:
                last_step = browser_session.steps[-1]
                for ce in (getattr(last_step, "console_errors", None) or [])[:5]:
                    ev.append(f"console: {str(ce)[:240]}")
                for fr in (getattr(last_step, "failed_requests", None) or [])[:5]:
                    ev.append(f"http_error: {json.dumps(fr, ensure_ascii=False)[:240]}")
                for be in (getattr(last_step, "business_errors", None) or [])[:5]:
                    ev.append(f"business_error: {json.dumps(be, ensure_ascii=False)[:240]}")
                for ua in (getattr(last_step, "ui_anomalies", None) or [])[:5]:
                    ev.append(f"ui_anomaly: {json.dumps(ua, ensure_ascii=False)[:240]}")
            for extra_ev in args.get("evidence") or []:
                s_ev = str(extra_ev).strip()
                if s_ev and s_ev not in ev:
                    ev.append(s_ev)

            # AQA-04: 不信任 LLM 自报 repro_count 用于自动转 open，记录为单次未验证观察，保持 pending_confirm 等待独立复现
            raw_llm_repro_c = max(1, int(args.get("repro_count") or 1))
            raw_llm_repro_t = max(raw_llm_repro_c, int(args.get("repro_total") or 1))
            repro_c = 1
            repro_t = 1
            finding_steps = args.get("steps") or [f"探索步骤 {len(browser_session.steps)}"]
            finding_title = str(args["title"]).strip()[:300]
            finding_sev = str(args["severity"]).strip().lower()
            finding_type = str(args["defect_type"]).strip()[:64]
            finding_expected = str(args["expected"])
            finding_actual = str(args["actual"])
            finding_rc = str(args.get("root_cause", ""))
            norm_title = re.sub(r"\s+", " ", finding_title.lower())
            # Include latest visited URL as anchor hint so UI/API route matches cross-stage
            anchor_evidence = list(ev)
            if browser_session.steps and getattr(browser_session.steps[-1], "url", ""):
                anchor_evidence.append(str(browser_session.steps[-1].url))
            anchors, bucket = _extract_defect_root_signature(
                finding_title,
                finding_type,
                finding_steps,
                finding_actual,
                finding_rc,
                anchor_evidence,
            )
            finding_dt = classify_diff_type(finding_type, finding_expected, finding_actual)
            finding_fp = compute_defect_fingerprint(
                anchors=anchors,
                bucket=bucket,
                diff_type=finding_dt,
                defect_type=finding_type,
                symptom_class=_classify_defect_symptom_class(finding_title, finding_type, finding_actual),
                title=finding_title,
                actual=finding_actual,
            )
            finding_meta = {
                "task_id": task_id,
                "workflow": "exploration",
                "model": alias,
                "session_id": session_id,
                "llm_reported_repro_count": raw_llm_repro_c,
                "llm_reported_repro_total": raw_llm_repro_t,
            }
            finding_att_id = f"exp:{session_id}:finding:{len(browser_session.steps)}:{len(defect_ids)}:{finding_fp[:16]}"
            merged_flag = False
            ev_count = len(ev)
            with session_scope() as db2:
                dup = _find_cross_stage_duplicate_defect(
                    db2,
                    project_id,
                    version_id,
                    anchors,
                    bucket,
                    norm_title,
                    incoming_source_kind="exploration",
                    incoming_defect_type=finding_type,
                    incoming_actual=finding_actual,
                )
                if dup is not None:
                    _merge_into_existing_defect(
                        dup,
                        severity=finding_sev,
                        defect_type=finding_type,
                        auto_confirm=False,
                        steps=finding_steps,
                        expected=finding_expected,
                        actual=finding_actual,
                        root_cause=finding_rc,
                        evidence=ev,
                        repro_count=0,
                        repro_total=0,
                        source_kind="exploration",
                        created_by=finding_meta,
                        requirement_id=req_id,
                        is_verified=False,
                    )
                    if not (dup.fingerprint or "").strip():
                        dup.fingerprint = finding_fp
                    record_defect_observation(
                        db2,
                        dup,
                        attempt_id=finding_att_id,
                        source_kind="exploration",
                        outcome="failed",
                        diff_type=finding_dt,
                        fingerprint=finding_fp,
                        is_independent_repro=False,
                        is_verified=False,
                        title=finding_title,
                        defect_type=finding_type,
                        steps=finding_steps,
                        expected=finding_expected,
                        actual=finding_actual,
                        root_cause=finding_rc,
                        evidence=ev,
                        merged_from_defect_id=f"src:exp:{finding_fp[:12]}"[:36],
                        created_by=finding_meta,
                    )
                    recompute_defect_repro(db2, dup, auto_confirm=False)
                    dcode = dup.code
                    ev_count = len(dup.evidence or [])
                    merged_flag = True
                    if dup.id not in defect_ids:
                        defect_ids.append(dup.id)
                else:
                    dcode = _next_code(db2, DefectRow, project_id, "DEF")
                    d = DefectRow(
                        code=dcode,
                        project_id=project_id,
                        version_id=version_id,
                        requirement_id=req_id,
                        title=finding_title,
                        severity=finding_sev,
                        defect_type=finding_type,
                        status="pending_confirm",
                        steps=finding_steps,
                        expected=finding_expected,
                        actual=finding_actual,
                        root_cause=finding_rc,
                        evidence=ev,
                        repro_count=repro_c,
                        repro_total=repro_t,
                        fingerprint=finding_fp,
                        related_defect_ids=[],
                        source_kind="exploration",
                        created_by=finding_meta,
                    )
                    db2.add(d)
                    db2.flush()
                    record_defect_observation(
                        db2,
                        d,
                        attempt_id=finding_att_id,
                        source_kind="exploration",
                        outcome="failed",
                        diff_type=finding_dt,
                        fingerprint=finding_fp,
                        is_independent_repro=False,
                        is_verified=False,
                        title=finding_title,
                        defect_type=finding_type,
                        steps=finding_steps,
                        expected=finding_expected,
                        actual=finding_actual,
                        root_cause=finding_rc,
                        evidence=ev,
                        created_by=finding_meta,
                    )
                    defect_ids.append(d.id)
                row = db2.get(ExplorationSessionRow, session_id)
                if row:
                    row.defect_ids = list(defect_ids)
            if merged_flag:
                emit_task_event(
                    task_id,
                    "finding",
                    f"探索复现并归并已有缺陷 {dcode} [{finding_sev}]: {finding_title}",
                    {"defect_code": dcode, "merged": True},
                )
                return _text({"defect_code": dcode, "status": "merged", "evidence_count": ev_count})
            emit_task_event(task_id, "finding", f"发现缺陷 {dcode} [{finding_sev}]: {finding_title}")
            return _text({"defect_code": dcode, "status": "recorded", "evidence_count": ev_count})

        @tool(
            "propose_test_case",
            "把本次探索走出的高价值业务路径沉淀为待审核测试用例草稿（支持附带 trace 溯源与可选 verified_script_code 自动化脚本）。",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "module": {"type": "string"},
                    "dimension": {"type": "string", "enum": ["functional", "ux", "unit", "security", "integration"]},
                    "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                    "kinds": {"type": "array", "items": {"type": "string"}},
                    "surfaces": {"type": "array", "items": {"type": "string"}},
                    "actor": {"type": "string"},
                    "setup_steps": {"type": "array", "items": {"type": "string"}},
                    "steps": {"type": "array", "items": {"type": "string"}},
                    "teardown_steps": {"type": "array", "items": {"type": "string"}},
                    "expectations": {"type": "array", "items": _EXPECTATION_ITEM_SCHEMA},
                    "rule_codes": {"type": "array", "items": {"type": "string"}},
                    "trace": _TRACE_SCHEMA,
                    "rationale": {"type": "string"},
                    "verified_script_code": {"type": "string", "description": "可选：经 run_tests 实证后的可重放 pytest 脚本代码"},
                },
                "required": ["title", "dimension", "priority", "steps", "expectations"],
            },
        )
        async def t_propose_case(args: dict[str, Any]) -> dict[str, Any]:
            assert browser_session is not None
            valid_db_tables: set[str] = ctx_state.get("valid_db_tables") or set()
            if args.get("trace"):
                t_errs = _validate_trace_if_needed(
                    args.get("trace"),
                    has_trace_key=True,
                    repo_paths=existing_repo_paths,
                    valid_db_tables=valid_db_tables,
                    require_when_provided=False,
                )
                if t_errs:
                    return _text({"accepted": False, "errors": t_errs}, is_error=True)

            if errors := check_errors(args, "case"):
                return _text({"accepted": False, "errors": errors}, is_error=True)
            script_code = (args.get("verified_script_code") or "").strip()
            actor_val = str(args.get("actor") or browser_session._current_actor or (actor or ""))
            kinds_val = args.get("kinds") or ["ui", "api"]
            surfaces_val = args.get("surfaces") or [browser_session.surface_code]
            r_ids = _resolve_rule_ids_from_codes(args.get("rule_codes"), rule_code_to_id)
            try:
                _, norm_prop_exps = _repair_case_expectations_in_memory(args.get("expectations"))
            except Exception:  # noqa: BLE001
                norm_prop_exps = args.get("expectations") or []

            with session_scope() as db2:
                code = _next_code(db2, TestCaseRow, project_id, f"TP-{project_code}")
                tc = TestCaseRow(
                    code=code,
                    project_id=project_id,
                    version_id=version_id,
                    requirement_id=req_id,
                    title=clip_str(args["title"], 300),
                    module=clip_str(args.get("module") or "自主探索沉淀", 128),
                    dimension=args["dimension"],
                    priority=args["priority"],
                    kinds=kinds_val,
                    surfaces=surfaces_val,
                    actor=clip_str(actor_val, 64),
                    actors=[actor_val] if actor_val else [],
                    setup_steps=args.get("setup_steps") or [f"以账号 {actor_val or '匿名'} 登录 {browser_session.surface_code}"],
                    steps=args["steps"],
                    teardown_steps=args.get("teardown_steps") or ["清理 [AQA-TEST] 临时数据"],
                    expectations=norm_prop_exps,
                    rule_ids=r_ids,
                    trace=args.get("trace") or {},
                    rationale=args.get("rationale", "AI 自主探索沉淀"),
                    status="in_review",
                    version=1,
                    regression_kind=regression_kind(kinds_val, norm_prop_exps, args["dimension"]),
                    created_by={"task_id": task_id, "workflow": "exploration", "model": alias, "session_id": session_id},
                )
                script_saved_ver: int | None = None
                script_status: str | None = None
                if script_code:
                    analysis = analyze_script(script_code, _case_to_test_point(tc))
                    if not analysis.ok:
                        return _text({"accepted": False, "errors": analysis.errors}, is_error=True)
                    prev_run = exp_runs_by_hash.get(_src_hash(script_code))
                    rt_ok = prev_run is not None and not verify_runtime_execution(_case_to_test_point(tc), prev_run)
                    script_status = "passed" if rt_ok else "unverified"
                    script_note = "探索实证通过并沉淀" if rt_ok else "探索阶段附带脚本草稿，待执行验证"
                    db2.add(tc)
                    db2.flush()
                    db2.add(
                        TestScriptRow(
                            test_case_id=tc.id,
                            test_case_version=tc.version,
                            expected_hash=effective_expected_hash(tc),
                            script_hash=compute_script_hash(script_code),
                            kind="regression_api" if tc.regression_kind == "api" else "executable",
                            version=1,
                            filename=f"test_{code.lower().replace('-', '_')}.py",
                            source_code=script_code,
                            assertions=[a.model_dump() for a in analysis.assertions],
                            verification_status=script_status,
                            verification_note=script_note,
                            change_reason="AI 自主探索实证沉淀",
                            created_by={"task_id": task_id, "model": alias, "session_id": session_id},
                        )
                    )
                    script_saved_ver = 1
                else:
                    db2.add(tc)
                    db2.flush()

                case_ids.append(tc.id)
                row = db2.get(ExplorationSessionRow, session_id)
                if row:
                    row.test_case_ids = list(case_ids)

            emit_task_event(task_id, "case_proposed", f"沉淀测试用例草稿 {code}: {args['title']}")
            return _text({"case_code": code, "script_version": script_saved_ver, "script_verification_status": script_status})

        persona_hint = _get_persona_prompt_text(persona, default_key="security_auditor")

        # 路由地图制导：提取尚未巡检的前端路由（优先隐藏/管理/高敏路由），直接驱动浏览器覆盖盲区
        route_guide_section = ""
        with contextlib.suppress(Exception):
            with session_scope() as db_rg:
                prior_pages = db_rg.scalars(
                    select(ExplorationSessionRow.pages_visited).where(
                        ExplorationSessionRow.project_id == project_id,
                        ExplorationSessionRow.version_id == version_id,
                    )
                ).all()
                visited = {_normalize_cov_path(str(u)) for pages in prior_pages for u in (pages or []) if u}
            # 当前版本的账本已在准备上下文时生成，只需扣除已实际访问的路由。
            ledger_file = ctx_state["workdir"] / ".aqa-context/code_map/coverage_ledger.json"
            ledger_rg = json.loads(await asyncio.to_thread(ledger_file.read_text, encoding="utf-8"))
            all_uncovered_fe = [
                route for route in ledger_rg["uncovered_frontend_routes"] if route["norm_path"] not in visited
            ]
            clean_start_for_filter = start_path.strip().removeprefix("/#").removeprefix("#").rstrip("/")
            if clean_start_for_filter and clean_start_for_filter != "/":
                area_prefix = "/" + clean_start_for_filter.lstrip("/").split("/")[0].lower()
                scoped_fe = [
                    r for r in all_uncovered_fe
                    if str(r.get("path") or "").lower().removeprefix("/#").startswith(area_prefix)
                ]
                uncovered_fe = scoped_fe[:12]
            else:
                uncovered_fe = all_uncovered_fe[:15]
            if uncovered_fe:
                route_lines = [
                    f"- {'[高优/隐藏]' if r.get('high_priority') else '[未访问]'} `{r['path']}`（组件：{r.get('component') or r.get('file') or '-'}）"
                    for r in uncovered_fe
                ]
                route_guide_section = (
                    "\n## 源码前端路由地图制导清单（优先使用 `browser_goto` 巡检本域未访问/隐藏路由）\n"
                    "以下路由提取自项目前端源码且尚未充分巡检（`browser_goto` 会自动适配 `/#/` Hash 路由）；"
                    "请聚焦本次探索章程范围内的路由深入交互：1) 表单写入 → 保存 → 刷新逐字段回读验证；"
                    "2) 页面 `ui_anomalies`（破图、空按钮、`undefined` 占位符、排版重叠）与 XHR 敏感字段/5xx 报错；"
                    "3) 列表筛选/排序状态保持与无害边界输入（空值、0、负数、`[AQA-TEST]`）：\n"
                    + "\n".join(route_lines)
                    + "\n"
                )

        prompt = f"""# AI 深度灰盒自主探索任务
标题：{title}
探索章程：{charter}
{persona_hint}
最大步数预算：{max_steps} 步（当前已在第 1 步）
{route_guide_section}
## 复盘记录
- 点击、输入、选择、悬停和批量操作时，填写 purpose（业务依据）和 expected（可观察结果），各一句话，不记录账号或输入原文。
- 用返回的页面和接口证据核对预期。总结中按「步骤号 / 预期 / 实际 / 结论」列出已验证路径、未验证项和阻断原因。没有报错不足以证明通过。
## 探索执行纪律与上下文速览（`.aqa-context/`）
- **交互优先铁律**：严禁把轮数浪费在翻阅 `.aqa-context/repos/` 后端源码文件上（前期阶段已完成源码静态审计）；如需速览路由/规则/账号画像，仅花 1 轮查阅 `.aqa-context/code_map/frontend_routes.md` 或 `.aqa-context/db/<db>/account_data_map.md`，将 **75%+ 步数预算投入真实浏览器交互**（`browser_click` / `browser_fill` / `browser_select` / `browser_upload` / `browser_press`），且严禁退回首页 `/` 泛泛观光！
- 浏览器工具已全面升级：每次快照附带 `som_screenshot`（带 `[idx]` 编号框的视觉标注图 `step-NNN-som.jpg`）、`aria_snapshot`（无障碍语义树）与 `ui_anomalies` / `[DOM/A11y/Layout Sentinel]`（破图、空按钮、卡死 loading、脏占位符、无障碍缺失、React/Vue hydration 告警、网络请求失败）；支持 `browser_open_second_tab` / `browser_switch_tab` / `browser_close_tab`（双标签页陈旧 DOM 并发状态冲突攻击）、`browser_check_responsive_layout`（一键执行 `390x844` 移动端溢出与同排控件重叠检测并自动恢复视口）、`browser_click_xy`（Canvas/图标坐标点击兜底）、`browser_select`、`browser_hover`、`browser_handle_dialog`、`browser_upload`、`browser_network_log`（审查 HTTP 200 `business_errors` 与敏感字段越权泄露），以及 `mcp__aqa__scan_cross_actor_auth`（随时发起只读跨账号差分越权扫描，探索结束后平台也会自动复扫一次）；截图保存在 `{shot_dir}`，可随时调 `mcp__aqa__inspect_image` 结合原型图与 `som_screenshot` 视觉走查；
- 发现高价值缺陷时，可当场调用 `probe_api` 或写最小复现脚本调 `run_tests` 实证，随后立即 `report_finding` 并用 `propose_test_case`（附 `trace` 与可选 `verified_script_code`）沉淀回归用例。

## 初始页面快照（第 1 步）
```json
{json.dumps(init_snap, ensure_ascii=False, indent=2)}
```
"""
        task = AgentTask(
            workflow="exploration",
            project=cfg,
            model=alias,
            task_id=task_id,
            prompt=prompt,
            label=f"自主探索智能体 ({persona})",
            system_append=_compose_workflow_system_append(
                "你是资深全栈灰盒探索式测试与用户体验/安全审计专家，遵循 exploration 技能，将 75%+ 步数投入真实浏览器交互，结合 [DOM/A11y/Layout Sentinel]、browser_check_responsive_layout 与 XHR 日志狩猎真实缺陷。",
                preferred_attr="EXPLORATION_SYSTEM",
            ),
            builtin_tools=ALL_BUILTIN_TOOLS,
            mcp_tools=[
                *base_tools,
                t_snapshot,
                t_goto,
                t_click,
                t_click_xy,
                t_fill,
                t_select,
                t_hover,
                t_run_steps,
                t_handle_dialog,
                t_upload,
                t_network_log,
                t_press,
                t_scroll,
                t_back,
                t_switch,
                t_open_second_tab,
                t_switch_tab,
                t_close_tab,
                t_check_responsive_layout,
                t_run_tests,
                t_report_finding,
                t_propose_case,
            ],
            skills=["exploration"],
            max_turns=max(settings.max_turns_exploration, max_steps * 3),
            extra_read_roots=extra_read_roots,
            context_manifest=manifest,
            on_event=lambda k, m, d: emit_task_event(task_id, k, m, d),
        )
        emit_task_event(task_id, "agent_running", f"模型 {alias} 开始深度灰盒自主探索…")
        res = await _agent_runner.run_agent(task, settings)

        _sync_progress()

        # Tier-1 DOM 硬缺陷零漏报自动落库（防止 LLM 步数耗尽时遗失 step_logs / passive_observer 已确认的硬异常）
        sentinel_fallback_ids = _auto_persist_hard_sentinel_defects(
            browser_session=browser_session,
            task_id=task_id,
            session_id=session_id,
            project_id=project_id,
            version_id=version_id,
            req_id=req_id,
            alias=alias,
            auto_confirm=auto_confirm,
            shot_dir=shot_dir,
            start_path=start_path,
            include_a11y_audit=effective_include_a11y,
            defect_ids=defect_ids,
            max_per_session=12,
        )

        # 零配置跨账号差分越权自动扫描（复用本次探索采集的 http.jsonl）
        exp_http_log = shot_dir / "http.jsonl"
        replay_created: list[tuple[str, str]] = []
        if exp_http_log.exists():
            replay_created = await _auto_record_auth_replay_defects(
                task_id=task_id,
                project_id=project_id,
                version_id=version_id,
                cfg=cfg,
                http_log_paths=[exp_http_log],
                auto_confirm=auto_confirm,
                source_meta={"task_id": task_id, "workflow": "exploration", "model": alias, "session_id": session_id},
                requirement_id=req_id,
            )
            for did, _dcode in replay_created:
                if did not in defect_ids:
                    defect_ids.append(did)

        # 仅有初始一步且没有产物时，耗尽轮次不足以说明完成过有效探索。
        partial_ok = res.status == "max_turns" and (len(browser_session.steps) > 1 or bool(defect_ids) or bool(case_ids))
        final_status = "completed" if (res.status == "completed" or partial_ok) else "failed"
        err_text = "" if partial_ok else "; ".join(res.errors)
        with session_scope() as db2:
            row = db2.get(ExplorationSessionRow, session_id, with_for_update=True)
            if row and row.status == "running":
                row.status = final_status
                row.model = alias
                row.defect_ids = list(defect_ids)
                row.summary = res.result_text[:4000] or f"共执行 {len(browser_session.steps)} 步，访问 {len(browser_session.visited_urls)} 个页面。"
                row.error = err_text
                row.finished_at = datetime.now(UTC)
        result = {
            "session_id": session_id,
            "steps": len(browser_session.steps),
            "pages": len(browser_session.visited_urls),
            "defects": len(defect_ids),
            "sentinel_fallback_defects": len(sentinel_fallback_ids),
            "auth_replay_defects": len(replay_created),
            "proposed_cases": len(case_ids),
            "spec_conflicts": spec_conflicts,
            "agent_telemetry": _build_agent_telemetry([("自主探索", res)], ["exploration"], context_manifest=ctx_state["manifest"]),
        }
    except Exception as exc:  # noqa: BLE001
        with session_scope() as db2:
            row = db2.get(ExplorationSessionRow, session_id, with_for_update=True)
            if row and row.status == "running":
                row.status = "failed"
                row.error = f"{type(exc).__name__}: {exc}"
                row.finished_at = datetime.now(UTC)
        final_status = "failed"
        result = {"session_id": session_id}
        err_text = f"{type(exc).__name__}: {exc}"
    finally:
        if browser_session is not None:
            def _close_browser() -> None:
                assert browser_session is not None
                try:
                    browser_session.close(keep_video=True)
                except TypeError:
                    browser_session.close()

            with contextlib.suppress(Exception):
                await loop.run_in_executor(pool, _close_browser)
            ameta = getattr(browser_session, "artifacts_meta", None)
            if isinstance(ameta, dict):
                with contextlib.suppress(Exception), session_scope() as db_am:
                    row_am = db_am.get(ExplorationSessionRow, session_id)
                    if row_am:
                        row_am.artifacts_meta = {**ameta, **({"sandbox_task_id": owner} if owner else {})}
        pool.shutdown(wait=False)

    # Playwright 关闭上下文后才完成 WebM 封装。先保存索引，再发 done，避免首屏漏掉录像。
    _finish_task(task_id, final_status, result, error=err_text)

