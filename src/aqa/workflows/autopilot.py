"""一键项目全自动 AI 测试流水线（`full_auto` / Autopilot 7 阶段主控与功能域规划）。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import socket
import tempfile
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aqa.config import ProjectConfig, load_models
from aqa.context import ProjectContextHub
from aqa.context.code_map_collector import collect_repo_code_map
from aqa.db.session import session_scope
from aqa.db.tables import (
    AgentTaskRow,
    AppSurfaceRow,
    BusinessRuleRow,
    DefectRow,
    ExplorationSessionRow,
    KnowledgeDocRow,
    ProjectAccountRow,
    ProjectRow,
    ReportTemplateRow,
    RequirementRow,
    RunManifestItemRow,
    RunManifestRow,
    SurfaceContractRow,
    TestCaseRow,
    TestReportRow,
    TestRunRow,
    TestScriptRow,
    VersionRow,
)
from aqa.db.utils import (
    collect_project_repos,
)
from aqa.exploration import PERSONA_PROMPTS
from aqa.quality_gates import (
    compute_expected_hash,
    compute_script_hash,
    create_run_manifest,
    effective_expected_hash,
    finalize_manifest,
    refresh_manifest_summary,
    register_manifest_item,
    resolve_scope_requirements,
    scope_completion,
    select_executable_scripts,
)
from aqa.reports import render_version_report
from aqa.runtime.auth import AuthManager
from aqa.workflows import design as _wf_design
from aqa.workflows import execution as _wf_execution
from aqa.workflows import exploration as _wf_exploration
from aqa.workflows import review as _wf_review
from aqa.workflows import rules as _wf_rules
from aqa.workflows import scripting as _wf_scripting
from aqa.workflows.defects import (
    _DEFECT_SOURCE_FILE_EXTS,
    _DEFECT_STATIC_ASSET_EXTS,
    _RE_DEFECT_HEX24_SEG,
    _RE_DEFECT_PARAM_SEG,
    _RE_DEFECT_UUID_SEG,
)
from aqa.workflows.exploration import _get_persona_prompt_text
from aqa.workflows.runtime_bridge import (
    _SUPPRESSED_STDOUT_TASK_IDS,
    _build_web_ui_e2e_design_mandate,
    _case_to_test_point,
    _collect_active_web_ui_surfaces,
    _finish_task,
    _load_project_coverage_ledger,
    _set_task_model,
    db_to_project_config,
    emit_task_event,
    event_bus,
    expectation_hash,
)

_AUTOPILOT_STAGE_DEFS: list[tuple[str, str]] = [
    ("context_warmup", "原生上下文与代码/库表图谱预热"),
    ("rule_extraction", "业务规则与多端契约提炼"),
    ("case_design", "五维用例生成与红蓝对抗补漏"),
    ("case_review_and_lock", "全版本综合评审修订与自动锁定"),
    ("script_generation", "自动化脚本生成与双跑幂等验证"),
    ("test_execution", "沙箱测试执行与失败根因自愈诊断"),
    ("exploration_and_report", "多人设灰盒自主探索与版本测试报告"),
]

_AUTOPILOT_STAGE_STATUS_CN: dict[str, str] = {
    "pending": "等待中",
    "running": "进行中",
    "completed": "已完成",
    "skipped": "已跳过",
    "warning": "有告警",
    "failed": "失败",
}

_AUTOPILOT_PERSONA_TITLES: dict[str, str] = {
    "security_auditor": "权限越权与敏感数据灰盒探索",
    "ux_inspector": "全站菜单交互与控制台报错巡检",
    "boundary_breaker": "表单边界与异常输入破坏探索",
    "flow_walker": "核心业务主流程与数据对账巡检",
    "cross_surface": "多端协同状态同步自主探索",
}

_AUTOPILOT_DEFAULT_PROMPT = (
    "基于项目已录入的代码库、系统入口、数据库画像与测试账号，"
    "全面设计覆盖核心业务流、权限越权、参数边界、数据对账与跨端协同的测试用例"
)


_PRIVILEGED_AREA_TOKEN_RE = re.compile(
    r"(?:^|[/._\-\s])("
    r"admin|administration|administrator|settings?|management|manage|manager|dashboards?|"
    r"reports?|reporting|analytics|accounting|organizations?|orgs?|configs?|configuration|"
    r"system|sys|audit|backoffice|console|staff|permissions?|roles?|rbac|billing|ops"
    r")(?:$|[/._\-\s])",
    re.IGNORECASE,
)
_PRIVILEGED_AREA_CN_KEYWORDS = (
    "后台",
    "管理",
    "设置",
    "配置",
    "报表",
    "统计",
    "看板",
    "仪表盘",
    "组织",
    "权限",
    "角色",
    "审计",
    "运维",
)
_NEGATED_ADMIN_RE = re.compile(
    r"(?:non[-_\s]?admin\w*|not\s+an?\s+admin\w*|without\s+admin\w*|unprivileged|非管理员|非超管|无管理权限|普通用户|普通成员)",
    re.IGNORECASE,
)
_EXCLUDED_UI_ROUTE_EXACT = {
    "",
    "*",
    "**",
    "/login",
    "/signin",
    "/sign-in",
    "/sign_in",
    "/logon",
    "/logout",
    "/signout",
    "/sign-out",
    "/sign_out",
    "/user/login",
    "/user/logout",
    "/users/login",
    "/users/logout",
    "/auth/login",
    "/auth/logout",
    "/account/login",
    "/account/logout",
    "/sso/login",
    "/sso/logout",
    "/callback",
    "/auth/callback",
    "/oauth/callback",
    "/oauth/authorize",
    "/401",
    "/403",
    "/404",
    "/500",
    "/error",
    "/not-found",
    "/health",
    "/healthz",
    "/ready",
    "/readyz",
    "/ping",
    "/metrics",
    "/favicon.ico",
    "/robots.txt",
}
_EXCLUDED_UI_ROUTE_PREFIXES = (
    "/api/",
    "/rest/",
    "/graphql",
    "/v1/",
    "/v2/",
    "/v3/",
    "/swagger",
    "/openapi",
    "/socket.io",
    "/static/",
    "/assets/",
    "/public/",
    "/dist/",
    "/build/",
    "/vendor/",
    "/node_modules/",
    "/fonts/",
    "/css/",
    "/js/",
    "/img/",
    "/images/",
    "/logs/",
    "/users/",
    "/home/",
    "/var/",
    "/tmp/",
    "/etc/",
    "/usr/",
    "/opt/",
)
_EXCLUDED_UI_ROUTE_EXTS = (
    *_DEFECT_STATIC_ASSET_EXTS,
    *_DEFECT_SOURCE_FILE_EXTS,
    ".json",
    ".yaml",
    ".yml",
    ".xml",
    ".md",
    ".html",
    ".htm",
    ".scss",
    ".less",
    ".sql",
    ".sh",
)
_GENERIC_DOC_SECTION_TITLES = {
    "overview",
    "introduction",
    "summary",
    "architecture",
    "setup",
    "installation",
    "dependencies",
    "environment",
    "changelog",
    "license",
    "readme",
    "table of contents",
    "endpoints",
    "routes",
    "概览",
    "简介",
    "概述",
    "目录",
    "技术栈",
    "环境配置",
    "部署",
    "依赖",
    "代码库扫描",
}
_GENERIC_RULE_MODULES = {"", "未分类", "核心业务", "其他", "general", "default", "common"}


def _acc_field(acc: Any, key: str, default: Any = "") -> Any:
    if isinstance(acc, dict):
        return acc.get(key, default)
    return getattr(acc, key, default)


def _is_privileged_area(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    if _PRIVILEGED_AREA_TOKEN_RE.search(s):
        return True
    low = s.lower()
    return any(kw in low for kw in _PRIVILEGED_AREA_CN_KEYWORDS)


def _account_privilege_rank(acc: Any) -> int:
    """账号权限等级打分：4=OWNER/SUPER/ROOT，3=ADMIN，2=MANAGER/STAFF，1=STANDARD_USER，0=GUEST/VIEWER。"""
    alias = str(_acc_field(acc, "alias", "") or "").strip().lower()
    role = str(_acc_field(acc, "role", "") or "").strip().lower()
    desc_raw = str(_acc_field(acc, "description", "") or "").strip().lower()
    desc = _NEGATED_ADMIN_RE.sub(" ", desc_raw)
    attrs = _acc_field(acc, "attributes", None) or {}
    attr_blob = json.dumps(attrs, ensure_ascii=False).lower() if isinstance(attrs, dict) and attrs else ""
    attr_clean = _NEGATED_ADMIN_RE.sub(" ", attr_blob)

    primary_blob = f"{role} {alias}"
    full_blob = f"{role} {alias} {desc} {attr_clean}"

    owner_tokens = ("owner", "superadmin", "super_admin", "super-admin", "sysadmin", "root", "超管", "超级管理员", "拥有者")
    admin_tokens = ("admin", "administrator", "管理员")
    manager_tokens = ("manager", "maintainer", "leader", "lead", "supervisor", "auditor", "moderator", "operator", "主管", "经理", "运维", "负责人")
    guest_tokens = ("guest", "viewer", "readonly", "read_only", "read-only", "anonymous", "anon", "访客", "只读")

    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", primary_blob) if t.isascii() else (t in primary_blob) for t in owner_tokens):
        return 4
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", primary_blob) if t.isascii() else (t in primary_blob) for t in admin_tokens):
        return 3
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", full_blob) if t.isascii() else (t in full_blob) for t in owner_tokens):
        return 4
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", full_blob) if t.isascii() else (t in full_blob) for t in admin_tokens):
        return 3
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", full_blob) if t.isascii() else (t in full_blob) for t in guest_tokens):
        return 0
    if any(re.search(rf"(?:^|[^a-z]){re.escape(t)}(?:$|[^a-z])", full_blob) if t.isascii() else (t in full_blob) for t in manager_tokens):
        return 2
    return 1


def _pick_autopilot_actor(
    accounts: list[Any],
    persona: str,
    *,
    area_hint: str = "",
    healthy_actors: set[str] | None = None,
) -> str:
    """按功能域权限需求与探索人设智能匹配测试账号：管理/设置/报表/组织域优先绑定 ADMIN/OWNER，越权/客户流优先绑定标准用户。"""
    if not accounts:
        return ""
    pool = [
        a for a in accounts
        if str(_acc_field(a, "alias", "") or "").strip() in healthy_actors
    ] if healthy_actors else []
    if not pool:
        pool = [a for a in accounts if str(_acc_field(a, "alias", "") or "").strip()]
    if not pool:
        return ""

    ranks = [_account_privilege_rank(a) for a in pool]

    if _is_privileged_area(area_hint):
        best_idx = max(range(len(pool)), key=lambda i: (ranks[i], -i))
        return str(_acc_field(pool[best_idx], "alias", ""))

    if persona in ("flow_walker", "boundary_breaker", "security_auditor"):
        for target_rank in (1, 2, 0):
            for i, acc in enumerate(pool):
                if ranks[i] == target_rank:
                    return str(_acc_field(acc, "alias", ""))
        return str(_acc_field(pool[0], "alias", ""))

    best_idx = max(range(len(pool)), key=lambda i: (ranks[i], -i))
    return str(_acc_field(pool[best_idx], "alias", ""))


_RE_ROUTE_ULID_SEG = re.compile(r"^(?=.*[0-9])[0-9a-hjkmnp-tv-z]{26}$", re.IGNORECASE)
_CHECKOUT_CART_AREA_RE = re.compile(
    r"(?:checkout|cart|basket|payment|billing|order[-_]?confirm|结算|购物车|收银|下单)",
    re.IGNORECASE,
)


def _is_route_template_param_seg(seg: str) -> bool:
    """判断路由段是否为尚未实例化的动态模板占位符（如 :id、{owner}、<int:id>、[slug]、*）。"""
    s = (seg or "").strip()
    if not s:
        return False
    return bool(
        s.startswith((":", "{", "<", "[", "*"))
        or s.endswith(("}", ">", "]"))
    )


def _is_route_param_seg(seg: str) -> bool:
    s = (seg or "").strip()
    if not s:
        return True
    return bool(
        _is_route_template_param_seg(s)
        or _RE_DEFECT_PARAM_SEG.match(s)
        or _RE_DEFECT_UUID_SEG.match(s)
        or _RE_DEFECT_HEX24_SEG.match(s)
        or _RE_ROUTE_ULID_SEG.match(s)
    )


def _clean_ui_route_candidate(raw: str, *, strict_lowercase: bool = False) -> tuple[str, bool] | None:
    """清洗并校验候选前端页面路由，返回 (标准化无#斜杠路径, 原始是否带/#/)；保留根路径 /，剔除登录/登出/静态资源/纯API/散文噪声。"""
    raw_str = str(raw or "").strip()
    if not raw_str or re.search(r"[\)\]\}]\s*/", raw_str):
        return None
    s = raw_str.strip("\"'`()[]<>，。；：")
    if not s or s.startswith("(component:"):
        return None
    had_hash = False
    if s.startswith(("http://", "https://")):
        parsed = urlsplit(s)
        if parsed.fragment and (parsed.fragment.startswith("/") or parsed.fragment.startswith("!/")):
            frag = parsed.fragment.lstrip("!").split("?", 1)[0]
            s = "/#" + (frag if frag.startswith("/") else "/" + frag)
            had_hash = True
        else:
            s = parsed.path or "/"
    s = s.split("?", 1)[0].strip()
    if s in ("/#", "/#/", "#", "#/"):
        return "/", True
    if s.startswith("/#/"):
        had_hash = True
        s = "/" + s[3:]
    elif s.startswith("#/"):
        had_hash = True
        s = "/" + s[2:]
    elif "/#/" in s:
        had_hash = True
        s = "/" + s.split("/#/", 1)[1]
    if not s.startswith("/"):
        return None
    s = re.sub(r"/+", "/", s)
    if s != "/":
        s = s.rstrip("/") or "/"
    if s == "/":
        return "/", had_hash
    low = s.lower()
    if low in _EXCLUDED_UI_ROUTE_EXACT:
        return None
    if any(low == pref.rstrip("/") or low.startswith(pref) for pref in _EXCLUDED_UI_ROUTE_PREFIXES):
        return None
    if any(low.endswith(ext) for ext in _EXCLUDED_UI_ROUTE_EXTS):
        return None
    last_seg = low.rsplit("/", 1)[-1]
    if last_seg in ("login", "signin", "sign-in", "logout", "signout", "sign-out"):
        return None
    segs = [seg for seg in s.strip("/").split("/") if seg]
    for seg in segs:
        if _is_route_template_param_seg(seg):
            continue
        if seg == "-" and len(segs) >= 2:
            continue
        if strict_lowercase:
            if not re.match(r"^[a-z0-9][a-z0-9._~-]*$", seg):
                return None
        elif not re.match(r"^[A-Za-z0-9][A-Za-z0-9._~-]*$", seg):
            return None
    if len(segs) == 1 and re.match(r"^[A-Z][a-z]+$", segs[0]):
        return None
    non_param_segs = [seg for seg in segs if seg != "-" and not _is_route_param_seg(seg)]
    if not non_param_segs:
        return None
    return s, had_hash


def _detect_uses_hash_routing(
    cfg_exp: ProjectConfig | None,
    accounts: list[Any] | None,
    code_map: Any,
    knowledge_docs: list[Any] | None,
    options: dict[str, Any] | None,
) -> bool:
    opts = options or {}
    if isinstance(opts.get("use_hash_routing"), bool):
        return bool(opts["use_hash_routing"])
    if isinstance(opts.get("login_url"), str) and ("/#/" in opts["login_url"] or "#/" in opts["login_url"]):
        return True

    def _dict_has_hash_url(obj: Any) -> bool:
        if isinstance(obj, str):
            return "/#/" in obj or obj.strip().startswith("#/")
        if isinstance(obj, dict):
            return any(_dict_has_hash_url(v) for v in obj.values())
        if isinstance(obj, list):
            return any(_dict_has_hash_url(v) for v in obj)
        return False

    if cfg_exp is not None:
        for u in (cfg_exp.environment.base_urls or {}).values():
            if "/#/" in str(u) or str(u).rstrip().endswith("/#"):
                return True
        if _dict_has_hash_url(cfg_exp.auth.options):
            return True
        for st in cfg_exp.auth.ui_login_steps or []:
            if "/#/" in str(st.target or "") or str(st.target or "").strip().startswith("#/"):
                return True
        for acc in cfg_exp.accounts or []:
            if _dict_has_hash_url(acc.auth_override):
                return True

    for acc in accounts or []:
        if _dict_has_hash_url(_acc_field(acc, "auth_override", None)):
            return True

    fe_routes: list[Any] = []
    if isinstance(code_map, dict):
        if code_map.get("use_hash") is True:
            return True
        fe_routes = list(code_map.get("frontend_routes") or code_map.get("routes") or [])
    elif isinstance(code_map, list):
        fe_routes = list(code_map)

    for r in fe_routes:
        rp = str(r.get("path") if isinstance(r, dict) else r or "").strip()
        if "/#/" in rp or rp.startswith("#/"):
            return True

    hash_route_hits = 0
    for doc in knowledge_docs or []:
        md = str(_acc_field(doc, "content_md", "") or _acc_field(doc, "content", "") or "")
        if re.search(r"(?:https?://[^\s)\"']+)?/#/[a-zA-Z0-9_\-]{2,}", md):
            hash_route_hits += 1
            if hash_route_hits >= 1:
                return True
    return False


def _format_exploration_start_path(clean_route: str, *, uses_hash: bool) -> str:
    """将标准化具体路由转换为可直接导航的 start_path（保留已实例化种子 ID，剥离未解析动态模板段，自动适配 /#/ Hash 路由）。"""
    raw = str(clean_route or "/").strip()
    if raw.startswith("/#/"):
        raw = "/" + raw[3:]
    elif raw.startswith("#/"):
        raw = "/" + raw[2:]
    segs = [seg for seg in raw.strip("/").split("/") if seg]
    concrete_segs: list[str] = []
    for seg in segs:
        if _is_route_template_param_seg(seg):
            break
        concrete_segs.append(seg)
    if not concrete_segs:
        return "/#/" if uses_hash else "/"
    concrete_path = "/" + "/".join(concrete_segs)
    return f"/#{concrete_path}" if uses_hash else concrete_path


def _area_key_for_ui_route(
    clean_route: str,
    *,
    split_containers: set[str] | None = None,
    split_entity_prefixes: set[str] | None = None,
) -> str:
    raw_segs = [seg for seg in clean_route.strip("/").split("/") if seg]
    if not raw_segs:
        return "root"
    # Smart Entity Sub-Tab Splitting: when >=3 UI routes share a 2-segment entity prefix /{seg0}/{seg1}/{seg2...}
    # (e.g. /{owner}/{repo}/{issues,pulls,wiki,releases,milestones,labels,settings,commits}), shard by 3rd-segment tab!
    if split_entity_prefixes and len(raw_segs) >= 2:
        prefix2 = f"{raw_segs[0].lower()}/{raw_segs[1].lower()}"
        if prefix2 in split_entity_prefixes:
            if len(raw_segs) >= 3 and not _is_route_param_seg(raw_segs[2]):
                return f"{prefix2}/{raw_segs[2].lower()}"
            return prefix2

    segs = [seg for seg in raw_segs if not _is_route_param_seg(seg)]
    if not segs:
        return "root"
    if len(segs) >= 2 and segs[0].lower() in ("-", "app", "web", "h5", "portal", "pages", "views", "front", "client", "ui"):
        segs = segs[1:]
    first = segs[0].lower()
    if len(segs) >= 2:
        second = segs[1].lower()
        if first in ("user", "users", "account", "my", "member") and second in (
            "settings",
            "security",
            "profile",
            "notifications",
            "keys",
            "tokens",
            "billing",
            "addresses",
            "orders",
            "wallet",
            "applications",
        ):
            return f"{first}/{second}"
        if split_containers and first in split_containers:
            return f"{first}/{second}"
    return first


def _humanize_area_name(area_key: str, labels: list[str]) -> str:
    for lbl in labels:
        cleaned = str(lbl or "").strip()
        if cleaned and len(cleaned) <= 48 and not cleaned.startswith("/"):
            return cleaned
    if area_key == "root":
        return "首页 (Home)"
    pretty = area_key.replace("/", " · ").replace("-", " ").replace("_", " ").strip()
    return pretty.title() if pretty.isascii() else (pretty or "核心功能域")


def _is_web_surface_reachable(base_url: str, *, timeout_s: float = 0.75) -> bool:
    u = str(base_url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    parsed = urlsplit(u)
    host = (parsed.hostname or "").strip()
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _try_crawl_live_ui_routes(
    cfg_exp: ProjectConfig | None,
    surface_code: str,
    actor: str | None = None,
) -> list[dict[str, Any]]:
    """在被测 Web 入口可达时调用 aqa.exploration.discover_live_ui_routes 抓取真实种子路由与实体子标签。"""
    if cfg_exp is None or not surface_code:
        return []
    try:
        from aqa.exploration import discover_live_ui_routes  # type: ignore[attr-defined]
    except ImportError:
        return []
    base_url = str((cfg_exp.environment.base_urls or {}).get(surface_code) or "").strip()
    is_patched = (
        getattr(discover_live_ui_routes, "__module__", "") != "aqa.exploration"
        or hasattr(discover_live_ui_routes, "assert_called")
    )
    if not is_patched and (os.environ.get("PYTEST_CURRENT_TEST") or not _is_web_surface_reachable(base_url)):
        return []
    try:
        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False
        if in_running_loop:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="aqa-live-crawl") as ex:
                raw_res = ex.submit(discover_live_ui_routes, cfg_exp, surface_code, actor=actor).result(timeout=25)
        else:
            raw_res = discover_live_ui_routes(cfg_exp, surface_code, actor=actor)
        return [item for item in (raw_res or []) if isinstance(item, dict)]
    except Exception:  # noqa: BLE001
        return []


def _resolve_frontend_template_route(
    cpath: str,
    *,
    live_concrete_paths: list[str],
) -> str | None:
    """将前端路由定义中的 :id / {id} 替换为实测爬虫发现的种子 ID 或 '1'；无法解析的非 ID 参数路径直接丢弃防 404。"""
    if cpath == "/":
        return "/"
    segs = [seg for seg in cpath.strip("/").split("/") if seg]
    if not segs:
        return "/"
    if not any(_is_route_template_param_seg(seg) for seg in segs):
        return cpath

    live_seg_lists = [
        [seg for seg in lp.strip("/").split("/") if seg]
        for lp in live_concrete_paths
        if lp != "/" and not any(_is_route_template_param_seg(s) for s in lp.strip("/").split("/") if s)
    ]

    # 1. 同长度或更长实测种子路由精确结构匹配（例如 /product/:id -> /product/01H9XYZ）
    for lp_segs in live_seg_lists:
        if len(lp_segs) < len(segs):
            continue
        if all(
            _is_route_template_param_seg(segs[idx]) or lp_segs[idx].lower() == segs[idx].lower()
            for idx in range(len(segs))
        ):
            return "/" + "/".join(lp_segs[: len(segs)])

    # 2. 实测实体前缀继承（例如 live 抓取到 /alice/webapp，将 /:owner/:repo/settings 解析为 /alice/webapp/settings）
    resolved = list(segs)
    for lp_segs in live_seg_lists:
        if 2 <= len(lp_segs) < len(resolved) and all(
            _is_route_template_param_seg(resolved[idx]) or lp_segs[idx].lower() == resolved[idx].lower()
            for idx in range(len(lp_segs))
        ):
            resolved[: len(lp_segs)] = lp_segs
            break

    # 3. 剩余 :id / {id} / *Id 数值型标识占位符回退替换为 '1'，其余未知字符串占位符（如 :owner / :slug）丢弃
    for idx, seg in enumerate(resolved):
        if not _is_route_template_param_seg(seg):
            continue
        pname = re.sub(r"^[:{<\[]+|[}>\]]+$", "", seg).split(":", 1)[-1].strip().lower()
        if pname == "id" or pname.endswith(("id", "_id", "num", "no")):
            resolved[idx] = "1"
        else:
            return None
    return "/" + "/".join(resolved)


def _discover_functional_areas(
    *,
    code_map: Any,
    knowledge_docs: list[Any] | None,
    rules: list[Any] | None,
    uses_hash: bool,
    live_routes: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """从实测种子爬虫路由、前端路由定义 (frontend_routes) 与知识库显式 UI 入口提取功能域分片：
    - 始终保留首页 `/`（或 `/#/`）作为独立一级功能域；
    - 当 >=3 个路由共享二段实体前缀 `/{seg0}/{seg1}/{seg2...}` 时按第 3 段子标签切分；
    - 严禁从 BusinessRule 散文或后端 trace.api_endpoints 提取 Web UI 路径（杜绝 `(423)/Tag`、`(4)/Empty` 与 `/api` 404 污染）。
    """
    parsed_routes: list[dict[str, Any]] = []
    seen_clean_paths: set[str] = set()
    live_concrete_paths: list[str] = []

    # (i) Live crawled UI routes (highest fidelity concrete seeded paths)
    for lr in live_routes or []:
        raw_lp = str(lr.get("path") if isinstance(lr, dict) else lr or "").strip()
        if not raw_lp:
            continue
        cleaned_lr = _clean_ui_route_candidate(raw_lp)
        if cleaned_lr is None:
            continue
        cpath, _ = cleaned_lr
        if cpath not in live_concrete_paths:
            live_concrete_paths.append(cpath)
        if cpath in seen_clean_paths:
            continue
        seen_clean_paths.add(cpath)
        lbl = str(lr.get("label") or "").strip() if isinstance(lr, dict) else ""
        parent_ent = str(lr.get("parent_entity") or "").strip() if isinstance(lr, dict) else ""
        scope_bits = [f"实体种子 {parent_ent}"] if parent_ent else []
        parsed_routes.append(
            {
                "clean_path": cpath,
                "label": lbl if len(lbl) <= 48 else "",
                "scope_bits": scope_bits,
                "source": "live_crawl",
            }
        )

    # (ii) code_map frontend_routes ONLY (never backend_apis!)
    fe_routes_raw: list[dict[str, Any]] = []
    if isinstance(code_map, dict):
        for item in code_map.get("frontend_routes") or code_map.get("routes") or []:
            if isinstance(item, dict):
                fe_routes_raw.append(item)
            elif isinstance(item, str):
                fe_routes_raw.append({"path": item})
    elif isinstance(code_map, list):
        for item in code_map:
            if isinstance(item, dict):
                fe_routes_raw.append(item)
            elif isinstance(item, str):
                fe_routes_raw.append({"path": item})

    # Reconcile lazy-loaded feature-module child routes against parent directory mount points (e.g. Angular loadChildren)
    lazy_mounts: list[tuple[str, str]] = []
    all_fe_files = [str(r.get("file") or "").replace("\\", "/").strip() for r in fe_routes_raw if r.get("file")]
    bare_mount_indices_to_skip: set[int] = set()
    for idx_r, r in enumerate(fe_routes_raw):
        r_file = str(r.get("file") or "").replace("\\", "/").strip()
        r_comp = str(r.get("component") or "").strip()
        r_path_clean = _clean_ui_route_candidate(str(r.get("path") or ""))
        if not r_file or r_path_clean is None or r_path_clean[0] == "/":
            continue
        if not r_comp or r_comp.startswith(("./", "../")):
            mount_path = r_path_clean[0]
            mount_tail = mount_path.strip("/").split("/")[-1]
            parent_dir = str(Path(r_file).parent).replace("\\", "/").rstrip("/")
            sub_dir_prefix = f"{parent_dir}/{mount_tail}/" if parent_dir and parent_dir != "." else f"{mount_tail}/"
            if any(ff != r_file and ff.startswith(sub_dir_prefix) for ff in all_fe_files):
                lazy_mounts.append((sub_dir_prefix, mount_path))
                if not r_comp:
                    bare_mount_indices_to_skip.add(idx_r)
    lazy_mounts.sort(key=lambda pair: len(pair[0]), reverse=True)

    for idx_r, r in enumerate(fe_routes_raw):
        if idx_r in bare_mount_indices_to_skip:
            continue
        raw_fe_path = r.get("path")
        if raw_fe_path == "" and str(r.get("component") or "").strip():
            raw_fe_path = "/"
        r_file = str(r.get("file") or "").replace("\\", "/").strip()
        if r_file and lazy_mounts and isinstance(raw_fe_path, str):
            for sub_dir_prefix, mount_path in lazy_mounts:
                if r_file.startswith(sub_dir_prefix):
                    child_p = raw_fe_path.strip()
                    if child_p in ("", "/"):
                        raw_fe_path = mount_path
                    elif not (child_p == mount_path or child_p.startswith(mount_path + "/")):
                        raw_fe_path = f"{mount_path}/{child_p.lstrip('/')}"
                    break
        cleaned = _clean_ui_route_candidate(str(raw_fe_path or ""))
        if cleaned is None:
            continue
        resolved_cpath = _resolve_frontend_template_route(
            cleaned[0],
            live_concrete_paths=live_concrete_paths,
        )
        if resolved_cpath is None or resolved_cpath in seen_clean_paths:
            continue
        seen_clean_paths.add(resolved_cpath)
        lbl = str(r.get("title") or r.get("label") or r.get("name") or "").strip()
        comp = str(r.get("component") or "").strip()
        scope_bits = []
        if comp:
            scope_bits.append(f"组件 {Path(comp).name}")
        perms = [str(p) for p in (r.get("meta_permissions") or []) + (r.get("button_permissions") or []) if p]
        if perms:
            scope_bits.append("权限 " + ",".join(perms[:3]))
        apis = [str(a) for a in (r.get("api_calls") or []) if a]
        if apis:
            scope_bits.append("关联接口 " + ",".join(apis[:3]))
        parsed_routes.append(
            {
                "clean_path": resolved_cpath,
                "label": lbl,
                "scope_bits": scope_bits,
                "source": "code_map",
            }
        )

    # (iii) KnowledgeDocRow explicit code-fenced / bullet entryPoints / hash URLs (strict lowercase/kebab/hash, no HTTP API verbs)
    doc_route_pattern = re.compile(
        r"(?:`((?:/#)?/(?:[a-z0-9_\-./:{}]+)?)\s*`"
        r"|(?:^|[\s;；，,])(?:entry[_-]?points?|(?:ui[\s_-]?)?routes?|url|路径|页面路径|入口路径|入口|前端路由|页面入口)\s*[:：]\s*[`'\"]?((?:/#)?/[a-z0-9_\-./:{}]*)"
        r"|(?:^|\s)[-*+]\s+[`'\"]?((?:/#/[a-z0-9_\-./:{}]*))"
        r"|https?://[^\s)\"'`]+((?:/#/[a-z0-9_\-./:{}]*)))",
        re.IGNORECASE,
    )
    http_method_prefix_re = re.compile(r"\b(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+[`'\"]?(?:/#)?/", re.IGNORECASE)
    doc_sections_without_route: list[tuple[str, str]] = []
    for doc in knowledge_docs or []:
        doc_cat = str(_acc_field(doc, "category", "") or "").strip().lower()
        doc_title = str(_acc_field(doc, "title", "") or "").strip()
        md = str(_acc_field(doc, "content_md", "") or _acc_field(doc, "content", "") or "")
        if not md.strip():
            continue
        cur_heading = doc_title if doc_cat != "code_scan" else ""
        section_found_route = False
        section_summary_lines: list[str] = []

        def _flush_doc_section(heading: str, had_r: bool, lines_buf: list[str], cat_val: str = doc_cat) -> None:
            h_clean = re.sub(r"^[#\d.\s、\-]+", "", (heading or "").strip()).strip()
            if (
                not had_r
                and cat_val != "code_scan"
                and h_clean
                and h_clean.lower() not in _GENERIC_DOC_SECTION_TITLES
                and len(h_clean) <= 48
                and lines_buf
            ):
                doc_sections_without_route.append((h_clean, "；".join(lines_buf[:2])[:140]))

        for line in md.splitlines():
            sline = line.strip()
            hm = re.match(r"^#{1,3}\s+(.+)$", sline)
            if hm:
                _flush_doc_section(cur_heading, section_found_route, section_summary_lines)
                cur_heading = hm.group(1).strip()
                section_found_route = False
                section_summary_lines = []
            if not http_method_prefix_re.search(sline):
                for rm in doc_route_pattern.finditer(sline):
                    cand_raw = (rm.group(1) or rm.group(2) or rm.group(3) or rm.group(4) or "").strip()
                    cleaned = _clean_ui_route_candidate(cand_raw, strict_lowercase=True)
                    if cleaned is None:
                        continue
                    resolved_doc_path = _resolve_frontend_template_route(
                        cleaned[0],
                        live_concrete_paths=live_concrete_paths,
                    )
                    if resolved_doc_path is None:
                        continue
                    section_found_route = True
                    h_clean = re.sub(r"\s*\([^)]*\)\s*$", "", re.sub(r"^[#\d.\s、\-]+", "", cur_heading)).strip()
                    if h_clean.lower() in _GENERIC_DOC_SECTION_TITLES:
                        h_clean = ""
                    if resolved_doc_path not in seen_clean_paths:
                        seen_clean_paths.add(resolved_doc_path)
                        parsed_routes.append(
                            {
                                "clean_path": resolved_doc_path,
                                "label": h_clean,
                                "scope_bits": [h_clean] if h_clean else [],
                                "source": "knowledge_doc",
                            }
                        )
            if sline and not hm and len(section_summary_lines) < 3 and not sline.startswith(("```", "| ---", "---")):
                section_summary_lines.append(re.sub(r"^[-*+]\s+", "", sline)[:80])
        _flush_doc_section(cur_heading, section_found_route, section_summary_lines)

    # 检测二段业务实体子标签前缀（如 /{owner}/{repo}/{issues,pulls,wiki,...}）与顶层容器前缀（如 /admin/*、/system/*）
    container_candidates = {"admin", "administration", "account", "system", "sys", "manage", "management", "settings", "dashboard", "workspace", "console", "explore"}
    non_entity_roots = container_candidates | {"-", "user", "users", "org", "orgs", "notifications", "auth", "app", "web", "h5", "portal", "pages", "views", "front", "client", "ui"}
    entity_prefix_subtabs: dict[str, set[str]] = defaultdict(set)
    top_sub_counts: dict[str, set[str]] = defaultdict(set)
    distinct_top_keys: set[str] = set()
    for pr in parsed_routes:
        full_segs = [seg.lower() for seg in pr["clean_path"].strip("/").split("/") if seg]
        if len(full_segs) >= 3 and full_segs[0] not in non_entity_roots and not _is_route_param_seg(full_segs[2]):
            entity_prefix_subtabs[f"{full_segs[0]}/{full_segs[1]}"].add(full_segs[2])
        raw_segs = [seg for seg in pr["clean_path"].strip("/").split("/") if seg and not _is_route_param_seg(seg)]
        if len(raw_segs) >= 2 and raw_segs[0].lower() in ("-", "app", "web", "h5", "portal", "pages", "views", "front", "client", "ui"):
            raw_segs = raw_segs[1:]
        if raw_segs:
            t0 = raw_segs[0].lower()
            distinct_top_keys.add(t0)
            if len(raw_segs) >= 2:
                top_sub_counts[t0].add(raw_segs[1].lower())

    split_entity_prefixes: set[str] = {p2 for p2, tabs in entity_prefix_subtabs.items() if len(tabs) >= 3}
    split_containers: set[str] = set()
    for t0, subs in top_sub_counts.items():
        if len(subs) >= 3 and (t0 in container_candidates or len(distinct_top_keys) <= 2):
            split_containers.add(t0)

    areas_by_key: dict[str, dict[str, Any]] = {}
    for pr in parsed_routes:
        cpath = pr["clean_path"]
        akey = _area_key_for_ui_route(
            cpath,
            split_containers=split_containers,
            split_entity_prefixes=split_entity_prefixes,
        )
        bucket = areas_by_key.setdefault(
            akey,
            {
                "area_key": akey,
                "labels": [],
                "raw_routes": [],
                "key_scope": [],
            },
        )
        if pr["label"] and pr["label"] not in bucket["labels"]:
            bucket["labels"].append(pr["label"])
        if cpath not in bucket["raw_routes"]:
            bucket["raw_routes"].append(cpath)
        for sb in pr["scope_bits"]:
            if sb and sb not in bucket["key_scope"]:
                bucket["key_scope"].append(sb)

    has_routed_areas = bool(areas_by_key)

    # 仅将业务规则的模块说明挂载到已发现的 UI 功能域上（严禁扫描规则正文散文或挂载后端 trace.api_endpoints！）
    for r in rules or []:
        mod = str(_acc_field(r, "module", "") or "").strip()
        r_title = str(_acc_field(r, "title", "") or "").strip()
        r_surface = str(_acc_field(r, "surface_code", "") or "").strip().lower()
        if not mod or mod.lower() in _GENERIC_RULE_MODULES:
            continue
        mod_low = mod.lower()
        matched_key: str | None = None
        for ex_k, ex_b in areas_by_key.items():
            lbl_blob = " ".join(ex_b["labels"]).lower()
            if mod_low == ex_k or mod_low in ex_k or ex_k in mod_low or (lbl_blob and mod_low in lbl_blob):
                matched_key = ex_k
                break
        if matched_key is not None:
            bucket = areas_by_key[matched_key]
            if mod not in bucket["labels"]:
                bucket["labels"].append(mod)
            if r_title and f"规则：{r_title[:60]}" not in bucket["key_scope"]:
                bucket["key_scope"].append(f"规则：{r_title[:60]}")
        elif not has_routed_areas and r_surface != "api":
            mod_slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "_", mod_low).strip("_") or "module"
            akey = f"module:{mod_slug}"
            bucket = areas_by_key.setdefault(
                akey,
                {"area_key": akey, "labels": [mod], "raw_routes": [], "key_scope": []},
            )
            if r_title and f"规则：{r_title[:60]}" not in bucket["key_scope"]:
                bucket["key_scope"].append(f"规则：{r_title[:60]}")

    # 仅在完全无任何已知前端路由时才用无路由文档章节兜底，避免凭空产生重复 `/` start_path
    if not has_routed_areas:
        for sec_title, sec_desc in doc_sections_without_route:
            sec_low = sec_title.lower()
            sec_slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "_", sec_low).strip("_")
            if sec_slug and f"doc:{sec_slug}" not in areas_by_key:
                areas_by_key[f"doc:{sec_slug}"] = {
                    "area_key": f"doc:{sec_slug}",
                    "labels": [sec_title],
                    "raw_routes": [],
                    "key_scope": [sec_desc] if sec_desc else [],
                }

    areas_out: list[dict[str, Any]] = []
    for akey, b in areas_by_key.items():
        raw_routes: list[str] = list(b["raw_routes"])
        non_id_candidates = [
            rt for rt in raw_routes
            if rt == "/" or not any(_is_route_param_seg(seg) for seg in rt.strip("/").split("/") if seg)
        ]
        def _route_placeholder_penalty(rt: str) -> int:
            for s in rt.strip("/").split("/"):
                sl = s.lower()
                if sl in ("undefined", "null", "nan"):
                    return 1
                if ".." in sl:
                    parts = sl.split("..." if "..." in sl else "..")
                    if len(parts) == 2 and parts[0] == parts[1]:
                        return 1
            return 0

        if non_id_candidates:
            non_id_candidates.sort(
                key=lambda rt: (
                    _route_placeholder_penalty(rt),
                    0 if rt == "/" else rt.count("/"),
                    len(rt),
                    rt,
                )
            )
            primary_raw = non_id_candidates[0]
        elif raw_routes:
            raw_routes_sorted = sorted(raw_routes, key=lambda rt: (rt.count("/"), len(rt), rt))
            primary_raw = raw_routes_sorted[0]
        else:
            primary_raw = "/"

        entry_route = _format_exploration_start_path(primary_raw, uses_hash=uses_hash)
        formatted_siblings: list[str] = []
        for rt in raw_routes:
            disp = _format_exploration_start_path(rt, uses_hash=uses_hash)
            if disp not in formatted_siblings:
                formatted_siblings.append(disp)

        area_name = _humanize_area_name(akey.removeprefix("module:").removeprefix("doc:"), b["labels"])
        priv_blob = f"{akey} {area_name} {' '.join(raw_routes[:5])} {' '.join(b['key_scope'][:4])}"
        requires_priv = False if akey == "root" else _is_privileged_area(priv_blob)
        has_concrete_entry = bool(raw_routes)
        areas_out.append(
            {
                "area_key": akey,
                "area_name": area_name,
                "entry_route": entry_route,
                "sibling_routes": formatted_siblings[:10],
                "key_scope": list(b["key_scope"])[:8],
                "requires_privileged": requires_priv,
                "has_concrete_entry": has_concrete_entry,
                "route_count": len(raw_routes),
            }
        )

    # 排序：确保首页 root 与各独立子系统（如第 3 段 issues/pulls/wiki 等首次出现）优先排在多实体同质重复标签之前
    def _is_split_entity_tab_key(ak: str) -> bool:
        parts = ak.split("/")
        return len(parts) == 3 and f"{parts[0]}/{parts[1]}" in split_entity_prefixes

    areas_out.sort(
        key=lambda a: (
            0 if a["has_concrete_entry"] else 1,
            0 if a["area_key"] == "root" else 1,
            1 if a["area_key"] == "auth" else 0,
            0 if a["area_key"] in split_containers else 1,
            -(a["route_count"] * 2 + len(a["key_scope"]) + (6 if _is_split_entity_tab_key(a["area_key"]) else 0)),
            0 if _is_split_entity_tab_key(a["area_key"]) else 1,
            a["area_key"],
        )
    )
    seen_subsystem_kinds: set[str] = set()
    container_first_pass_counts: dict[str, int] = {}
    container_first_pass_cap = (
        0
        if len(distinct_top_keys) <= 2
        else (1 if split_entity_prefixes else 2)
    )
    first_pass: list[dict[str, Any]] = []
    secondary_pass: list[dict[str, Any]] = []
    for item in areas_out:
        ak = item["area_key"]
        ak_parts = ak.split("/")
        is_entity_tab = _is_split_entity_tab_key(ak)
        sub_sig = (
            f"subsystem:{ak_parts[2]}"
            if is_entity_tab
            else (f"subsystem:{ak}" if (split_entity_prefixes and len(ak_parts) == 1) else ak)
        )
        c_family = ak_parts[0] if (not is_entity_tab and ak_parts[0] in split_containers) else ""
        over_container_cap = bool(
            c_family
            and container_first_pass_cap > 0
            and container_first_pass_counts.get(c_family, 0) >= container_first_pass_cap
        )
        if sub_sig not in seen_subsystem_kinds and not over_container_cap:
            seen_subsystem_kinds.add(sub_sig)
            if c_family:
                container_first_pass_counts[c_family] = container_first_pass_counts.get(c_family, 0) + 1
            first_pass.append(item)
        else:
            secondary_pass.append(item)
    ordered_areas = [*first_pass, *secondary_pass]

    # 严格确保不同功能域不产出重复 entry_route（若存在未占用的 sibling_route 则自动晋升，否则折叠入已有同入口功能域）
    deduped_areas: list[dict[str, Any]] = []
    by_entry: dict[str, dict[str, Any]] = {}
    for item in ordered_areas:
        er = item["entry_route"]
        if er not in by_entry:
            by_entry[er] = item
            deduped_areas.append(item)
            continue
        alt = next((sib for sib in item["sibling_routes"] if sib not in by_entry), None)
        if alt is not None:
            item["entry_route"] = alt
            by_entry[alt] = item
            deduped_areas.append(item)
        else:
            existing_area = by_entry[er]
            for sib in item["sibling_routes"]:
                if sib not in existing_area["sibling_routes"] and len(existing_area["sibling_routes"]) < 12:
                    existing_area["sibling_routes"].append(sib)
            for ks in item["key_scope"]:
                if ks not in existing_area["key_scope"] and len(existing_area["key_scope"]) < 10:
                    existing_area["key_scope"].append(ks)

    return deduped_areas


def _plan_exploration_missions(
    project_id: str,
    cfg_exp: ProjectConfig | None,
    accounts: list[Any],
    personas: list[str],
    options: dict[str, Any] | None = None,
    code_map: Any = None,
    knowledge_docs: list[Any] | None = None,
    rules: list[Any] | None = None,
    *,
    surface_code: str = "web",
    healthy_actors: set[str] | None = None,
    live_routes: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """规划互不重叠的灰盒浏览器探索任务：
    - 兼容已有 exploration_personas 配置；
    - 当开启 enable_area_exploration（默认 True）且被测 Web 入口可达时自动抓取实测种子路由；
    - 当项目存在 >=3 个独立功能域时按功能域分片，保留首页 `/`，按第 3 段子标签切分多标签业务实体，并严格保证 start_path 互不重复。
    """
    opts = dict(options or {})
    active_personas = [str(p).strip() for p in (personas or []) if str(p).strip()]
    if not active_personas:
        return []

    enable_area = bool(opts.get("enable_area_exploration", True))
    deep_mode = bool(opts.get("deep_mode", False))
    default_max_sess = 12 if deep_mode else 10
    raw_max_sess = int(opts.get("exploration_max_sessions") or default_max_sess)
    if deep_mode:
        raw_max_sess = max(12, raw_max_sess)
    max_sessions = max(1, min(30, raw_max_sess))

    resolved_live_routes = list(live_routes) if live_routes is not None else []
    if live_routes is None and enable_area and cfg_exp is not None:
        seed_actor = _pick_autopilot_actor(accounts, "flow_walker", healthy_actors=healthy_actors) or None
        resolved_live_routes = _try_crawl_live_ui_routes(cfg_exp, surface_code, actor=seed_actor)

    uses_hash = _detect_uses_hash_routing(cfg_exp, accounts, code_map, knowledge_docs, opts)
    if not uses_hash and any(
        (isinstance(r, dict) and (bool(r.get("is_hash")) or "/#/" in str(r.get("path") or "")))
        or (isinstance(r, str) and "/#/" in r)
        for r in resolved_live_routes
    ):
        uses_hash = True

    areas = _discover_functional_areas(
        code_map=code_map,
        knowledge_docs=knowledge_docs,
        rules=rules,
        uses_hash=uses_hash,
        live_routes=resolved_live_routes,
    )

    healthy_pool = [
        a for a in (accounts or [])
        if (not healthy_actors or str(_acc_field(a, "alias", "") or "").strip() in healthy_actors)
        and str(_acc_field(a, "alias", "") or "").strip()
    ]
    if not healthy_pool:
        healthy_pool = [a for a in (accounts or []) if str(_acc_field(a, "alias", "") or "").strip()]

    def _peer_accounts_hint(current_alias: str) -> tuple[list[str], str]:
        peers: list[str] = []
        peer_labels: list[str] = []
        for acc in healthy_pool:
            al = str(_acc_field(acc, "alias", "") or "").strip()
            rl = str(_acc_field(acc, "role", "") or "USER").strip()
            if al and al != current_alias and al not in peers:
                peers.append(al)
                peer_labels.append(f"{al}({rl})")
        if not peer_labels:
            return [], ""
        return peers, (
            f"可用协作/对端测试账号别名：{', '.join(peer_labels)}（可通过 `browser_switch_actor` 或 `probe_api` "
            f"执行跨用户水平/垂直越权验证及“账号 A 打开页面 -> 账号 B 变更状态/锁定/归档 -> 账号 A 提交”陈旧状态生命周期检查）。"
        )

    anti_drift_common = (
        "请将 75%+ 步数投入真实浏览器交互（点击、填表保存后刷新逐字段回读、筛选排序联动、弹窗与响应式/DOM 异常核验），"
        "严禁浪费轮数去读取后端代码仓源码文件！"
    )

    # 小型项目（<3 个功能域）或显式关闭分区探索：保持原有人设任务1:1向后兼容
    if not enable_area or len(areas) < 3:
        baseline_missions: list[dict[str, Any]] = []
        for persona in active_personas[:max_sessions]:
            actor_alias = _pick_autopilot_actor(
                accounts,
                persona,
                area_hint="",
                healthy_actors=healthy_actors,
            )
            peers, peer_note = _peer_accounts_hint(actor_alias)
            p_title = f"[全自动] {_AUTOPILOT_PERSONA_TITLES.get(persona, persona)}"
            p_charter = (
                f"全自动 AI 测试流水线自主探索（项目：{project_id}，人设：{persona}，端：{surface_code}，"
                f"账号：{actor_alias or '匿名'}）。{_get_persona_prompt_text(persona)} "
                f"{peer_note} {anti_drift_common}"
            ).strip()
            baseline_missions.append(
                {
                    "persona": persona,
                    "area_key": "",
                    "area_name": "",
                    "requires_privileged": False,
                    "surface_code": surface_code,
                    "actor": actor_alias,
                    "peer_actors": peers,
                    "start_path": "/",
                    "sibling_routes": [],
                    "title": p_title,
                    "charter": p_charter,
                }
            )
        return baseline_missions

    # 多功能域项目（>=3 个独立业务区）：构建互不重叠的 Area-Focused Missions（上限 max_sessions）
    target_sessions = min(max_sessions, max(len(active_personas), len(areas)))
    primary_areas = [dict(a, sibling_routes=list(a["sibling_routes"]), key_scope=list(a["key_scope"])) for a in areas[:target_sessions]]
    overflow_areas = areas[target_sessions:]

    # 将超出 max_sessions 的尾部功能域按权限属性折叠挂载到主功能域的兄弟路由中，确保 0 功能域遗漏
    for ov_idx, ov in enumerate(overflow_areas):
        compat_indices = [
            i for i, pa in enumerate(primary_areas) if pa["requires_privileged"] == ov["requires_privileged"]
        ] or list(range(len(primary_areas)))
        dest = primary_areas[compat_indices[ov_idx % len(compat_indices)]]
        for rt in ([ov["entry_route"], *ov["sibling_routes"]]):
            if rt and rt not in ("/", "/#/") and rt not in dest["sibling_routes"] and len(dest["sibling_routes"]) < 14:
                dest["sibling_routes"].append(rt)
        ov_tag = f"附带子域「{ov['area_name']}」({ov['entry_route']})"
        if ov_tag not in dest["key_scope"]:
            dest["key_scope"].append(ov_tag)

    # 智能分配人设到各功能域：保证所有请求的 active_personas 全部覆盖，同时管理/配置特权域优先分配非 security_auditor 人设以便绑定 ADMIN/OWNER 深挖后台功能
    assigned_personas: list[str] = [""] * len(primary_areas)
    unassigned = list(active_personas)

    # 1) 先把 security_auditor 优先绑定到非特权标准业务域（便于以普通账号身份做跨用户 BOLA / 陈旧状态对抗）
    if "security_auditor" in unassigned:
        std_idx = next((i for i, a in enumerate(primary_areas) if not a["requires_privileged"]), None)
        if std_idx is not None:
            assigned_personas[std_idx] = "security_auditor"
            unassigned.remove("security_auditor")

    # 2) 将其余请求人设优先分配给特权管理域，再分配给剩余标准业务域
    non_sec_unassigned = [p for p in unassigned if p != "security_auditor"]
    sec_unassigned = [p for p in unassigned if p == "security_auditor"]
    for i, area in enumerate(primary_areas):
        if not assigned_personas[i] and area["requires_privileged"] and non_sec_unassigned:
            assigned_personas[i] = non_sec_unassigned.pop(0)
    for i in range(len(primary_areas)):
        if assigned_personas[i]:
            continue
        if non_sec_unassigned:
            assigned_personas[i] = non_sec_unassigned.pop(0)
        elif sec_unassigned:
            assigned_personas[i] = sec_unassigned.pop(0)

    leftover_personas = [*non_sec_unassigned, *sec_unassigned]
    area_cycle_personas = [p for p in ("flow_walker", "boundary_breaker", "ux_inspector") if p in PERSONA_PROMPTS]
    cycle_cursor = 0
    for i in range(len(primary_areas)):
        if not assigned_personas[i]:
            assigned_personas[i] = area_cycle_personas[cycle_cursor % len(area_cycle_personas)]
            cycle_cursor += 1

    api_bridge_note = (
        "【灰盒漏斗绕障（API Bridge）】若多步业务漏斗的前置 UI 步骤存在阻断缺陷（例如表单校验/下拉框异常阻断提交导致无法测试后续文件附件上传，"
        "或前置异步接口异常阻断进入下一步），请先立即 `report_finding` 上报前置阻断缺陷，随后调用 `probe_api` 直接构造前置实体/状态作为 API Bridge，"
        "继续深入测试后续步骤（如 `.pdf`/`.jpg`/`.txt`/`0KB` 文件附件上传与结果页渲染），切勿因前置步骤受阻放弃下游漏斗！"
    )

    missions: list[dict[str, Any]] = []
    used_start_paths: set[str] = set()
    for i, area in enumerate(primary_areas):
        persona = assigned_personas[i]
        area_hint = (
            f"{area['area_key']} {area['area_name']} {area['entry_route']} {' '.join(area['sibling_routes'][:4])}"
            if area["requires_privileged"]
            else ""
        )
        # 在多分片模式下，非特权普通业务域即便是 ux_inspector 也优先使用标准用户（若有），将特权账号聚焦于特权管理域；无标准用户时自动优雅回退
        effective_persona_for_actor = (
            persona
            if area["requires_privileged"] or persona != "ux_inspector"
            else "flow_walker"
        )
        actor_alias = _pick_autopilot_actor(
            accounts,
            effective_persona_for_actor,
            area_hint=area_hint,
            healthy_actors=healthy_actors,
        )
        peers, peer_note = _peer_accounts_hint(actor_alias)
        start_path = area["entry_route"]
        if start_path in used_start_paths:
            alt_sp = next((r for r in area["sibling_routes"] if r not in used_start_paths), None)
            if alt_sp is not None:
                start_path = alt_sp
        used_start_paths.add(start_path)

        siblings = [r for r in area["sibling_routes"] if r != start_path][:8]
        siblings_txt = f"本功能域关联子路由/表单：{', '.join(f'`{r}`' for r in siblings)}。" if siblings else ""
        scope_txt = f"核心业务核查范围：{'；'.join(area['key_scope'][:5])}。" if area["key_scope"] else ""
        param_entry_note = (
            f"（若起始页为列表/导航入口，请先点击进入具体业务实体再深入 `{area['sibling_routes'][0]}` 子页面）"
            if start_path in ("/", "/#/") and area["sibling_routes"] and area["area_key"] != "root"
            else ""
        )
        is_checkout_or_cart = bool(
            _CHECKOUT_CART_AREA_RE.search(
                f"{area['area_key']} {area['area_name']} {start_path} {' '.join(area['sibling_routes'][:4])}"
            )
        )
        checkout_dual_funnel_note = (
            "【双轨结算漏斗必测（已登录 + 未登录匿名访客）】请同时验证：(1) 已登录用户完整结算链路（地址/账单/邮编/支付字段填互异值提交并回读校验）；"
            "(2) 未登录匿名访客视角先加购商品进入购物车 -> 进入结算向导第 2 步内联登录表单（logged-out guest cart -> checkout step-2 login form rendering）的渲染、无障碍/对比度与登录后状态衔接！ "
            if is_checkout_or_cart
            else ""
        )
        anti_root_drift_note = (
            "本会话专职覆盖首页导航、全局搜索、筛选排序组合、计数文案与卡片渲染质量，"
            if area["area_key"] == "root"
            else f"本会话仅负责深挖「{area['area_name']}」功能域及其子路由表单（表单写入→保存→刷新逐字段回读、筛选排序状态保持、DOM/排版/无障碍异常与只读库三角对账）：严禁退回首页 `/` 泛泛漫游观光（Do NOT drift back to generic `/` tourism），"
        )
        role_note = "高权限管理/配置域" if area["requires_privileged"] else "标准业务交互域"
        m_title = f"[全自动·分区探索 {i + 1}/{target_sessions}] {area['area_name']} ({start_path}) · {persona}"
        m_charter = (
            f"【功能域专属深度探索任务 {i + 1}/{target_sessions}】目标功能域：「{area['area_name']}」（标识：`{area['area_key']}`，"
            f"属性：{role_note}，端：`{surface_code}`，绑定账号：`{actor_alias or '匿名'}`，直达起始路由：`{start_path}`）{param_entry_note}。"
            f"{siblings_txt}{scope_txt}"
            f"{checkout_dual_funnel_note}{api_bridge_note} "
            f"{_get_persona_prompt_text(persona)} "
            f"{peer_note} "
            f"【分区专注与反空转铁律】{anti_root_drift_note}"
            f"严禁浪费轮数去读取 `.aqa-context/repos/` 后端代码仓源码文件（Do NOT waste turns reading backend repo files）！"
        ).strip()
        missions.append(
            {
                "persona": persona,
                "area_key": area["area_key"],
                "area_name": area["area_name"],
                "requires_privileged": bool(area["requires_privileged"]),
                "surface_code": surface_code,
                "actor": actor_alias,
                "peer_actors": peers,
                "start_path": start_path,
                "sibling_routes": list(area["sibling_routes"]),
                "title": m_title,
                "charter": m_charter,
            }
        )

    # 若请求人设多于发现的功能域数（如 3 个功能域、4 个人设且 target_sessions == 4），优先使用尚未作为 start_path 的子路由，仅在全部独立路由耗尽后才复用功能域入口
    for extra_p in leftover_personas:
        if len(missions) >= target_sessions:
            break
        anchor_area = next(
            (
                a
                for a in primary_areas
                if not a["requires_privileged"] and any(sib not in used_start_paths for sib in a["sibling_routes"])
            ),
            next((a for a in primary_areas if not a["requires_privileged"]), primary_areas[0]),
        )
        actor_alias = _pick_autopilot_actor(
            accounts,
            extra_p,
            area_hint=anchor_area["area_key"] if anchor_area["requires_privileged"] else "",
            healthy_actors=healthy_actors,
        )
        peers, peer_note = _peer_accounts_hint(actor_alias)
        unused_sib = next((sib for sib in anchor_area["sibling_routes"] if sib not in used_start_paths), None)
        start_path = unused_sib or anchor_area["entry_route"]
        used_start_paths.add(start_path)
        m_title = f"[全自动·分区探索 {len(missions) + 1}/{target_sessions}] {anchor_area['area_name']} · {_AUTOPILOT_PERSONA_TITLES.get(extra_p, extra_p)}"
        m_charter = (
            f"【跨角色深度对抗探索】聚焦功能域「{anchor_area['area_name']}」（起始路由：`{start_path}`，账号：`{actor_alias or '匿名'}`）。"
            f"{api_bridge_note} {_get_persona_prompt_text(extra_p)} {peer_note} {anti_drift_common} 严禁退回首页 `/` 泛泛观光！"
        ).strip()
        missions.append(
            {
                "persona": extra_p,
                "area_key": anchor_area["area_key"],
                "area_name": anchor_area["area_name"],
                "requires_privileged": bool(anchor_area["requires_privileged"]),
                "surface_code": surface_code,
                "actor": actor_alias,
                "peer_actors": peers,
                "start_path": start_path,
                "sibling_routes": list(anchor_area["sibling_routes"]),
                "title": m_title,
                "charter": m_charter,
            }
        )

    return missions


_AUTOPILOT_MILESTONE_EVENTS: set[str] = {
    "test_cases_saved",
    "cases_saved",
    "script_verified",
    "script_saved",
    "defect_created",
    "defect_updated",
    "finding",
    "step",
    "spec_conflict_reported",
    "progress",
}


def _query_live_asset_counts(db: Session, project_id: str, version_id: str) -> dict[str, int]:
    cases_cnt = int(
        db.scalar(
            select(func.count())
            .select_from(TestCaseRow)
            .where(
                TestCaseRow.project_id == project_id,
                TestCaseRow.version_id == version_id,
                TestCaseRow.status.notin_(("deprecated", "rejected")),
            )
        )
        or 0
    )
    scripts_cnt = int(
        db.scalar(
            select(func.count())
            .select_from(TestScriptRow)
            .join(TestCaseRow, TestScriptRow.test_case_id == TestCaseRow.id)
            .where(TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id)
        )
        or 0
    )
    defects_cnt = int(
        db.scalar(
            select(func.count())
            .select_from(DefectRow)
            .where(
                DefectRow.project_id == project_id,
                DefectRow.version_id == version_id,
                DefectRow.status != "rejected_fp",
            )
        )
        or 0
    )
    return {"cases": cases_cnt, "scripts": scripts_cnt, "defects": defects_cnt}


def _persist_live_progress(
    master_task_id: str,
    *,
    stage_index: int | None,
    stage_key: str,
    stage_label: str,
    latest_message: str,
    event_type: str,
    project_id: str | None = None,
    version_id: str | None = None,
) -> dict[str, Any]:
    updated_at = datetime.now(UTC).isoformat()
    counts: dict[str, int] = {"cases": 0, "scripts": 0, "defects": 0}
    with session_scope() as db:
        if project_id and version_id:
            counts = _query_live_asset_counts(db, project_id, version_id)
        live_progress: dict[str, Any] = {
            "stage_index": stage_index,
            "stage_key": stage_key,
            "label": stage_label,
            "latest_message": latest_message[:500],
            "event_type": event_type,
            "counts": counts,
            "updated_at": updated_at,
        }
        row = db.get(AgentTaskRow, master_task_id, with_for_update=True)
        if row and row.status in ("queued", "running"):
            cur = dict(row.result or {})
            cur["live_progress"] = live_progress
            row.result = cur
    return live_progress


def _format_stateful_flows_block(
    stateful_flows: list[dict[str, Any]],
    *,
    shard_module: str | None = None,
    shard_endpoints: list[dict[str, Any]] | None = None,
    include_all: bool = False,
) -> str:
    """将覆盖率账本中的 stateful_flows 压缩渲染为可供 Stage 3 分片/自主设计使用的长链路交易与对账蓝图。"""
    if not stateful_flows:
        return ""
    picked: list[dict[str, Any]] = []
    if include_all:
        picked = [f for f in stateful_flows if isinstance(f, dict)][:4]
    else:
        mk_low = (shard_module or "").strip().lower()
        shard_paths = {
            str(e.get("path") or "").strip().lower()
            for e in (shard_endpoints or [])
            if isinstance(e, dict) and e.get("path")
        }
        for fl in stateful_flows:
            if not isinstance(fl, dict):
                continue
            eps = fl.get("matched_endpoints") or fl.get("endpoints") or []
            ep_blob = " ".join(str(x).lower() for x in eps)
            meta_blob = f"{fl.get('id') or ''} {fl.get('name') or ''} {fl.get('title') or ''} {ep_blob}".lower()
            if (mk_low and mk_low in meta_blob) or any(p and p in ep_blob for p in shard_paths):
                picked.append(fl)
    if not picked:
        return ""

    lines = ["### 跨接口长链路交易与账实对账蓝图"]
    for fl in picked[:4]:
        fname = str(fl.get("title") or fl.get("name") or fl.get("id") or "核心交易链路").strip()
        fdesc = str(fl.get("description") or fl.get("summary") or "").strip()
        eps = [str(e).strip() for e in (fl.get("matched_endpoints") or fl.get("endpoints") or []) if str(e).strip()]
        invs = [str(iv).strip() for iv in (fl.get("invariants") or []) if str(iv).strip()]
        lines.append(f"- **{fname}**" + (f"：{fdesc}" if fdesc else ""))
        if eps:
            lines.append("  - 关联接口：" + "、".join(f"`{e}`" for e in eps[:12]))
        if invs:
            lines.append("  - 必检不变量与账实对账：" + "；".join(invs[:6]))
    return "\n".join(lines) + "\n"


async def _run_child_stage(
    master_task_id: str,
    stage_key: str,
    stage_label: str,
    child_task_id: str,
    coro: Any,
    *,
    stage_index: int | None = None,
    project_id: str | None = None,
    version_id: str | None = None,
) -> tuple[str, dict[str, Any], str]:
    """执行子阶段工作流协程，实时将子任务非 done 事件转发至主全自动任务，并同步里程碑进度至 live_progress。"""
    q = event_bus.subscribe(f"task:{child_task_id}")
    _SUPPRESSED_STDOUT_TASK_IDS.add(child_task_id)

    def _forward_event(ev: dict[str, Any]) -> None:
        ev_type = str(ev.get("type") or "")
        if not ev_type or ev_type == "done":
            return
        raw_data = ev.get("data")
        ev_msg = str(ev.get("message", "") or "")
        prefixed_msg = f"[{stage_label}] {ev_msg}"
        merged_data = {
            **(raw_data if isinstance(raw_data, dict) else {}),
            "autopilot_stage": stage_key,
            "child_task_id": child_task_id,
        }
        emit_task_event(
            master_task_id,
            ev_type,
            prefixed_msg,
            merged_data,
        )
        if ev_type in _AUTOPILOT_MILESTONE_EVENTS:
            live_prog = _persist_live_progress(
                master_task_id,
                stage_index=stage_index,
                stage_key=stage_key,
                stage_label=stage_label,
                latest_message=prefixed_msg,
                event_type=ev_type,
                project_id=project_id,
                version_id=version_id,
            )
            emit_task_event(
                master_task_id,
                "autopilot_progress",
                prefixed_msg,
                {
                    "autopilot_stage": stage_key,
                    "child_task_id": child_task_id,
                    "source_event": ev_type,
                    "live_progress": live_prog,
                },
            )

    async def _pump() -> None:
        while True:
            ev = await q.get()
            if ev.get("type") == "done":
                break
            _forward_event(ev)

    pump_task = asyncio.create_task(_pump())
    child_task = asyncio.create_task(coro)
    try:
        await child_task
    except asyncio.CancelledError:
        if not child_task.done():
            child_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await child_task
        with session_scope() as db:
            crow = db.get(AgentTaskRow, child_task_id)
            if crow and crow.status == "running":
                crow.status = "cancelled"
                crow.error = "主全自动流水线已取消"
                crow.finished_at = datetime.now(UTC)
        raise
    finally:
        pump_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pump_task
        while not q.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                _forward_event(q.get_nowait())
        event_bus.unsubscribe(f"task:{child_task_id}", q)
        _SUPPRESSED_STDOUT_TASK_IDS.discard(child_task_id)

    with session_scope() as db:
        crow = db.get(AgentTaskRow, child_task_id)
        if not crow:
            return "failed", {}, "子任务记录不存在"
        return crow.status, dict(crow.result or {}), crow.error or ""


def _aggregate_child_telemetry(child_task_ids: list[str], fallback_model: str = "") -> dict[str, Any]:
    """汇总全部子任务的智能体深度遥测指标（轮数、耗时、Token、费用、工具调用、守卫拦截、子智能体与最新上下文清单）。"""
    model_alias = ""
    upstream_model = ""
    provider = ""
    protocol = ""
    total_turns = 0
    duration_ms = 0
    duration_api_ms = 0
    in_tok = 0
    out_tok = 0
    cache_read = 0
    cache_create = 0
    total_tokens = 0
    cost_sum = 0.0
    has_cost = False
    tool_calls: dict[str, int] = {}
    guard_denials = 0
    skills: list[str] = []
    sub_agents: list[dict[str, Any]] = []
    final_summary = ""
    latest_manifest: dict[str, Any] | None = None

    if child_task_ids:
        with session_scope() as db:
            rows = db.scalars(select(AgentTaskRow).where(AgentTaskRow.id.in_(child_task_ids))).all()
            by_id = {r.id: r for r in rows}
            ordered = [by_id[cid] for cid in child_task_ids if cid in by_id]
            snapshots = [(r.workflow, r.model, dict(r.result or {})) for r in ordered]

        for _wf, c_model, res in snapshots:
            tel = res.get("agent_telemetry")
            if not isinstance(tel, dict) or not tel:
                if not model_alias and c_model:
                    model_alias = c_model
                continue
            if not model_alias and (tel.get("model_alias") or c_model):
                model_alias = str(tel.get("model_alias") or c_model)
            if not upstream_model and tel.get("upstream_model"):
                upstream_model = str(tel["upstream_model"])
            if not provider and tel.get("provider"):
                provider = str(tel["provider"])
            if not protocol and tel.get("protocol"):
                protocol = str(tel["protocol"])

            total_turns += int(tel.get("total_turns") or 0)
            duration_ms += int(tel.get("duration_ms") or 0)
            duration_api_ms += int(tel.get("duration_api_ms") or 0)
            c_in = int(tel.get("input_tokens") or 0)
            c_out = int(tel.get("output_tokens") or 0)
            c_cr = int(tel.get("cache_read_tokens") or 0)
            c_cc = int(tel.get("cache_creation_tokens") or 0)
            c_tot = int(tel.get("total_tokens") or 0) or (c_in + c_out + c_cr + c_cc)
            in_tok += c_in
            out_tok += c_out
            cache_read += c_cr
            cache_create += c_cc
            total_tokens += c_tot

            if tel.get("total_cost_usd") is not None:
                cost_sum += float(tel["total_cost_usd"])
                has_cost = True
            for tool_name, cnt in (tel.get("tool_calls") or {}).items():
                tool_calls[tool_name] = tool_calls.get(tool_name, 0) + int(cnt or 0)
            guard_denials += int(tel.get("guard_denials_count") or 0)
            for sk in tel.get("skills") or []:
                if sk and sk not in skills:
                    skills.append(str(sk))
            for sa in tel.get("sub_agents") or []:
                if isinstance(sa, dict):
                    sub_agents.append(sa)
            if tel.get("final_summary"):
                final_summary = str(tel["final_summary"])[:3000]
            if tel.get("context_manifest"):
                latest_manifest = tel["context_manifest"]

    return {
        "model_alias": model_alias or fallback_model,
        "upstream_model": upstream_model,
        "provider": provider,
        "protocol": protocol,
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
        "skills": skills,
        "final_summary": final_summary,
        "sub_agents": sub_agents,
        "context_manifest": latest_manifest,
    }


def _collect_autopilot_counts(project_id: str, version_id: str, exploration_session_ids: list[str]) -> dict[str, int]:
    with session_scope() as db:
        rules_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(BusinessRuleRow)
                .where(BusinessRuleRow.project_id == project_id, BusinessRuleRow.status == "active")
            )
            or 0
        )
        contracts_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(SurfaceContractRow)
                .where(SurfaceContractRow.project_id == project_id)
            )
            or 0
        )
        cases_total = int(
            db.scalar(
                select(func.count())
                .select_from(TestCaseRow)
                .where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == version_id,
                    TestCaseRow.status.notin_(("deprecated", "rejected")),
                )
            )
            or 0
        )
        cases_approved = int(
            db.scalar(
                select(func.count())
                .select_from(TestCaseRow)
                .where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == version_id,
                    TestCaseRow.status == "approved",
                )
            )
            or 0
        )
        cases_regression = int(
            db.scalar(
                select(func.count())
                .select_from(TestCaseRow)
                .where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == version_id,
                    TestCaseRow.in_regression.is_(True),
                )
            )
            or 0
        )
        scripts_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(TestScriptRow)
                .join(TestCaseRow, TestScriptRow.test_case_id == TestCaseRow.id)
                .where(TestCaseRow.project_id == project_id, TestCaseRow.version_id == version_id)
            )
            or 0
        )
        defects_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(DefectRow)
                .where(
                    DefectRow.project_id == project_id,
                    DefectRow.version_id == version_id,
                    DefectRow.status != "rejected_fp",
                )
            )
            or 0
        )
        reports_cnt = int(
            db.scalar(
                select(func.count())
                .select_from(TestReportRow)
                .where(TestReportRow.project_id == project_id, TestReportRow.version_id == version_id)
            )
            or 0
        )
    return {
        "rules": rules_cnt,
        "contracts": contracts_cnt,
        "cases_total": cases_total,
        "cases_approved": cases_approved,
        "cases_regression": cases_regression,
        "scripts": scripts_cnt,
        "defects": defects_cnt,
        "explorations": len(exploration_session_ids),
        "reports": reports_cnt,
    }


async def run_full_auto_pipeline(
    task_id: str,
    project_id: str,
    version_id: str,
    options: dict[str, Any],
    model: str | None,
) -> None:
    """一键项目全自动 AI 测试主控编排（7 阶段全智能体串联，独立子任务隔离与 SSE 实时聚合）。"""
    model = (model or "").strip() or None
    stages: list[dict[str, Any]] = [
        {
            "key": key,
            "label": label,
            "status": "pending",
            "child_task_id": None,
            "summary": "",
            "metrics": {},
        }
        for key, label in _AUTOPILOT_STAGE_DEFS
    ]
    resume_from = options.get("resume_from")
    start = int(options["from_stage"]) if resume_from else 1
    previous: dict[str, Any] = {}
    if start == 7 and options.get("report_only"):
        options = {**options, "run_exploration": False, "generate_report": True}
    child_task_ids: list[str] = []
    run_id: str | None = None
    report_id: str | None = None
    report_quality_score: float | None = None
    report_gate_decision = ""
    exploration_session_ids: list[str] = []
    exploration_sub_status = "skipped"
    resolved_version_id = ""
    version_name = ""
    master_alias = model or ""
    manifest_id: str | None = None
    scope_level = "full"
    req_filter = list(dict.fromkeys(str(r).strip() for r in (options.get("requirement_ids") or []) if str(r).strip()))
    include_regression = bool(options.get("include_regression", False))
    build_id = str(options.get("build_id") or "").strip()[:128]
    environment = str(options.get("environment") or "default").strip()[:64] or "default"
    scope_case_ids: set[str] = set()
    regression_extra_ids: list[str] = []
    started_mono = time.monotonic()
    raw_budget = options.get("budget_minutes")
    budget_minutes: float | None = float(raw_budget) if raw_budget is not None else None
    budget_deadline: float | None = (started_mono + budget_minutes * 60.0) if budget_minutes is not None else None
    budget_exhausted = False
    stage_timings_ms: dict[str, int] = {}
    ttfr_ms: int | None = None
    smoke_run_id: str | None = None

    def _is_budget_exhausted() -> bool:
        nonlocal budget_exhausted
        if budget_deadline is not None and time.monotonic() >= budget_deadline:
            budget_exhausted = True
            return True
        return False

    def _stages_snapshot() -> list[dict[str, Any]]:
        return [dict(item, metrics=dict(item.get("metrics") or {})) for item in stages]

    def _update_stage(
        idx: int,
        status: str,
        summary: str = "",
        *,
        child_task_id: str | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        if idx + 1 < start:
            return
        st = stages[idx]
        st["status"] = status
        if summary:
            st["summary"] = summary
        if child_task_id is not None:
            st["child_task_id"] = child_task_id
        if metrics is not None:
            st["metrics"] = {**(st.get("metrics") or {}), **metrics}
        snap = _stages_snapshot()
        status_cn = _AUTOPILOT_STAGE_STATUS_CN.get(status, status)
        msg = f"[{idx + 1}/{len(stages)}] {st['label']} · {status_cn}" + (f"：{st['summary']}" if st["summary"] else "")
        with session_scope() as db:
            live_counts = (
                _query_live_asset_counts(db, project_id, resolved_version_id)
                if resolved_version_id
                else {"cases": 0, "scripts": 0, "defects": 0}
            )
            row = db.get(AgentTaskRow, task_id, with_for_update=True)
            if row and row.status in ("queued", "running"):
                cur = dict(row.result or {})
                cur["stages"] = snap
                cur["child_task_ids"] = list(child_task_ids)
                if resolved_version_id:
                    cur["version_id"] = resolved_version_id
                    cur["version_name"] = version_name
                cur["live_progress"] = {
                    "stage_index": idx + 1,
                    "stage_key": st["key"],
                    "label": st["label"],
                    "latest_message": msg[:500],
                    "event_type": "autopilot_stage",
                    "counts": live_counts,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
                row.result = cur
        emit_task_event(
            task_id,
            "autopilot_stage",
            msg,
            {
                "stage": st["key"],
                "label": st["label"],
                "stage_index": idx + 1,
                "total_stages": len(stages),
                "status": status,
                "summary": st["summary"],
                "stages": snap,
            },
        )

    def _create_child_task(
        workflow_name: str,
        payload: dict[str, Any],
        created_by_val: str,
        *,
        run: TestRunRow | None = None,
    ) -> str:
        """主任务已终止时禁止派生新任务。执行批次和子任务一起提交，取消时才不会遗漏。"""
        with session_scope() as db:
            parent = db.get(AgentTaskRow, task_id, with_for_update=True)
            if not parent or parent.status not in ("queued", "running"):
                raise asyncio.CancelledError()
            if run is not None:
                db.add(run)
                db.flush()
                payload = {**payload, "run_id": run.id}
            child = AgentTaskRow(
                project_id=project_id,
                version_id=resolved_version_id,
                workflow=workflow_name,
                status="running",
                model=model or "",
                payload={**payload, "parent_task_id": task_id},
                created_by=created_by_val,
            )
            db.add(child)
        child_task_ids.append(child.id)
        return child.id

    def _create_execution(ids: list[str], *, smoke: bool) -> tuple[str, str]:
        scope = {
            "source": "smoke_first" if smoke else "full_auto",
            "case_ids": ids,
            "manifest_id": manifest_id,
        }
        if not smoke:
            scope.update(requirement_ids=req_filter, include_regression=include_regression)
        run = TestRunRow(
            project_id=project_id,
            version_id=resolved_version_id,
            manifest_id=manifest_id,
            build_id=build_id,
            environment=environment,
            kind="requirement",
            scope=scope,
            status="running",
            model=model or "",
            triggered_by=created_by,
        )
        child_id = _create_child_task(
            "test_execution",
            {**scope, "kind": run.kind, "auto_diagnose": not smoke},
            created_by,
            run=run,
        )
        return run.id, child_id

    try:
        # 解析项目、操作人、目标版本（为空时自动复用最新版本或创建 v1.0.0）
        with session_scope() as db:
            proj = db.get(ProjectRow, project_id)
            if not proj:
                raise KeyError(f"项目不存在: {project_id}")
            master_row = db.get(AgentTaskRow, task_id)
            created_by = (
                (master_row.created_by if master_row and master_row.created_by else "")
                or str(options.get("created_by") or "autopilot")
            )
            candidate_vid = (version_id or str(options.get("version_id") or "")).strip()
            ver_row = db.get(VersionRow, candidate_vid) if candidate_vid else None
            if not ver_row or ver_row.project_id != project_id:
                ver_row = db.scalar(
                    select(VersionRow)
                    .where(
                        VersionRow.project_id == project_id,
                        VersionRow.status == "active",
                        VersionRow.is_baseline.is_(False),
                    )
                    .order_by(VersionRow.created_at.desc())
                )
                if not ver_row:
                    ver_row = db.scalar(
                        select(VersionRow)
                        .where(VersionRow.project_id == project_id, VersionRow.is_baseline.is_(False))
                        .order_by(VersionRow.created_at.desc())
                    )
                if not ver_row:
                    ver_row = VersionRow(
                        project_id=project_id,
                        name="v1.0.0",
                        description="全自动 AI 测试初始版本",
                        status="active",
                    )
                    db.add(ver_row)
                    db.flush()
            resolved_version_id = ver_row.id
            version_name = ver_row.name
            if master_row and not master_row.version_id:
                master_row.version_id = resolved_version_id

            from aqa.workflows.checkpoints import checkpoint, inputs_digest

            if resume_from:
                previous = checkpoint(db, project_id, resolved_version_id, resume_from, start)
                for idx, saved in enumerate(previous.get("stages", [])[:start - 1]):
                    if stages[idx]["key"] != saved["key"]:
                        raise ValueError("阶段定义已更新，请从第 1 阶段重新运行")
                    stages[idx] = {**saved, "reused_from": resume_from}
                if start == 7:
                    run_id = previous["run_id"]
            if master_row:
                master_row.payload = {
                    **(master_row.payload or {}),
                    "input_digest": inputs_digest(db, project_id, resolved_version_id),
                }

            # AQA-02: 显式 requirement_ids 严格校验；无效/越界 ID 立即终止
            invalid_reqs: list[str] = []
            scope_error = ""
            if req_filter:
                valid_reqs, invalid_reqs = resolve_scope_requirements(db, project_id, resolved_version_id, req_filter)
                if invalid_reqs or not valid_reqs:
                    scope_error = f"显式选择的需求不存在或不属于当前版本: {', '.join(invalid_reqs or req_filter)}"

            # 冻结本次运行的不可变 scope / 必测清单（AQA-01 / AQA-02）
            if not scope_error:
                init_stmt = select(TestCaseRow).where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == resolved_version_id,
                    TestCaseRow.status.notin_(("rejected", "deprecated")),
                )
                if req_filter:
                    init_stmt = init_stmt.where(TestCaseRow.requirement_id.in_(req_filter))
                initial_scope_cases = list(db.scalars(init_stmt.order_by(TestCaseRow.priority, TestCaseRow.code)).all())
                scope_case_ids = {c.id for c in initial_scope_cases}
                origin_map: dict[str, str] = {c.id: "scope" for c in initial_scope_cases}
                initial_manifest_cases = list(initial_scope_cases)
                if req_filter and include_regression:
                    reg_rows = db.scalars(
                        select(TestCaseRow)
                        .where(
                            TestCaseRow.project_id == project_id,
                            TestCaseRow.version_id == resolved_version_id,
                            TestCaseRow.status == "approved",
                            TestCaseRow.in_regression.is_(True),
                        )
                        .order_by(TestCaseRow.priority, TestCaseRow.code)
                    ).all()
                    for rc in reg_rows:
                        if rc.id not in origin_map:
                            origin_map[rc.id] = "regression"
                            initial_manifest_cases.append(rc)
                            regression_extra_ids.append(rc.id)
                scope_type = "requirement" if req_filter else "version"
                scope_level = "partial" if req_filter else "full"
                if start == 7:
                    manifest_id = previous["manifest_id"]
                else:
                    manifest_row, _ = create_run_manifest(
                        db,
                        project_id=project_id,
                        version_id=resolved_version_id,
                        cases=initial_manifest_cases,
                        scope_type=scope_type,
                        scope_level=scope_level,
                        requirement_ids=req_filter,
                        include_regression=include_regression,
                        origin_by_case_id=origin_map,
                        build_id=build_id,
                        environment=environment,
                        created_by=created_by,
                    )
                    manifest_id = manifest_row.id
                if master_row:
                    cur_m = dict(master_row.result or {})
                    cur_m.update(
                        {
                            "manifest_id": manifest_id,
                            "scope_id": manifest_id,
                            "scope_level": scope_level,
                            "build_id": build_id,
                            "environment": environment,
                        }
                    )
                    master_row.result = cur_m

        if scope_error:
            _finish_task(
                task_id,
                "failed",
                {
                    "version_id": resolved_version_id,
                    "version_name": version_name,
                    "scope_level": "partial",
                    "invalid_requirement_ids": invalid_reqs,
                    "stages": _stages_snapshot(),
                    "child_task_ids": child_task_ids,
                },
                error=scope_error,
            )
            return

        master_alias = "仅生成报告" if options.get("report_only") else load_models().model_for("full_auto", model)
        _set_task_model(task_id, master_alias)

        emit_task_event(
            task_id,
            "started",
            f"启动项目全自动 AI 测试流水线（版本 {version_name}，模型路由 {master_alias}，共 7 个阶段）",
            {"project_id": project_id, "version_id": resolved_version_id, "version_name": version_name},
        )

        # ---- Stage 1: 原生上下文与代码/库表图谱预热
        s1_t0 = time.monotonic()
        force_refresh_ctx = bool(options.get("force_refresh_context", False))
        _update_stage(
            0,
            "running",
            "正在强制刷新全仓 code_map 语义图谱与只读数据库深层画像…" if force_refresh_ctx else "正在预热全仓 code_map 与只读数据库缓存（优先复用）…",
        )
        try:
            def _call_ctx_refresh() -> dict[str, Any]:
                try:
                    return ProjectContextHub.refresh_project_context(
                        project_id, None, True, force_refresh=force_refresh_ctx, version_id=resolved_version_id
                    )
                except TypeError:
                    return ProjectContextHub.refresh_project_context(project_id, None, True)

            ctx_status = await asyncio.to_thread(_call_ctx_refresh) if start == 1 else {}
            refreshed = ctx_status.get("refreshed") or {}
            cache_hit = bool(refreshed.get("cache_hit", False))
            cm_apis = int(refreshed.get("backend_apis_count") or 0)
            cm_routes = int(refreshed.get("frontend_routes_count") or 0)
            db_list = ctx_status.get("databases") or []
            db_errors = [str(d.get("name") or "unknown") for d in db_list if d.get("error")]
            repo_cnt = len(ctx_status.get("repos") or [])
            cache_tag = " · 命中缓存" if cache_hit else ""
            if db_errors:
                _update_stage(
                    0,
                    "warning",
                    f"图谱预热完成{cache_tag}（代码仓 {repo_cnt} 个、接口 {cm_apis} 个、路由 {cm_routes} 个；部分只读库离线：{', '.join(db_errors)}）",
                    metrics={
                        "repos": repo_cnt,
                        "backend_apis": cm_apis,
                        "frontend_routes": cm_routes,
                        "databases": len(db_list),
                        "offline_databases": db_errors,
                        "cache_hit": cache_hit,
                        "force_refresh": force_refresh_ctx,
                    },
                )
            else:
                _update_stage(
                    0,
                    "completed",
                    f"图谱预热完成{cache_tag}（代码仓 {repo_cnt} 个、后端接口 {cm_apis} 个、前端路由 {cm_routes} 个、只读库 {len(db_list)} 个）",
                    metrics={
                        "repos": repo_cnt,
                        "backend_apis": cm_apis,
                        "frontend_routes": cm_routes,
                        "databases": len(db_list),
                        "cache_hit": cache_hit,
                        "force_refresh": force_refresh_ctx,
                    },
                )
        except Exception as exc:  # noqa: BLE001
            _update_stage(
                0,
                "warning",
                f"上下文预热遇到非阻断告警，已继续后续阶段：{type(exc).__name__}: {str(exc)[:180]}",
                metrics={"error": f"{type(exc).__name__}: {exc}"},
            )
        stage_timings_ms["context_refresh"] = int((time.monotonic() - s1_t0) * 1000)

        # ---- 前置冒烟（AQA-10）：若当前范围已有合格脚本，优先快速跑通以缩短首条结果时间（TTFR）
        if (
            not resume_from
            and options.get("run_smoke_first", True)
            and options.get("run_script_and_execute", True)
            and not _is_budget_exhausted()
        ):
            smoke_t0 = time.monotonic()
            with session_scope() as db_sm:
                sm_stmt = select(TestCaseRow).where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == resolved_version_id,
                    TestCaseRow.status == "approved",
                )
                if scope_case_ids:
                    sm_stmt = sm_stmt.where(TestCaseRow.id.in_(list(scope_case_ids)))
                elif req_filter:
                    sm_stmt = sm_stmt.where(TestCaseRow.requirement_id.in_(req_filter))
                sm_cases = list(db_sm.scalars(sm_stmt.order_by(TestCaseRow.priority, TestCaseRow.code)).all())
                sel_sm = select_executable_scripts(db_sm, sm_cases) if sm_cases else None
                smoke_case_ids = [c.id for c in sm_cases if sel_sm is not None and c.id in sel_sm.ready][:20]
            if smoke_case_ids:
                smoke_run_id, sm_child_id = _create_execution(smoke_case_ids, smoke=True)
                sm_status, sm_res, sm_err = await _run_child_stage(
                    task_id,
                    "test_execution",
                    "前置冒烟执行",
                    sm_child_id,
                    _wf_execution.run_test_execution(
                        sm_child_id,
                        project_id,
                        resolved_version_id,
                        smoke_run_id,
                        smoke_case_ids,
                        "requirement",
                        False,
                        model,
                    ),
                    stage_index=1,
                    project_id=project_id,
                    version_id=resolved_version_id,
                )
                ttfr_ms = int((time.monotonic() - started_mono) * 1000)
                stage_timings_ms["smoke_first"] = int((time.monotonic() - smoke_t0) * 1000)
                emit_task_event(
                    task_id,
                    "smoke_result",
                    f"前置冒烟完成（{len(smoke_case_ids)} 条合格脚本，状态 {sm_status}，TTFR {ttfr_ms}ms）",
                    {
                        "smoke_run_id": smoke_run_id,
                        "status": sm_status,
                        "case_count": len(smoke_case_ids),
                        "ttfr_ms": ttfr_ms,
                        "error": sm_err,
                        "result": sm_res,
                    },
                )

        # ---- Stage 2: 业务规则与多端契约提炼
        if start <= 2 and options.get("run_rule_extraction", True):
            rule_child_id = _create_child_task(
                "rule_extraction",
                {"knowledge_doc_ids": [], "scan_repos": True},
                created_by,
            )
            _update_stage(1, "running", "正在扫描代码库与知识库并提炼业务规则与多端契约…", child_task_id=rule_child_id)
            r_status, r_res, r_err = await _run_child_stage(
                task_id,
                "rule_extraction",
                stages[1]["label"],
                rule_child_id,
                _wf_rules.run_rule_extraction(rule_child_id, project_id, [], True, model),
                stage_index=2,
                project_id=project_id,
                version_id=resolved_version_id,
            )
            r_created = len(r_res.get("rules_created") or [])
            r_updated = len(r_res.get("rules_updated") or [])
            c_saved = len(r_res.get("contracts_saved") or [])
            if r_status == "completed":
                _update_stage(
                    1,
                    "completed",
                    f"规则提炼完成：新增 {r_created} 条、更新 {r_updated} 条、多端契约 {c_saved} 条",
                    child_task_id=rule_child_id,
                    metrics={"rules_created": r_created, "rules_updated": r_updated, "contracts_saved": c_saved},
                )
            else:
                _update_stage(
                    1,
                    "warning",
                    f"规则提炼阶段存在告警（已新增 {r_created} 条），继续后续用例设计：{r_err[:160]}",
                    child_task_id=rule_child_id,
                    metrics={"rules_created": r_created, "rules_updated": r_updated, "contracts_saved": c_saved, "error": r_err},
                )
        else:
            _update_stage(1, "skipped", "已按配置跳过业务规则与多端契约提炼")

        # ---- Stage 3: 五维用例生成与红蓝对抗补漏
        dimensions = list(options.get("dimensions") or ["functional", "ux", "unit", "security", "integration"])
        target_cases = int(options.get("target_cases") or options.get("target") or 0)
        max_shards = max(1, min(20, int(options.get("max_shards") or 6)))
        custom_prompt = str(options.get("custom_prompt") or "").strip()

        with session_scope() as db:
            req_stmt = select(RequirementRow).where(
                RequirementRow.project_id == project_id,
                RequirementRow.version_id == resolved_version_id,
                RequirementRow.status == "active",
            )
            if req_filter:
                req_stmt = req_stmt.where(RequirementRow.id.in_(req_filter))
            req_rows = db.scalars(req_stmt.order_by(RequirementRow.created_at)).all()
            req_targets = [(r.id, r.title) for r in req_rows]
            stage3_ui_surfaces = _collect_active_web_ui_surfaces(db, project_id)

        # 仅当第 4 阶段确定执行综合评审时才允许合并。锁定条件和证据校验保持不变。
        review_enabled = bool(options.get("run_case_review", True))
        defer_review = review_enabled and bool(options.get("defer_review", False))
        if start <= 3 and defer_review:
            stages[2]["label"] = "五维用例生成（第 4 阶段统一评审）"
        review_plan = "第 4 阶段统一评审" if defer_review else "生成后评审补漏"
        stage3_created_ids: list[str] = []
        stage3_child_ids: list[str] = []
        stage3_errors: list[str] = []
        stage3_critic_statuses: list[dict[str, Any]] = []
        stage3_coverage: dict[str, Any] | None = None
        s3_t0 = time.monotonic()

        if start > 3:
            stage3_coverage = previous.get("coverage")
        elif req_targets:
            req_conc = max(1, min(4, int(options.get("req_concurrency") or 2)))
            per_req_target = (
                max(1, (target_cases + len(req_targets) - 1) // len(req_targets))
                if target_cases > 0
                else 0
            )
            req_sem = asyncio.Semaphore(req_conc)

            async def _design_one_req(req_idx: int, req_id: str, req_title: str) -> tuple[list[str], str | None, dict[str, Any]]:
                async with req_sem:
                    design_child_id = _create_child_task(
                        "case_design",
                        {
                            "requirement_id": req_id,
                            "dimensions": dimensions,
                            "target": per_req_target,
                            "custom_prompt": custom_prompt,
                        },
                        created_by,
                    )
                    stage3_child_ids.append(design_child_id)
                    _update_stage(
                        2,
                        "running",
                        f"正在为需求 [{req_idx}/{len(req_targets)}]「{req_title}」设计五维用例，{review_plan}（并发 {req_conc}）…",
                        child_task_id=design_child_id,
                    )
                    d_status, d_res, d_err = await _run_child_stage(
                        task_id,
                        "case_design",
                        stages[2]["label"],
                        design_child_id,
                        _wf_design.run_case_design(
                            design_child_id,
                            project_id,
                            resolved_version_id,
                            req_id,
                            dimensions,
                            per_req_target,
                            model,
                            custom_prompt=custom_prompt,
                            defer_review=defer_review,
                        ),
                        stage_index=3,
                        project_id=project_id,
                        version_id=resolved_version_id,
                    )
                    c_info = {
                        "requirement_id": req_id,
                        "requirement_title": req_title,
                        "critic_status": d_res.get("critic_status", "skipped"),
                        "critic_error": d_res.get("critic_error", ""),
                    }
                    err_item = f"{req_title}: {d_err or d_status}" if d_status != "completed" else None
                    return list(d_res.get("created_case_ids") or []), err_item, c_info

            req_outputs = await asyncio.gather(
                *(_design_one_req(ri, rid, rtitle) for ri, (rid, rtitle) in enumerate(req_targets, 1))
            )
            for cids_out, err_out, c_info in req_outputs:
                for cid in cids_out:
                    if cid not in stage3_created_ids:
                        stage3_created_ids.append(cid)
                if err_out:
                    stage3_errors.append(err_out)
                stage3_critic_statuses.append(c_info)
        elif not req_filter:
            auto_prompt = custom_prompt or _AUTOPILOT_DEFAULT_PROMPT
            picked_shards: list[dict[str, Any]] = []
            stateful_flows: list[dict[str, Any]] = []
            uncovered_fe_for_shards: list[dict[str, Any]] = []
            if not custom_prompt:
                with contextlib.suppress(Exception):
                    with session_scope() as db_sh:
                        cfg_sh, _ = db_to_project_config(db_sh, project_id, resolved_version_id)
                        repos_sh = collect_project_repos(db_sh, project_id, resolved_version_id)
                    ledger_sh = await asyncio.to_thread(_load_project_coverage_ledger, project_id, cfg_sh, repos_sh)
                    stateful_flows = list(ledger_sh.get("stateful_flows") or [])
                    uncovered_fe_for_shards = list(ledger_sh.get("uncovered_frontend_routes") or [])
                    uncovered_shards = [
                        s for s in (ledger_sh.get("shards") or []) if int(s.get("uncovered_count") or 0) > 0
                    ]
                    if int(ledger_sh.get("total_apis") or 0) >= 20 and len(uncovered_shards) >= 2:
                        picked_shards = uncovered_shards[: min(max_shards, len(uncovered_shards))]

            if picked_shards:
                per_shard_target = (
                    max(5, min(15, (target_cases + len(picked_shards) - 1) // len(picked_shards)))
                    if target_cases > 0
                    else 0
                )
                shard_sem = asyncio.Semaphore(4)
                shard_names = [s["module_key"] for s in picked_shards]
                _update_stage(
                    2,
                    "running",
                    f"未上传版本需求，已启用覆盖率驱动模块分片模式（{len(picked_shards)} 片并行：{', '.join(shard_names)}）…",
                )

                async def _run_one_shard(s_idx: int, shard: dict[str, Any]) -> tuple[list[str], str | None]:
                    mk = shard["module_key"]
                    mk_tokens = [tok for tok in re.split(r"[/_\-]+", mk.lower()) if len(tok) >= 3]
                    matched_fe = [
                        r for r in uncovered_fe_for_shards
                        if any(tok in f"{r.get('path', '')} {r.get('component', '')}".lower() for tok in mk_tokens)
                    ] or (uncovered_fe_for_shards[:8] if s_idx == 1 else [])
                    shard_ui_mandate = _build_web_ui_e2e_design_mandate(
                        stage3_ui_surfaces,
                        stage="case_design_shard",
                        shard_routes=matched_fe,
                    )
                    ep_lines = [
                        f"- `{e['method']} {e['path']}` (`{e.get('file') or '-'}:{e.get('line') or 0}`, auth={e.get('auth') or []})"
                        for e in (shard.get("uncovered_endpoints") or [])[:35]
                    ]
                    hint_lines = [
                        f"- [{h.get('severity')}/{h.get('kind')}] `{h.get('endpoint') or (str(h.get('file') or '') + ':' + str(h.get('line') or 0))}` -> {h.get('qa_goal')}"
                        for h in (shard.get("uncovered_risk_hints") or [])[:20]
                    ]
                    flow_block = _format_stateful_flows_block(
                        stateful_flows,
                        shard_module=mk,
                        shard_endpoints=shard.get("uncovered_endpoints") or [],
                        include_all=(s_idx == 1),
                    )
                    per_shard_hint = (
                        f"设计约 {per_shard_target} 条"
                        if per_shard_target > 0
                        else "按模块复杂度自行决定数量（不设固定条数）"
                    )
                    shard_prompt = (
                        f"【核心业务模块分片 {s_idx}/{len(picked_shards)}：`{mk}`】请严格聚焦本分片尚未覆盖的核心业务流程、前端页面与后端接口"
                        f"（避免与其他分片重复，已存在用例见 `.aqa-context/assets/test_cases.md`），"
                        f"{per_shard_hint}高价值、可执行、可防误报的五维测试用例——**优先覆盖核心业务主流程（Web UI 端到端交互 + 接口双轨）、状态流转、金额/库存/折扣/数据一致性对账与业务边界校验**（兼顾基础数据归属权限，不纠结生僻密码学或 CTF 攻击）：\n"
                        + shard_ui_mandate
                        + ("### 本分片未覆盖接口\n" + "\n".join(ep_lines) + "\n" if ep_lines else "")
                        + ("### 本分片灰盒源码静态高危线索（需设计真实断言动态实证）\n" + "\n".join(hint_lines) + "\n" if hint_lines else "")
                        + flow_block
                    )
                    design_child_id = _create_child_task(
                        "case_design",
                        {
                            "requirement_id": None,
                            "module_shard": mk,
                            "dimensions": dimensions,
                            "target": per_shard_target,
                            "custom_prompt": shard_prompt,
                        },
                        created_by,
                    )
                    stage3_child_ids.append(design_child_id)
                    async with shard_sem:
                        d_status, d_res, d_err = await _run_child_stage(
                            task_id,
                            "case_design",
                            f"{stages[2]['label']}·分片[{mk}]",
                            design_child_id,
                            _wf_design.run_case_design(
                                design_child_id,
                                project_id,
                                resolved_version_id,
                                None,
                                dimensions,
                                per_shard_target,
                                model,
                                custom_prompt=shard_prompt,
                                enable_kb_sharding=False,
                                defer_review=defer_review,
                            ),
                            stage_index=3,
                            project_id=project_id,
                            version_id=resolved_version_id,
                        )
                    return list(d_res.get("created_case_ids") or []), (None if d_status == "completed" else f"{mk}: {d_err or d_status}")

                shard_results = await asyncio.gather(
                    *(_run_one_shard(i, sh) for i, sh in enumerate(picked_shards, start=1))
                )
                for cids, serr in shard_results:
                    for cid in cids:
                        if cid not in stage3_created_ids:
                            stage3_created_ids.append(cid)
                    if serr:
                        stage3_errors.append(serr)
            else:
                flow_block = _format_stateful_flows_block(stateful_flows, include_all=True)
                full_auto_prompt = f"{auto_prompt}\n{flow_block}".strip() if flow_block else auto_prompt
                design_child_id = _create_child_task(
                    "case_design",
                    {
                        "requirement_id": None,
                        "dimensions": dimensions,
                        "target": target_cases,
                        "custom_prompt": full_auto_prompt,
                    },
                    created_by,
                )
                stage3_child_ids.append(design_child_id)
                _update_stage(
                    2,
                    "running",
                    f"未上传版本需求，已启用项目自主全量分析模式，{review_plan}…",
                    child_task_id=design_child_id,
                )
                d_status, d_res, d_err = await _run_child_stage(
                    task_id,
                    "case_design",
                    stages[2]["label"],
                    design_child_id,
                    _wf_design.run_case_design(
                        design_child_id,
                        project_id,
                        resolved_version_id,
                        None,
                        dimensions,
                        target_cases,
                        model,
                        custom_prompt=full_auto_prompt,
                        defer_review=defer_review,
                    ),
                    stage_index=3,
                    project_id=project_id,
                    version_id=resolved_version_id,
                )
                for cid in d_res.get("created_case_ids") or []:
                    if cid not in stage3_created_ids:
                        stage3_created_ids.append(cid)
                if isinstance(d_res.get("coverage"), dict):
                    stage3_coverage = d_res["coverage"]
                if d_status != "completed":
                    stage3_errors.append(d_err or d_status)

        stage3_status = "completed" if not stage3_errors else ("warning" if stage3_created_ids else "failed")
        stage3_summary = (
            f"共生成 {len(stage3_created_ids)} 条五维用例（{review_plan}，模式={'按需求' if req_targets else '自主全量'}）"
            if not stage3_errors
            else f"生成 {len(stage3_created_ids)} 条用例，部分存在告警：{'; '.join(stage3_errors)[:180]}"
        )
        _update_stage(
            2,
            stage3_status,
            stage3_summary,
            child_task_id=stage3_child_ids[-1] if stage3_child_ids else None,
            metrics={
                "mode": "requirements" if req_targets else "autonomous",
                "requirements_count": len(req_targets),
                "created_cases": len(stage3_created_ids),
                "review_deferred": defer_review,
                "child_task_ids": stage3_child_ids,
                **(
                    {
                        "coverage": {
                            "docs_covered": stage3_coverage.get("docs_covered"),
                            "docs_total": stage3_coverage.get("docs_total"),
                            "rules_covered": stage3_coverage.get("rules_covered"),
                            "rules_total": stage3_coverage.get("rules_total"),
                        }
                    }
                    if stage3_coverage
                    else {}
                ),
                **({"critic_statuses": stage3_critic_statuses} if stage3_critic_statuses else {}),
                **({"errors": stage3_errors} if stage3_errors else {}),
            },
        )
        stage_timings_ms["case_design"] = int((time.monotonic() - s3_t0) * 1000)

        # 将 Stage 3 新生成的归属当前范围用例登记到冻结清单
        if manifest_id and stage3_created_ids:
            with session_scope() as db:
                m_row = db.get(RunManifestRow, manifest_id)
                if m_row:
                    created_rows = db.scalars(
                        select(TestCaseRow).where(
                            TestCaseRow.project_id == project_id,
                            TestCaseRow.version_id == resolved_version_id,
                            TestCaseRow.id.in_(stage3_created_ids),
                        )
                    ).all()
                    req_filter_set = set(req_filter)
                    for tc_new in created_rows:
                        if req_filter_set and tc_new.requirement_id not in req_filter_set:
                            continue
                        scope_case_ids.add(tc_new.id)
                        register_manifest_item(db, m_row, tc_new, origin="scope")
                    refresh_manifest_summary(db, m_row)
        elif not req_filter and stage3_created_ids:
            scope_case_ids.update(stage3_created_ids)

        # ---- Stage 4: 范围内综合评审修订与受控自动锁定
        _update_stage(3, "running", "正在汇总当前范围待评审用例并执行综合评审修订与受控锁定…")
        with session_scope() as db:
            if scope_case_ids:
                candidate_cases = db.scalars(
                    select(TestCaseRow).where(
                        TestCaseRow.project_id == project_id,
                        TestCaseRow.version_id == resolved_version_id,
                        TestCaseRow.id.in_(list(scope_case_ids)),
                        TestCaseRow.status.in_(["in_review", "draft", "rule_changed"]),
                    )
                ).all()
            elif not req_filter:
                candidate_cases = db.scalars(
                    select(TestCaseRow).where(
                        TestCaseRow.project_id == project_id,
                        TestCaseRow.version_id == resolved_version_id,
                        TestCaseRow.status.in_(["in_review", "draft", "rule_changed"]),
                    )
                ).all()
                scope_case_ids.update(c.id for c in candidate_cases)
            else:
                candidate_cases = []
            candidate_ids = [c.id for c in candidate_cases] if start <= 4 else []

        review_child_id: str | None = None
        review_warning = ""
        review_metrics: dict[str, Any] = {"candidates": len(candidate_ids)}
        rv_status = "skipped"
        rv_res: dict[str, Any] = {}
        review_req_id = req_filter[0] if len(req_filter) == 1 else None
        if review_enabled and candidate_ids:
            review_child_id = _create_child_task(
                "case_review",
                {"requirement_id": review_req_id, "checklist_id": None, "auto_fix": True, "case_ids": candidate_ids},
                created_by,
            )
            _update_stage(
                3,
                "running",
                f"正在对 {len(candidate_ids)} 条待审用例开展综合评审、自动修订与补漏…",
                child_task_id=review_child_id,
            )
            rv_status, rv_res, rv_err = await _run_child_stage(
                task_id,
                "case_review_and_lock",
                stages[3]["label"],
                review_child_id,
                _wf_review.run_case_review(
                    review_child_id,
                    project_id,
                    resolved_version_id,
                    review_req_id,
                    None,
                    True,
                    model,
                    case_ids=candidate_ids,
                ),
                stage_index=4,
                project_id=project_id,
                version_id=resolved_version_id,
            )
            supplemented_ids_s4 = [str(x) for x in (rv_res.get("supplemented_case_ids") or []) if str(x)]
            review_metrics.update(
                {
                    "auto_fixed": int(rv_res.get("auto_fixed") or 0),
                    "rejected": int(rv_res.get("rejected") or 0),
                    "supplemented": len(supplemented_ids_s4),
                    "passed": len(rv_res.get("passed_case_ids") or []),
                    "revised": len(rv_res.get("revised_case_ids") or []),
                    "needs_revision": len(rv_res.get("needs_revision_case_ids") or []),
                }
            )
            if manifest_id and supplemented_ids_s4:
                with session_scope() as db:
                    m_row = db.get(RunManifestRow, manifest_id)
                    if m_row:
                        for sc_row in db.scalars(
                            select(TestCaseRow).where(
                                TestCaseRow.project_id == project_id,
                                TestCaseRow.id.in_(supplemented_ids_s4),
                            )
                        ).all():
                            scope_case_ids.add(sc_row.id)
                            register_manifest_item(db, m_row, sc_row, origin="supplemented")
                        refresh_manifest_summary(db, m_row)
            if rv_status != "completed":
                review_warning = rv_err or rv_status

        # AQA-02: 仅当评审开启、子任务 completed，且条目显式 pass 或 needs_revision+revised 生效、预期有效且哈希一致时才自动锁定
        review_completed = review_enabled and rv_status == "completed"
        supplemented_set = {str(x) for x in (rv_res.get("supplemented_case_ids") or []) if str(x)}
        eligible_ids: set[str] = set()
        reviewed_hashes: dict[str, str] = {}
        if review_completed:
            eligible_ids = (
                {str(x) for x in (rv_res.get("passed_case_ids") or []) if str(x)}
                | {str(x) for x in (rv_res.get("revised_case_ids") or []) if str(x)}
            ) - supplemented_set
            reviewed_hashes = {str(k): str(v) for k, v in (rv_res.get("reviewed_hashes") or {}).items() if v}
        elif not review_enabled and candidate_ids:
            review_warning = "已关闭 AI 用例评审，待审用例保持 in_review，不自动锁定"

        now = datetime.now(UTC)
        newly_approved_ids: list[str] = []
        unapproved_case_ids: list[str] = []
        regression_added_ids: list[str] = []
        lock_skip_warns: list[tuple[str, dict[str, Any]]] = []
        scope_exec_ids = scope_case_ids | set(regression_extra_ids)
        with session_scope() as db:
            to_lock = (
                db.scalars(
                    select(TestCaseRow).where(
                        TestCaseRow.project_id == project_id,
                        TestCaseRow.version_id == resolved_version_id,
                        TestCaseRow.id.in_(candidate_ids),
                        TestCaseRow.status.in_(["in_review", "draft", "rule_changed"]),
                    )
                ).all()
                if candidate_ids
                else []
            )
            m_items_by_case: dict[str, list[RunManifestItemRow]] = defaultdict(list)
            if manifest_id and candidate_ids:
                for mit in db.scalars(
                    select(RunManifestItemRow).where(
                        RunManifestItemRow.manifest_id == manifest_id,
                        RunManifestItemRow.test_case_id.in_(candidate_ids),
                    )
                ).all():
                    m_items_by_case[mit.test_case_id].append(mit)

            for tc in to_lock:
                if tc.id not in eligible_ids:
                    if tc.status == "draft":
                        tc.status = "in_review"
                    unapproved_case_ids.append(tc.id)
                    continue
                try:
                    tp_lock = _case_to_test_point(tc)
                    norm_exps_lock = [e.model_dump(mode="json") for e in tp_lock.expectations]
                except Exception as exc:  # noqa: BLE001
                    lock_skip_warns.append(
                        (
                            f"锁定阶段隔离跳过损坏用例 {getattr(tc, 'code', '') or getattr(tc, 'id', '')}：{type(exc).__name__}: {exc}",
                            {"case_id": getattr(tc, "id", None), "case_code": getattr(tc, "code", ""), "error": f"{type(exc).__name__}: {exc}"},
                        )
                    )
                    if tc.status == "draft":
                        tc.status = "in_review"
                    unapproved_case_ids.append(tc.id)
                    continue
                if not norm_exps_lock:
                    if tc.status == "draft":
                        tc.status = "in_review"
                    unapproved_case_ids.append(tc.id)
                    continue
                if tc.id in reviewed_hashes:
                    rv_h = reviewed_hashes[tc.id]
                    if rv_h not in (
                        compute_expected_hash(norm_exps_lock),
                        compute_expected_hash(tc.expectations),
                        expectation_hash(norm_exps_lock),
                    ):
                        lock_skip_warns.append(
                            (
                                f"用例 {tc.code} 预期内容在评审后发生变化，已阻止自动锁定",
                                {"case_id": tc.id, "case_code": tc.code},
                            )
                        )
                        if tc.status == "draft":
                            tc.status = "in_review"
                        unapproved_case_ids.append(tc.id)
                        continue
                tc.expectations = norm_exps_lock
                tc.status = "approved"
                tc.locked_hash = expectation_hash(norm_exps_lock)
                tc.reviewed_by = created_by
                tc.reviewed_at = now
                if tc.priority in ("P0", "P1"):
                    tc.in_regression = True
                    regression_added_ids.append(tc.id)
                newly_approved_ids.append(tc.id)
                for mit in m_items_by_case.get(tc.id) or []:
                    mit.case_status = "approved"
                    mit.expected_hash = effective_expected_hash(tc)
                    mit.test_case_version = int(tc.version or 1)
            db.flush()
            app_stmt = select(TestCaseRow).where(
                TestCaseRow.project_id == project_id,
                TestCaseRow.version_id == resolved_version_id,
                TestCaseRow.status == "approved",
            )
            if scope_exec_ids or req_filter:
                app_stmt = app_stmt.where(TestCaseRow.id.in_(list(scope_exec_ids) or ["__none__"]))
            approved_all = db.scalars(app_stmt).all()
            if not req_filter:
                scope_case_ids.update(c.id for c in approved_all)
                scope_exec_ids = scope_case_ids | set(regression_extra_ids)
            total_approved = len(approved_all)
            total_regression = sum(1 for c in approved_all if c.in_regression)

        for warn_msg, warn_data in lock_skip_warns:
            emit_task_event(task_id, "case_conversion_warning", warn_msg, warn_data)

        review_metrics["unapproved_case_ids"] = unapproved_case_ids
        review_metrics["unapproved"] = len(unapproved_case_ids)

        if start != 7 and total_approved == 0:
            err_msg = "当前范围经设计与评审后无有效可锁定的测试用例（0 条通过），流水线已提前终止"
            if review_warning:
                err_msg = f"{err_msg}（{review_warning[:140]}）"
            _update_stage(
                3,
                "failed",
                err_msg,
                child_task_id=review_child_id,
                metrics={**review_metrics, "newly_approved": 0, "total_approved": 0, "regression_total": 0},
            )
            telemetry = _aggregate_child_telemetry(child_task_ids, fallback_model=master_alias)
            counts = _collect_autopilot_counts(project_id, resolved_version_id, exploration_session_ids)
            _finish_task(
                task_id,
                "failed",
                {
                    "version_id": resolved_version_id,
                    "version_name": version_name,
                    "manifest_id": manifest_id,
                    "scope_id": manifest_id,
                    "scope_level": scope_level,
                    "build_id": build_id,
                    "environment": environment,
                    "stages": _stages_snapshot(),
                    "child_task_ids": child_task_ids,
                    "counts": counts,
                    "run_id": run_id,
                    "report_id": report_id,
                    "exploration_session_ids": exploration_session_ids,
                    "exploration_status": exploration_sub_status,
                    "agent_telemetry": telemetry,
                },
                error=err_msg,
            )
            return

        stage4_status = "warning" if (review_warning or unapproved_case_ids) else "completed"
        stage4_summary = (
            f"已自动审核锁定 {len(newly_approved_ids)} 条用例（范围内生效 {total_approved} 条，P0/P1 回归池 {total_regression} 条"
            + (f"，未通过/待人工复核 {len(unapproved_case_ids)} 条" if unapproved_case_ids else "")
            + "）"
            + (f"；评审告警：{review_warning[:120]}" if review_warning else "")
        )
        _update_stage(
            3,
            stage4_status,
            stage4_summary,
            child_task_id=review_child_id,
            metrics={
                **review_metrics,
                "newly_approved": len(newly_approved_ids),
                "total_approved": total_approved,
                "regression_total": total_regression,
            },
        )

        # ---- Stage 5: 自动化脚本生成与双跑幂等验证
        script_kind = str(options.get("script_kind") or "executable")
        preferred_script_kind = "regression_api" if script_kind == "regression_api" else None
        run_stage_5 = start <= 5 and options.get("run_script_and_execute", True)
        if run_stage_5 and _is_budget_exhausted():
            _update_stage(4, "skipped", "已达时间预算上限，跳过自动化脚本生成", metrics={"budget_exhausted": True})
        elif run_stage_5:
            with session_scope() as db:
                s5_stmt = select(TestCaseRow).where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == resolved_version_id,
                    TestCaseRow.status == "approved",
                )
                if scope_exec_ids or req_filter:
                    s5_stmt = s5_stmt.where(TestCaseRow.id.in_(list(scope_exec_ids) or ["__none__"]))
                approved_cases = list(db.scalars(s5_stmt.order_by(TestCaseRow.code)).all())
                approved_ids = [c.id for c in approved_cases]
                sel5 = select_executable_scripts(db, approved_cases, preferred_kind=preferred_script_kind)
                case_ids_for_script = [i.case_id for i in [*sel5.missing, *sel5.stale]]

            if not case_ids_for_script:
                _update_stage(
                    4,
                    "skipped",
                    f"全部 {len(approved_ids)} 条范围内已锁定用例均已有匹配版本与预期哈希的自动化脚本，已跳过重复生成",
                    metrics={"target_cases": 0, "ready_scripts": len(sel5.runnable)},
                )
            else:
                sg_child_id = _create_child_task(
                    "script_generation",
                    {"case_ids": case_ids_for_script, "kind": script_kind},
                    created_by,
                )
                _update_stage(
                    4,
                    "running",
                    f"正在为 {len(case_ids_for_script)} 条已锁定用例生成自动化脚本（{script_kind}）并执行双跑幂等验证…",
                    child_task_id=sg_child_id,
                )
                sg_status, sg_res, sg_err = await _run_child_stage(
                    task_id,
                    "script_generation",
                    stages[4]["label"],
                    sg_child_id,
                    _wf_scripting.run_script_generation(sg_child_id, project_id, case_ids_for_script, script_kind, model),
                    stage_index=5,
                    project_id=project_id,
                    version_id=resolved_version_id,
                )
                scripts_list = sg_res.get("scripts") or []
                saved_cnt = sum(1 for item in scripts_list if item.get("script_version"))
                passed_cnt = sum(1 for item in scripts_list if item.get("verification_status") == "passed")
                defect_cnt = sum(1 for item in scripts_list if item.get("verification_status") == "product_defect")
                unverified_cnt = sum(1 for item in scripts_list if item.get("verification_status") == "unverified")
                if sg_status == "completed":
                    _update_stage(
                        4,
                        "completed",
                        f"已生成并落库 {saved_cnt}/{len(case_ids_for_script)} 份脚本（双跑通过 {passed_cnt}、命中产品缺陷 {defect_cnt}、待验证 {unverified_cnt}）",
                        child_task_id=sg_child_id,
                        metrics={
                            "target_cases": len(case_ids_for_script),
                            "saved": saved_cnt,
                            "passed": passed_cnt,
                            "product_defect": defect_cnt,
                            "unverified": unverified_cnt,
                        },
                    )
                else:
                    _update_stage(
                        4,
                        "warning",
                        f"脚本生成存在告警（已落库 {saved_cnt} 份）：{sg_err[:160]}",
                        child_task_id=sg_child_id,
                        metrics={"target_cases": len(case_ids_for_script), "saved": saved_cnt, "error": sg_err},
                    )
        else:
            _update_stage(4, "skipped", "已按配置跳过自动化脚本生成")

        # ---- Stage 6: 沙箱测试执行与失败根因自愈诊断
        run_stage_6 = start <= 6 and options.get("run_script_and_execute", True)
        if run_stage_6 and _is_budget_exhausted():
            _update_stage(5, "skipped", "已达时间预算上限，跳过沙箱测试执行", metrics={"budget_exhausted": True})
        elif run_stage_6:
            with session_scope() as db:
                s6_stmt = select(TestCaseRow).where(
                    TestCaseRow.project_id == project_id,
                    TestCaseRow.version_id == resolved_version_id,
                    TestCaseRow.status == "approved",
                )
                if scope_exec_ids or req_filter:
                    s6_stmt = s6_stmt.where(TestCaseRow.id.in_(list(scope_exec_ids) or ["__none__"]))
                approved_cases = list(db.scalars(s6_stmt.order_by(TestCaseRow.code)).all())
                sel6 = select_executable_scripts(db, approved_cases)
                exec_case_ids = [c.id for c in approved_cases if c.id in sel6.runnable]
                missing_s6 = [i.to_dict() for i in sel6.missing]
                stale_s6 = [i.to_dict() for i in sel6.stale]
                if manifest_id:
                    m_row = db.get(RunManifestRow, manifest_id)
                    if m_row:
                        for mit in db.scalars(
                            select(RunManifestItemRow).where(RunManifestItemRow.manifest_id == manifest_id)
                        ).all():
                            if mit.test_case_id in sel6.runnable:
                                sc_sel = sel6.runnable[mit.test_case_id]
                                s_st, _, r_c, r_d = sel6.script_status_for(mit.test_case_id)
                                mit.script_status = s_st
                                mit.script_version = int(sc_sel.version or 1)
                                mit.script_hash = sc_sel.script_hash or compute_script_hash(sc_sel.source_code)
                                mit.execution_status = "unverified" if s_st == "unverified" else "ready"
                                mit.reason_code = r_c
                                mit.reason_detail = r_d
                            elif mit.test_case_id in {i.case_id for i in sel6.missing} | {i.case_id for i in sel6.stale}:
                                s_st, _, r_c, r_d = sel6.script_status_for(mit.test_case_id)
                                mit.script_status = s_st
                                mit.execution_status = "blocked"
                                mit.reason_code = r_c
                                mit.reason_detail = r_d
                        refresh_manifest_summary(db, m_row)

            if not exec_case_ids:
                _update_stage(
                    5,
                    "warning",
                    f"当前范围暂无匹配版本的可执行脚本（缺失 {len(missing_s6)}、过期 {len(stale_s6)}），已跳过沙箱测试执行",
                    metrics={"executable_cases": 0, "missing_scripts": missing_s6, "stale_scripts": stale_s6},
                )
            else:
                run_id, exec_child_id = _create_execution(exec_case_ids, smoke=False)
                _update_stage(
                    5,
                    "running",
                    f"正在沙箱执行 {len(exec_case_ids)} 条自动化脚本并对失败项执行隔离复现与根因自愈诊断…",
                    child_task_id=exec_child_id,
                    metrics={
                        "run_id": run_id,
                        "executable_cases": len(exec_case_ids),
                        "missing_scripts": missing_s6,
                        "stale_scripts": stale_s6,
                    },
                )
                ex_status, ex_res, ex_err = await _run_child_stage(
                    task_id,
                    "test_execution",
                    stages[5]["label"],
                    exec_child_id,
                    _wf_execution.run_test_execution(
                        exec_child_id,
                        project_id,
                        resolved_version_id,
                        run_id,
                        exec_case_ids,
                        "requirement",
                        True,
                        model,
                    ),
                    stage_index=6,
                    project_id=project_id,
                    version_id=resolved_version_id,
                )
                with session_scope() as db:
                    fin_run = db.get(TestRunRow, run_id)
                    run_summary = dict(fin_run.summary or {}) if fin_run else {}
                if ttfr_ms is None:
                    ttfr_ms = int((time.monotonic() - started_mono) * 1000)
                defects_from_run = list(ex_res.get("defects") or [])
                if ex_status == "completed":
                    _update_stage(
                        5,
                        "warning" if (missing_s6 or stale_s6) else "completed",
                        f"沙箱执行完成：总计 {run_summary.get('total', len(exec_case_ids))} 条，"
                        f"通过 {run_summary.get('passed', 0)}、失败 {run_summary.get('failed', 0)}、异常 {run_summary.get('error', 0)}"
                        + (f"（脚本缺失 {len(missing_s6)}、过期阻断 {len(stale_s6)}）" if (missing_s6 or stale_s6) else "")
                        + (f"，自动沉淀缺陷 {len(defects_from_run)} 个" if defects_from_run else ""),
                        child_task_id=exec_child_id,
                        metrics={
                            "run_id": run_id,
                            "executable_cases": len(exec_case_ids),
                            "missing_scripts": missing_s6,
                            "stale_scripts": stale_s6,
                            "summary": run_summary,
                            "defects": defects_from_run,
                        },
                    )
                else:
                    _update_stage(
                        5,
                        "warning",
                        f"沙箱执行阶段出现告警：{ex_err[:180]}",
                        child_task_id=exec_child_id,
                        metrics={
                            "run_id": run_id,
                            "executable_cases": len(exec_case_ids),
                            "missing_scripts": missing_s6,
                            "stale_scripts": stale_s6,
                            "error": ex_err,
                        },
                    )
        else:
            _update_stage(5, "skipped", "已按配置跳过沙箱测试执行与根因诊断")

        # ---- Stage 7: 多人设灰盒自主探索与版本测试报告
        _update_stage(6, "running", "正在执行多人设灰盒自主探索并生成版本测试报告…")
        exploration_note = ""
        exploration_warnings: list[str] = []
        exploration_child_ids: list[str] = []

        # 7a: 灰盒浏览器自主探索（支持按功能域分片直达路由 + 角色权限智能绑定）
        if options.get("run_exploration", True) and _is_budget_exhausted():
            exploration_sub_status = "skipped"
            exploration_note = "已达时间预算上限，跳过浏览器自主探索"
        elif options.get("run_exploration", True):
            with session_scope() as db:
                all_surfaces = db.scalars(select(AppSurfaceRow).where(AppSurfaceRow.project_id == project_id)).all()
                ui_surfaces = [
                    s for s in all_surfaces if s.kind in ("web", "h5", "miniapp") and (s.base_url or "").strip()
                ]
                ui_surfaces.sort(key=lambda s: 0 if s.kind == "web" else 1)
                target_surface_code = ui_surfaces[0].code if ui_surfaces else ""
                accounts = list(
                    db.scalars(select(ProjectAccountRow).where(ProjectAccountRow.project_id == project_id)).all()
                )
                knowledge_docs_exp = [
                    {"title": kd.title, "category": kd.category, "content_md": kd.content_md or ""}
                    for kd in db.scalars(select(KnowledgeDocRow).where(KnowledgeDocRow.project_id == project_id)).all()
                ]
                rules_exp = [
                    {
                        "code": r.code,
                        "title": r.title,
                        "module": r.module or "",
                        "surface_code": r.surface_code or "",
                        "content": r.content or "",
                        "trace": dict(r.trace or {}),
                    }
                    for r in db.scalars(
                        select(BusinessRuleRow).where(
                            BusinessRuleRow.project_id == project_id,
                            BusinessRuleRow.status == "active",
                        )
                    ).all()
                ]
                repos_exp = collect_project_repos(db, project_id, resolved_version_id)
                cfg_exp, _ = db_to_project_config(db, project_id, resolved_version_id)

            if not target_surface_code:
                exploration_sub_status = "skipped"
                exploration_note = "未配置 Web/H5 页面访问地址，已自动跳过浏览器探索"
                emit_task_event(
                    task_id,
                    "progress",
                    f"[{stages[6]['label']}] {exploration_note}",
                    {"autopilot_stage": "exploration_and_report", "exploration_status": "skipped"},
                )
            else:
                raw_personas = options.get("exploration_personas")
                default_personas = ["flow_walker", "boundary_breaker", "security_auditor", "ux_inspector"]
                if len(ui_surfaces) >= 2 and raw_personas is None:
                    default_personas.append("cross_surface")
                personas = [
                    p
                    for p in (raw_personas if raw_personas is not None else default_personas)
                    if p in PERSONA_PROMPTS
                ]
                if not personas and raw_personas is None:
                    personas = list(default_personas)
                deep_mode = bool(options.get("deep_mode", False))
                include_a11y_audit = bool(options.get("include_a11y_audit", False))
                raw_max_steps = int(options.get("exploration_max_steps") or (70 if deep_mode else 45))
                if deep_mode:
                    raw_max_steps = max(70, raw_max_steps)
                max_steps = max(5, min(500, raw_max_steps))
                raw_max_sessions = int(options.get("exploration_max_sessions") or (12 if deep_mode else 10))
                if deep_mode:
                    raw_max_sessions = max(12, raw_max_sessions)
                effective_exp_options: dict[str, Any] = {
                    **options,
                    "deep_mode": deep_mode,
                    "include_a11y_audit": include_a11y_audit,
                    "exploration_max_steps": max_steps,
                    "exploration_max_sessions": max_sessions_val
                    if (max_sessions_val := max(1, min(30, raw_max_sessions)))
                    else 12,
                }

                if not personas:
                    exploration_sub_status = "skipped"
                    exploration_note = "未指定有效探索人设，已跳过浏览器探索"
                else:
                    code_map_exp: dict[str, Any] = {"frontend_routes": [], "backend_apis": []}
                    if repos_exp:
                        with contextlib.suppress(Exception):
                            def _load_exp_code_map() -> dict[str, Any]:
                                with tempfile.TemporaryDirectory(prefix="aqa-exp-cm-") as tmp_cm:
                                    cm_out = Path(tmp_cm) / "code_map"
                                    collect_repo_code_map(
                                        repos=repos_exp,
                                        out_dir=cm_out,
                                        project_id=project_id,
                                        base_urls=cfg_exp.environment.base_urls,
                                        allowed_hosts=cfg_exp.environment.allowed_hosts,
                                        force_refresh=False,
                                    )
                                    fe_r = (
                                        json.loads((cm_out / "frontend_routes.json").read_text(encoding="utf-8"))
                                        if (cm_out / "frontend_routes.json").exists()
                                        else []
                                    )
                                    be_a = (
                                        json.loads((cm_out / "backend_apis.json").read_text(encoding="utf-8"))
                                        if (cm_out / "backend_apis.json").exists()
                                        else []
                                    )
                                    return {"frontend_routes": fe_r, "backend_apis": be_a}

                            code_map_exp = await asyncio.to_thread(_load_exp_code_map)

                    # 探索前置账号登录体检：探测可用账号集合，失效时告警并自动回退至健康账号
                    healthy_actors: set[str] | None = None
                    if accounts:
                        auth_mgr = AuthManager(cfg_exp)
                        actor_login_ok: dict[str, bool] = {}
                        actor_login_err: dict[str, str] = {}

                        async def _check_actor_login(alias_name: str) -> bool:
                            if not alias_name:
                                return True
                            if alias_name in actor_login_ok:
                                return actor_login_ok[alias_name]
                            try:
                                await asyncio.to_thread(auth_mgr.api_session, alias_name)
                                actor_login_ok[alias_name] = True
                                return True
                            except Exception as exc:  # noqa: BLE001
                                actor_login_ok[alias_name] = False
                                actor_login_err[alias_name] = f"{type(exc).__name__}: {str(exc)[:180]}"
                                return False

                        for acc in accounts:
                            await _check_actor_login(acc.alias)

                        ok_set = {al for al, is_ok in actor_login_ok.items() if is_ok}
                        failed_aliases = [a.alias for a in accounts if not actor_login_ok.get(a.alias, True)]
                        if ok_set:
                            healthy_actors = ok_set
                        for bad_alias in failed_aliases:
                            fallback_alias = next(
                                (a.alias for a in accounts if a.alias in ok_set),
                                None,
                            )
                            emit_task_event(
                                task_id,
                                "exploration_auth_warning",
                                (
                                    f"[{stages[6]['label']}] 账号 {bad_alias} 登录预检失败（{actor_login_err.get(bad_alias, 'unknown')}），"
                                    + (f"探索规划将自动回退至可用健康账号（如 {fallback_alias}）" if fallback_alias else "无可用回退账号，将继续尝试浏览器探索")
                                ),
                                {
                                    "autopilot_stage": "exploration_and_report",
                                    "failed_actor": bad_alias,
                                    "fallback_actor": fallback_alias,
                                    "error": actor_login_err.get(bad_alias, ""),
                                },
                            )

                    live_routes_exp: list[dict[str, Any]] = []
                    if bool(effective_exp_options.get("enable_area_exploration", True)):
                        seed_actor = (
                            _pick_autopilot_actor(accounts, "flow_walker", healthy_actors=healthy_actors) or None
                        )
                        live_routes_exp = await asyncio.to_thread(
                            _try_crawl_live_ui_routes,
                            cfg_exp,
                            target_surface_code,
                            seed_actor,
                        )

                    missions = _plan_exploration_missions(
                        project_id,
                        cfg_exp,
                        accounts,
                        personas,
                        effective_exp_options,
                        code_map_exp,
                        knowledge_docs_exp,
                        rules_exp,
                        surface_code=target_surface_code,
                        healthy_actors=healthy_actors,
                        live_routes=live_routes_exp,
                    )

                    raw_conc = options.get("exploration_concurrency")
                    if deep_mode:
                        base_conc = max(3, int(raw_conc or 3))
                    else:
                        base_conc = int(raw_conc or (3 if len(missions) > 4 else 2))
                    exp_concurrency = max(1, min(4, base_conc))
                    exp_sem = asyncio.Semaphore(exp_concurrency)
                    area_missions_cnt = sum(1 for m in missions if m.get("area_key"))
                    mode_desc = (
                        f"{len(missions)} 个功能域分片会话（并发={exp_concurrency}）"
                        if area_missions_cnt > 0
                        else f"{len(missions)} 个角色人设（{', '.join(m['persona'] for m in missions)}）"
                    )
                    _update_stage(
                        6,
                        "running",
                        f"正在并发执行灰盒自主探索：{mode_desc}…",
                    )

                    async def _run_one_mission(m_idx: int, mission: dict[str, Any]) -> tuple[str, str, str | None]:
                        persona = str(mission["persona"])
                        actor_alias = str(mission.get("actor") or "")
                        m_start_path = str(mission.get("start_path") or "/")
                        p_title = str(mission.get("title") or f"[全自动] {_AUTOPILOT_PERSONA_TITLES.get(persona, persona)}")
                        p_charter = str(mission.get("charter") or _get_persona_prompt_text(persona))
                        area_label = str(mission.get("area_name") or persona)
                        exp_child_id = _create_child_task(
                            "exploration",
                            {
                                "manifest_id": manifest_id,
                                "persona": persona,
                                "area_key": mission.get("area_key") or "",
                                "area_name": mission.get("area_name") or "",
                                "surface_code": target_surface_code,
                                "actor": actor_alias,
                                "start_path": m_start_path,
                                "max_steps": max_steps,
                                "deep_mode": deep_mode,
                                "include_a11y_audit": include_a11y_audit,
                            },
                            created_by,
                        )
                        with session_scope() as db_es:
                            crow = db_es.get(AgentTaskRow, exp_child_id, with_for_update=True)
                            if not crow or crow.status != "running":
                                raise asyncio.CancelledError()
                            es_row = ExplorationSessionRow(
                                project_id=project_id,
                                version_id=resolved_version_id,
                                requirement_id=None,
                                title=p_title[:200],
                                charter=p_charter,
                                persona=persona,
                                surface_code=target_surface_code,
                                actor=actor_alias,
                                start_path=m_start_path,
                                max_steps=max_steps,
                                allow_destructive=False,
                                status="running",
                                model=model or "",
                                task_id=exp_child_id,
                                created_by=created_by,
                            )
                            db_es.add(es_row)
                            db_es.flush()
                            session_id = es_row.id
                            crow.payload = {**(crow.payload or {}), "session_id": session_id}

                        warn_msg: str | None = None
                        async with exp_sem:
                            _update_stage(
                                6,
                                "running",
                                f"正在执行灰盒自主探索 [{m_idx}/{len(missions)}]（{area_label}，路由 {m_start_path}，人设 {persona}，账号 {actor_alias or '匿名'}）…",
                                child_task_id=exp_child_id,
                            )
                            try:
                                exp_call_kwargs: dict[str, Any] = {}
                                with contextlib.suppress(TypeError, ValueError):
                                    if "include_a11y_audit" in inspect.signature(_wf_exploration.run_exploration).parameters:
                                        exp_call_kwargs["include_a11y_audit"] = include_a11y_audit
                                exp_status, _exp_res, exp_err = await _run_child_stage(
                                    task_id,
                                    "exploration_and_report",
                                    f"{stages[6]['label']}·{area_label}",
                                    exp_child_id,
                                    _wf_exploration.run_exploration(exp_child_id, session_id, model, **exp_call_kwargs),
                                    stage_index=7,
                                    project_id=project_id,
                                    version_id=resolved_version_id,
                                )
                                if exp_status != "completed":
                                    warn_msg = f"{area_label}({persona}): {exp_err or exp_status}"
                            except Exception as exc:  # noqa: BLE001
                                warn_msg = f"{area_label}({persona}): {type(exc).__name__}: {exc}"
                        return exp_child_id, session_id, warn_msg

                    exp_results = await asyncio.gather(
                        *(_run_one_mission(idx, m) for idx, m in enumerate(missions, 1))
                    )
                    for exp_child_id, session_id, warn_msg in exp_results:
                        exploration_child_ids.append(exp_child_id)
                        exploration_session_ids.append(session_id)
                        if warn_msg:
                            exploration_warnings.append(warn_msg)

                    if exploration_warnings:
                        exploration_sub_status = "warning"
                        exploration_note = (
                            f"已执行 {len(exploration_session_ids)} 次浏览器探索，"
                            f"部分存在告警（不影响报告生成）：{'; '.join(exploration_warnings)[:160]}"
                        )
                    else:
                        exploration_sub_status = "completed"
                        exploration_note = (
                            f"已完成 {len(exploration_session_ids)} 个功能域分片会话的灰盒浏览器探索"
                            if area_missions_cnt > 0
                            else f"已完成 {len(exploration_session_ids)} 个角色人设的灰盒浏览器探索"
                        )
        else:
            exploration_sub_status = "skipped"
            exploration_note = "已按配置跳过浏览器自主探索"

        # 7b: 版本测试报告生成
        report_note = ""
        if options.get("generate_report", True):
            with session_scope() as db:
                proj = db.get(ProjectRow, project_id)
                ver = db.get(VersionRow, resolved_version_id)
                if proj and ver:
                    tpl = db.scalar(
                        select(ReportTemplateRow)
                        .where((ReportTemplateRow.project_id == project_id) | (ReportTemplateRow.project_id.is_(None)))
                        .order_by(ReportTemplateRow.project_id.desc(), ReportTemplateRow.is_default.desc())
                    )
                    md_text, html_text, stats = render_version_report(
                        db,
                        proj,
                        ver,
                        tpl.template_md if tpl else None,
                        manifest_id=manifest_id,
                        build_id=build_id or None,
                        environment=environment or None,
                    )
                    rep = TestReportRow(
                        project_id=project_id,
                        version_id=resolved_version_id,
                        template_id=tpl.id if tpl else None,
                        title=f"{proj.name} · {ver.name} 全自动 AI 测试报告",
                        content_md=md_text,
                        content_html=html_text,
                        stats=stats,
                        created_by=created_by,
                    )
                    db.add(rep)
                    db.flush()
                    report_id = rep.id
                    gate_info = (stats or {}).get("gate") or {}
                    report_quality_score = gate_info.get("quality_score")
                    report_gate_decision = str(gate_info.get("decision") or "")
            if report_id:
                score_display = "未评估" if report_quality_score is None else str(report_quality_score)
                emit_task_event(
                    task_id,
                    "report_generated",
                    f"已自动生成版本测试报告（评分 {score_display} / 门禁 {report_gate_decision}）",
                    {
                        "report_id": report_id,
                        "quality_score": report_quality_score,
                        "gate_decision": report_gate_decision,
                        "scope_level": scope_level,
                    },
                )
                report_note = f"已生成版本测试报告（质量评分 {score_display}，门禁 {report_gate_decision}）"
        else:
            report_note = "已按配置跳过版本测试报告生成"

        stage7_parts = [p for p in (exploration_note, report_note) if p]
        if exploration_sub_status == "warning":
            stage7_status = "warning"
        elif not options.get("run_exploration", True) and not options.get("generate_report", True):
            stage7_status = "skipped"
        else:
            stage7_status = "completed"

        _update_stage(
            6,
            stage7_status,
            "；".join(stage7_parts),
            child_task_id=exploration_child_ids[-1] if exploration_child_ids else None,
            metrics={
                "exploration_status": exploration_sub_status,
                "exploration_note": exploration_note,
                "exploration_session_ids": exploration_session_ids,
                "exploration_warnings": exploration_warnings,
                "report_id": report_id,
                "quality_score": report_quality_score,
                "gate_decision": report_gate_decision,
            },
        )

        # ---- 聚合全链路遥测与资产计数并结束主任务
        telemetry = _aggregate_child_telemetry(child_task_ids, fallback_model=master_alias)
        counts = _collect_autopilot_counts(project_id, resolved_version_id, exploration_session_ids)
        final_live_progress = {
            "stage_index": len(stages),
            "stage_key": stages[-1]["key"],
            "label": stages[-1]["label"],
            "latest_message": f"[{len(stages)}/{len(stages)}] 全自动 AI 测试流水线已完成",
            "event_type": "done",
            "counts": {
                "cases": counts.get("cases_total", 0),
                "scripts": counts.get("scripts", 0),
                "defects": counts.get("defects", 0),
            },
            "updated_at": datetime.now(UTC).isoformat(),
        }
        completion = scope_completion({})
        if manifest_id:
            with session_scope() as db:
                manifest = db.get(RunManifestRow, manifest_id)
                if manifest:
                    completion = scope_completion(manifest.summary or {}) if start == 7 else finalize_manifest(db, manifest)

        stage_timings_ms["total"] = int((time.monotonic() - started_mono) * 1000)
        final_result: dict[str, Any] = {
            "resume_from": resume_from,
            "from_stage": start,
            "version_id": resolved_version_id,
            "version_name": version_name,
            "manifest_id": manifest_id,
            "scope_id": manifest_id,
            "scope_level": scope_level,
            "scope_completion": completion,
            "build_id": build_id,
            "environment": environment,
            "stages": _stages_snapshot(),
            "child_task_ids": child_task_ids,
            "counts": counts,
            "live_progress": final_live_progress,
            "run_id": run_id,
            "smoke_run_id": smoke_run_id,
            "ttfr_ms": ttfr_ms,
            "timings_ms": stage_timings_ms,
            "budget_exhausted": budget_exhausted,
            "report_id": report_id,
            "exploration_session_ids": exploration_session_ids,
            "exploration_status": exploration_sub_status,
            "quality_score": report_quality_score,
            "gate_decision": report_gate_decision,
            **({"coverage": stage3_coverage} if stage3_coverage else {}),
            "agent_telemetry": telemetry,
        }
        _finish_task(task_id, "completed", final_result)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        telemetry = _aggregate_child_telemetry(child_task_ids, fallback_model=master_alias)
        counts = (
            _collect_autopilot_counts(project_id, resolved_version_id, exploration_session_ids)
            if resolved_version_id
            else {}
        )
        _finish_task(
            task_id,
            "failed",
            {
                "version_id": resolved_version_id,
                "version_name": version_name,
                "manifest_id": manifest_id,
                "scope_id": manifest_id,
                "scope_level": scope_level,
                "build_id": build_id,
                "environment": environment,
                "stages": _stages_snapshot(),
                "child_task_ids": child_task_ids,
                "counts": counts,
                "run_id": run_id,
                "report_id": report_id,
                "exploration_session_ids": exploration_session_ids,
                "exploration_status": exploration_sub_status,
                "agent_telemetry": telemetry,
            },
            error=f"{type(exc).__name__}: {exc}",
        )


run_project_autopilot = run_full_auto_pipeline

