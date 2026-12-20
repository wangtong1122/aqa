"""跨阶段缺陷去重（3-in-1 根因归并）、需求-源码冲突提单、越权差分自动沉淀与 Trace 不变量抽取。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.common import clip_str
from aqa.config import ProjectConfig, RuntimeSettings
from aqa.coordination.dedup import ensure_execution_available
from aqa.db.session import session_scope
from aqa.db.tables import (
    AgentTaskRow,
    DefectCaseLinkRow,
    DefectObservationRow,
    DefectRow,
    DefectVerificationRow,
    RunManifestItemRow,
    TestCaseRow,
    TestResultRow,
    TestRunRow,
    VersionRow,
)
from aqa.models import normalize_expectation_id
from aqa.quality_gates import create_run_manifest, refresh_manifest_summary, select_executable_scripts
from aqa.security.diff_replay import run_cross_actor_replay
from aqa.workflows.runtime_bridge import (
    _next_code,
    emit_task_event,
)

_DEFECT_SEV_RANK = {"critical": 4, "major": 3, "minor": 2, "trivial": 1}

_DEFECT_GENERIC_ANCHORS = {
    "/",
    "/api",
    "/rest",
    "/v1",
    "/v2",
    "/v3",
    "/api/v1",
    "/api/v2",
    "/api/v3",
    "/rest/v1",
    "/rest/v2",
    "/rest/v3",
    "/rest/user",
    "/rest/admin",
    "/api/auth",
    "/api/v1/auth",
}

_DEFECT_NON_API_PATH_PREFIXES = (
    "/docs/",
    "/requirements/",
    "/rules/",
    "/specs/",
    "/tests/",
    "/static/",
    "/assets/",
    "/public/",
    "/dist/",
    "/build/",
    "/sessions/",
    "/runs/",
    "/artifacts/",
    "/explorations/",
    "/storage/",
)

_DEFECT_AUTH_SETUP_ENDPOINTS = {
    "/login",
    "/signin",
    "/sign-in",
    "/user/login",
    "/users/login",
    "/rest/user/login",
    "/api/login",
    "/auth/login",
    "/api/auth/login",
    "/api/users/login",
    "/oauth/token",
    "/api/token",
}

_DEFECT_GENERIC_SOURCE_FILE_STEMS = {
    "server",
    "app",
    "application",
    "index",
    "main",
    "routes",
    "router",
    "urls",
    "wsgi",
    "asgi",
    "manage",
    "bootstrap",
    "startup",
    "program",
    "init",
    "__init__",
    "config",
    "settings",
    "constants",
    "types",
    "interfaces",
    "schemas",
    "utils",
    "util",
    "helpers",
    "helper",
    "common",
    "shared",
    "base",
    "middleware",
    "middlewares",
    "logger",
    "logging",
    "db",
    "database",
    "client",
}

_DEFECT_HANDLER_DIRS = {
    "routes",
    "routers",
    "controllers",
    "handlers",
    "endpoints",
    "views",
    "pages",
    "resources",
}

_DEFECT_SHARED_INFRA_DIRS = {
    "lib",
    "libs",
    "models",
    "model",
    "entities",
    "entity",
    "middleware",
    "middlewares",
    "utils",
    "util",
    "helpers",
    "helper",
    "common",
    "shared",
    "core",
    "config",
    "configs",
    "data",
    "db",
}

_DEFECT_VENDOR_PATH_SEGMENTS = (
    "node_modules/",
    "site-packages/",
    "dist-packages/",
    ".venv/",
    "venv/",
    "vendor/",
)

_DEFECT_OS_PATH_PREFIXES = (
    "/users/",
    "/home/",
    "/var/",
    "/tmp/",
    "/etc/",
    "/usr/",
    "/opt/",
    "/private/",
    "/library/",
    "/system/",
    "/applications/",
    "/volumes/",
    "/evidence/",
    "/screenshots/",
)

_DEFECT_STATIC_ASSET_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".css",
    ".woff",
    ".woff2",
    ".ttf",
    ".map",
    ".jsonl",
    ".zip",
    ".log",
    ".pdf",
    ".txt",
    ".har",
)

_DEFECT_SOURCE_FILE_EXTS = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".java",
    ".go",
    ".rb",
    ".php",
    ".cs",
    ".rs",
    ".vue",
    ".kt",
    ".scala",
)

_RE_DEFECT_URL = re.compile(r"https?://[^\s\"'`<>()\[\]{},;，；（）【】]+", re.IGNORECASE)
_RE_DEFECT_HASH_ROUTE = re.compile(r"(?:#|/#)(/[a-zA-Z0-9_\-./:{}<>]+)")
_RE_DEFECT_API_PATH = re.compile(r"(?<![a-zA-Z0-9_.-])(/[a-zA-Z0-9_\-.:{}<>]+(?:/[a-zA-Z0-9_\-.:{}<>]+)*)")
_RE_DEFECT_SOURCE_FILE = re.compile(
    r"(?<![a-zA-Z0-9_.-])([a-zA-Z0-9_.\-]+(?:/[a-zA-Z0-9_.\-]+)*\.(?:py|ts|tsx|js|jsx|mjs|cjs|java|go|rb|php|cs|rs|vue|kt|scala))"
    r"(?![A-Za-z0-9_])"
    r"(?::\d+(?:[-:]\d+)?|#L\d+(?:-L?\d+)?)?"
    r"(?!(?:[A-Za-z0-9_-]|\.[A-Za-z0-9_]))",
    re.IGNORECASE,
)
_RE_DEFECT_UUID_SEG = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_RE_DEFECT_HEX24_SEG = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)
_RE_DEFECT_PARAM_SEG = re.compile(r"^(?:\{[^/}]+\}|:[a-zA-Z_][a-zA-Z0-9_]*|<[^/>]+>|\d+)$")
_RE_DEFECT_HTTP_500 = re.compile(r"(?<![0-9])500(?![0-9]|ms|元|块|px)", re.IGNORECASE)

_DEFECT_BUCKET_RULES: list[tuple[str, tuple[str, ...]]] = [
    (
        "auth_idor",
        (
            "越权",
            "idor",
            "bola",
            "bfla",
            "bopla",
            "未授权",
            "mass assignment",
            "角色",
            "权限",
            "鉴权",
            "水平越权",
            "垂直越权",
            "跨用户",
            "他人",
            "unauthorized",
            "unauthenticated",
            "privilege",
        ),
    ),
    (
        "amount_balance",
        (
            "负金额",
            "负数",
            "负数量",
            "负值",
            "余额",
            "价格",
            "折扣",
            "优惠券",
            "库存",
            "对账",
            "金额",
            "wallet",
            "coupon",
            "payback",
            "negative",
            "quantity",
            "balance",
            "discount",
            "price",
            "overdraft",
            "超卖",
        ),
    ),
    (
        "server_500",
        (
            "sqlite_error",
            "unhandled",
            "异常",
            "堆栈",
            "traceback",
            "internal server error",
            "http 500",
            "status 500",
            "status=500",
            "502",
            "503",
        ),
    ),
    (
        "state_logic",
        (
            "状态流转",
            "幂等",
            "并发",
            "竞态",
            "会员升级",
            "deluxe",
            "race",
            "idempoten",
            "toctou",
            "重复提交",
            "重复下单",
            "状态机",
            "membership",
        ),
    ),
    (
        "ui_ux",
        (
            "白屏",
            "控制台报错",
            "破图",
            "溢出",
            "hydration",
            "console error",
            "console_error",
            "pageerror",
            "broken image",
            "布局错乱",
        ),
    ),
]


_DEFECT_SINGLE_SEG_NON_ROUTES = {
    "api",
    "rest",
    "graphql",
    "v1",
    "v2",
    "v3",
    "{id}",
    "http",
    "https",
    "ws",
    "wss",
    "src",
    "lib",
    "pkg",
    "cmd",
    "bin",
    "dev",
    "proc",
    "sys",
    "etc",
    "var",
    "tmp",
    "usr",
    "opt",
    "mnt",
    "srv",
    "run",
    "runs",
    "sessions",
    "artifacts",
    "evidence",
    "storage",
    "explorations",
    "screenshots",
    "tests",
    "test",
    "docs",
    "doc",
    "rules",
    "specs",
    "requirements",
    "static",
    "assets",
    "public",
    "dist",
    "build",
    "vendor",
    "node_modules",
    "true",
    "false",
    "null",
    "none",
    "undefined",
    "nan",
}

_RUNTIME_TRACE_PREFIXES = (
    "exploration:",
    "run:",
    "sessions/",
    "runs/",
    "artifacts/",
    "evidence/",
    "explorations/",
    "storage/",
    "screenshots/",
)

_RUNTIME_TRACE_SUFFIXES = (
    "http.jsonl",
    "console.jsonl",
    "steps.jsonl",
    "screenshot.png",
)

_RUNTIME_TRACE_DIR_SEGMENTS = (
    "/explorations/",
    "/sessions/",
    "/runs/",
    "/artifacts/",
    "/screenshots/",
)

_RE_RUNTIME_TRACE_TOKEN = re.compile(
    r"(?:exploration|run):[^\s\"'`<>()\[\]{},;，；（）【】]+",
    re.IGNORECASE,
)


def _is_runtime_trace_path(raw: str) -> bool:
    low = (raw or "").strip().strip("\"'`.,;:()[]{}<>，。；：（）【】").lower()
    if not low:
        return False
    low_clean = low.split("?", 1)[0].split("#", 1)[0].removeprefix("./")
    no_slash = low_clean.lstrip("/")
    if no_slash.startswith(_RUNTIME_TRACE_PREFIXES):
        return True
    if any(seg in low_clean for seg in _RUNTIME_TRACE_DIR_SEGMENTS):
        return True
    return low_clean.endswith(_RUNTIME_TRACE_SUFFIXES)


def _normalize_api_or_route_anchor(raw: str) -> str | None:
    s = (raw or "").strip().strip("\"'`.,;:()[]{}<>，。；：（）【】")
    if not s or _is_runtime_trace_path(s):
        return None
    if s.startswith(("http://", "https://")):
        parsed = urlsplit(s)
        if parsed.fragment and parsed.fragment.startswith("/"):
            s = parsed.fragment
        else:
            s = parsed.path or ""
    s = s.split("?", 1)[0]
    if "#" in s:
        before_hash, after_hash = s.split("#", 1)
        s = after_hash if after_hash.startswith("/") else before_hash
    s = s.strip().rstrip("/")
    if not s.startswith("/"):
        return None
    low = s.lower()
    if _is_runtime_trace_path(low):
        return None
    if any(low.startswith(pref) for pref in _DEFECT_OS_PATH_PREFIXES):
        return None
    if any(low.startswith(pref) for pref in _DEFECT_NON_API_PATH_PREFIXES):
        return None
    if any(seg in low for seg in _DEFECT_VENDOR_PATH_SEGMENTS):
        return None
    low_no_line = re.sub(r"(?::\d+(?:[-:]\d+)?|#l\d+(?:-l?\d+)?)$", "", low)
    if any(low_no_line.endswith(ext) for ext in _DEFECT_STATIC_ASSET_EXTS):
        return None
    if any(low_no_line.endswith(ext) for ext in _DEFECT_SOURCE_FILE_EXTS):
        return None
    parts: list[str] = []
    for seg in low.split("/"):
        if not seg:
            continue
        if _RE_DEFECT_PARAM_SEG.match(seg) or _RE_DEFECT_UUID_SEG.match(seg) or _RE_DEFECT_HEX24_SEG.match(seg):
            parts.append("{id}")
        else:
            parts.append(seg)
    if not parts:
        return None
    if len(parts) == 1:
        seg0 = parts[0]
        if seg0 in _DEFECT_SINGLE_SEG_NON_ROUTES or not re.match(r"^[a-z][a-z0-9_-]{2,48}$", seg0):
            return None
        norm = "/" + seg0
        return None if norm in _DEFECT_GENERIC_ANCHORS else norm
    if not any(p not in ("api", "rest", "v1", "v2", "v3", "{id}") for p in parts):
        return None
    norm = "/" + "/".join(parts)
    if len(norm) < 5 or norm in _DEFECT_GENERIC_ANCHORS:
        return None
    return norm


def _normalize_source_file_anchor(raw: str) -> str | None:
    s = (raw or "").strip().strip("\"'`.,;:()[]{}<>，。；：（）【】")
    if not s or _is_runtime_trace_path(s):
        return None
    # Strip optional repo_name: prefix (e.g. "repo-be:routes/order.ts:18") ONLY when not a runtime trace prefix
    if ":" in s and not s.lower().startswith(("exploration:", "run:", "http:", "https:")):
        prefix_part, rest_part = s.split(":", 1)
        if rest_part and not rest_part[0].isdigit() and "/" not in prefix_part and "." not in prefix_part:
            s = rest_part
    if _is_runtime_trace_path(s):
        return None
    s = re.sub(r"(?::\d+(?:[-:]\d+)?|#L\d+(?:-L?\d+)?)$", "", s, flags=re.IGNORECASE)
    s = s.split("?", 1)[0].split("#", 1)[0].strip()
    s = s.removeprefix("./")
    low = s.lower().lstrip("/")
    if not low or len(low) < 6 or _is_runtime_trace_path(low):
        return None
    if any(low.startswith(pref.lstrip("/")) for pref in _DEFECT_OS_PATH_PREFIXES):
        return None
    if any(seg in low for seg in _DEFECT_VENDOR_PATH_SEGMENTS):
        return None
    if low.startswith(("evidence/", "tests/", "sessions/", "runs/", "artifacts/", "explorations/", "storage/")):
        return None
    if low.endswith(_RUNTIME_TRACE_SUFFIXES):
        return None
    base = low.rsplit("/", 1)[-1]
    if (
        base.startswith("test_")
        or base == "conftest.py"
        or ".test." in base
        or ".spec." in base
        or base.endswith(("_test.py", "_test.go", "_test.ts", "_test.js"))
    ):
        return None
    if not any(low.endswith(ext) for ext in _DEFECT_SOURCE_FILE_EXTS):
        return None
    stem = base.split(".", 1)[0]
    if stem in _DEFECT_GENERIC_SOURCE_FILE_STEMS:
        return None
    return low


def _is_shared_infra_file(anchor: str) -> bool:
    parts = [p for p in (anchor or "").lower().split("/") if p]
    if len(parts) <= 1:
        return False
    dir_parts = parts[:-1]
    if any(seg in _DEFECT_HANDLER_DIRS for seg in dir_parts):
        return False
    return any(seg in _DEFECT_SHARED_INFRA_DIRS for seg in dir_parts)


def _effective_endpoint_anchors(anchors: set[str]) -> set[str]:
    eps = {a for a in anchors if a.startswith("/")}
    non_setup = eps - _DEFECT_AUTH_SETUP_ENDPOINTS
    return non_setup if non_setup else eps


_DEFECT_SEMANTIC_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "not",
    "api",
    "rest",
    "http",
    "https",
    "get",
    "post",
    "put",
    "delete",
    "patch",
    "error",
    "bug",
    "issue",
    "spec",
    "conflict",
    "req",
    "res",
    "body",
    "status",
    "code",
    "return",
    "returns",
    "server",
    "client",
    "user",
    "users",
    "data",
    "route",
    "routes",
    "endpoint",
    "file",
    "line",
    "check",
    "missing",
    "接口",
    "源码",
    "需求",
    "冲突",
    "校验",
    "缺失",
    "未校",
    "返回",
    "缺陷",
    "风险",
    "异常",
    "漏洞",
    "问题",
    "实现",
    "逻辑",
    "导致",
    "可能",
    "直接",
    "进行",
    "没有",
    "存在",
    "行为",
    "预期",
    "实际",
    "使用",
    "缺少",
    "发现",
    "探索",
}


def _defect_semantic_tokens(text: str) -> set[str]:
    low = (text or "").lower()
    tokens: set[str] = set()
    for w in re.findall(r"[a-z][a-z0-9_]{2,}", low):
        if w not in _DEFECT_SEMANTIC_STOPWORDS:
            tokens.add(w)
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", low):
        for i in range(len(seg) - 1):
            bg = seg[i : i + 2]
            if bg not in _DEFECT_SEMANTIC_STOPWORDS:
                tokens.add(bg)
    return tokens


def _semantic_token_overlap_count(text_a: str, text_b: str) -> int:
    ta = _defect_semantic_tokens(text_a)
    tb = _defect_semantic_tokens(text_b)
    if not ta or not tb:
        return 0
    return len(ta & tb)


def _keyword_matches_text(kw: str, text: str) -> bool:
    if kw.isascii() and kw.replace("_", "").isalnum():
        if kw == "idempoten":
            return re.search(r"(?<![a-z])idempoten", text) is not None
        return re.search(rf"(?<![a-z]){re.escape(kw)}(?![a-z])", text) is not None
    return kw in text


def _score_defect_bucket(text: str) -> str | None:
    low = (text or "").lower()
    if not low.strip():
        return None
    best_bucket: str | None = None
    best_score = 0
    for bucket, keywords in _DEFECT_BUCKET_RULES:
        score = sum(1 for kw in keywords if _keyword_matches_text(kw, low))
        if bucket == "server_500" and _RE_DEFECT_HTTP_500.search(low):
            score += 1
        if score > best_score:
            best_score = score
            best_bucket = bucket
    return best_bucket


_SYMPTOM_A11Y_RE = re.compile(
    r"(?:contrast|对比度|wcag|a11y|无障碍|aria-label|aria-labelledby|"
    r"missing\s+(?:form\s+)?label|lacks?\s+(?:associated\s+)?<?label>?|"
    r"缺少\s*label|缺失\s*label|缺少标签|缺失关联标签|"
    r"missing\s+(?:img\s+)?alt\b|lacks?\s+alt\b|缺少\s*alt|缺失\s*alt|"
    r"fieldset|ungrouped|role=['\"]?group|读屏|screen\s*reader)",
    re.IGNORECASE,
)
_SYMPTOM_BROKEN_IMAGE_RE = re.compile(
    r"(?:broken[\s_-]*image|broken[\s_-]*asset|naturalwidth\s*===?\s*0|"
    r"hidden[\s_-]*card[\s_-]*image|破图|图片加载失败|图片无法显示|图像破损|图片被隐藏|"
    r"image\s+(?:fails?\s+to\s+load|not\s+loading|is\s+broken|unexpectedly\s+hidden))",
    re.IGNORECASE,
)
_SYMPTOM_RESPONSIVE_RE = re.compile(
    r"(?:responsive|响应式|390x844|mobile\s+viewport|移动端视口|"
    r"horizontal\s+overflow|横向溢出|横向滚动|scrollwidth|area\s+collision|"
    r"element[\s_-]*overlap|控件碰撞|控件重叠|矩形重叠|文字溢出遮挡|布局错乱|text[\s_-]*truncation)",
    re.IGNORECASE,
)
_SYMPTOM_TYPO_COPY_RE = re.compile(
    r"(?:typo|misspell|spelling|拼写错误|拼写|错别字|文案错误|语法错误|grammar|"
    r"pluralization|单复数|double[\s_-]*punctuation|标点重复|"
    r"empty\s+(?:button|link|interactive|control|text)|empty_control|空按钮|无文本按钮|空链接)",
    re.IGNORECASE,
)
_SYMPTOM_AUTH_SECURITY_RE = re.compile(
    r"(?:\bidor\b|\bbola\b|\bbfla\b|\bbopla\b|\bxss\b|\bsqli\b|sql\s+injection|\bcsrf\b|\bssrf\b|"
    r"越权|未授权|权限绕过|鉴权缺失|unauthorized|unauthenticated|privilege\s+escalation|"
    r"mass\s+assignment|敏感字段|敏感信息泄露|password\s+hash|跨用户钱包|跨用户)",
    re.IGNORECASE,
)
_SYMPTOM_EXPLICIT_FUNCTIONAL_RE = re.compile(
    r"(?:\b50[023]\b|\b40[045]\b|\b422\b|internal\s+server\s+error|syntaxerror|traceback|"
    r"validation|校验|保存|提交|回读|filter|筛选|sort|排序|金额|总价|余额|quantity|数量|负数|"
    r"upload|上传|missing\s+value|\bundefined\b|\bnan\b|\[object\s+object\]|not\s+found|并发|竞态|状态)",
    re.IGNORECASE,
)


def _classify_defect_symptom_class(title: str, defect_type: str = "", actual: str = "") -> str:
    """将缺陷按表征分类为 6 个互斥症状域，防止同页面的破图/拼写/对比度/无障碍标签/响应式/业务逻辑缺陷误归并。"""
    head = f"{title or ''} {defect_type or ''}".strip()
    for probe in (head, actual or ""):
        if not probe:
            continue
        if probe is not head and _SYMPTOM_EXPLICIT_FUNCTIONAL_RE.search(head):
            return "functional_logic"
        if _SYMPTOM_A11Y_RE.search(probe):
            return "a11y_contrast_or_label"
        if _SYMPTOM_BROKEN_IMAGE_RE.search(probe):
            return "broken_image"
        if _SYMPTOM_RESPONSIVE_RE.search(probe):
            return "responsive_layout"
        if _SYMPTOM_TYPO_COPY_RE.search(probe):
            return "typo_or_copy"
        if _SYMPTOM_AUTH_SECURITY_RE.search(probe):
            return "auth_security"
        if probe is head and _SYMPTOM_EXPLICIT_FUNCTIONAL_RE.search(head):
            return "functional_logic"
    return "functional_logic"


def _classify_a11y_subtype(title: str, defect_type: str = "", actual: str = "") -> str | None:
    blob = f"{title or ''} {defect_type or ''} {actual or ''}".lower()
    if "contrast" in blob or "对比度" in blob:
        return "contrast"
    if re.search(r"(?:missing|lacks?|缺少|缺失)\s*(?:img\s*)?alt\b", blob):
        return "missing_alt"
    if "fieldset" in blob or "ungrouped" in blob or 'role="group"' in blob or "role='group'" in blob:
        return "ungrouped"
    if "label" in blob or "标签" in blob:
        return "missing_label"
    return None


def _is_backend_api_anchor(anchor: str) -> bool:
    return (anchor or "").startswith(("/api/", "/rest/", "/graphql", "/v1/", "/v2/", "/v3/"))


def _non_route_semantic_token_overlap(text_a: str, text_b: str, route_anchors: set[str]) -> int:
    route_words: set[str] = set()
    for ra in route_anchors:
        for seg in ra.strip("/").split("/"):
            clean_seg = seg.strip("{}").lower()
            if clean_seg:
                route_words.add(clean_seg)
    ta = _defect_semantic_tokens(text_a) - route_words
    tb = _defect_semantic_tokens(text_b) - route_words
    if not ta or not tb:
        return 0
    return len(ta & tb)


def _extract_defect_root_signature(
    title: str,
    defect_type: str,
    steps: list[Any],
    actual: str,
    root_cause: str,
    evidence: list[str],
    trace: dict[str, Any] | None = None,
) -> tuple[set[str], str]:
    """提取缺陷的标准化根因锚点集合（API 路径 / 前端路由 / 源码文件）及粗粒度根因桶。"""
    anchors: set[str] = set()
    bare_single_seg_routes: set[str] = set()
    steps_parts = [str(s) for s in (steps or []) if s]
    ev_parts = [str(e) for e in (evidence or []) if e]
    anchor_ev_parts = [
        e
        for e in ev_parts
        if not e.strip().lower().startswith(("doc:", "rule:", "req:", "requirement:"))
        and not _is_runtime_trace_path(e)
    ]

    tagged_chunks: list[tuple[str, bool]] = [
        (title or "", True),
        (defect_type or "", False),
        (actual or "", False),
        (root_cause or "", False),
        *((sp, False) for sp in steps_parts),
        *((ep, False) for ep in anchor_ev_parts),
    ]

    if isinstance(trace, dict):
        for key in ("api_endpoints", "code_refs"):
            vals = trace.get(key)
            if isinstance(vals, list):
                tagged_chunks.extend((str(v), True) for v in vals if v)
            elif isinstance(vals, str) and vals.strip():
                tagged_chunks.append((vals, True))

    for chunk, is_primary_route_ctx in tagged_chunks:
        if not chunk:
            continue
        sanitized = _RE_RUNTIME_TRACE_TOKEN.sub(" ", chunk)

        # 1. Strip scheme/host from full URLs first so host segments do not pollute relative parsing
        def _consume_url(m: re.Match[str]) -> str:
            raw_u = m.group(0).rstrip(".,;:)]}'\"")
            parsed = urlsplit(raw_u)
            if parsed.fragment and parsed.fragment.startswith("/"):
                fa = _normalize_api_or_route_anchor(parsed.fragment)
                if fa:
                    anchors.add(fa)
            elif parsed.path:
                a = _normalize_api_or_route_anchor(parsed.path)
                if a:
                    anchors.add(a)
            return " "

        cleaned = _RE_DEFECT_URL.sub(_consume_url, sanitized)

        # 2. Hash routes such as /#/checkout, /#/contact, /#/administration, or #/basket/6
        def _consume_hash(m: re.Match[str]) -> str:
            ha = _normalize_api_or_route_anchor(m.group(1))
            if ha:
                anchors.add(ha)
            return " "

        cleaned = _RE_DEFECT_HASH_ROUTE.sub(_consume_hash, cleaned)

        # 3. API / frontend route paths
        for pm in _RE_DEFECT_API_PATH.finditer(cleaned):
            raw_p = pm.group(1)
            if _is_runtime_trace_path(raw_p):
                continue
            pa = _normalize_api_or_route_anchor(raw_p)
            if not pa:
                continue
            if pa.count("/") >= 2 or is_primary_route_ctx:
                anchors.add(pa)
            else:
                bare_single_seg_routes.add(pa)

        # 4. Source file references (e.g., routes/order.ts#L12, src/controllers/basket.py:42)
        for sm in _RE_DEFECT_SOURCE_FILE.finditer(cleaned):
            raw_sf = sm.group(1)
            if _is_runtime_trace_path(raw_sf):
                continue
            sa = _normalize_source_file_anchor(raw_sf)
            if sa:
                anchors.add(sa)

    if bare_single_seg_routes and not any(_is_backend_api_anchor(a) and a.count("/") >= 2 for a in anchors):
        anchors.update(bare_single_seg_routes)

    bucket = (
        _score_defect_bucket(f"{title or ''} {defect_type or ''}")
        or _score_defect_bucket(f"{root_cause or ''} {actual or ''}")
        or _score_defect_bucket(f"{' '.join(steps_parts)} {' '.join(ev_parts)}")
        or "general"
    )
    return anchors, bucket


def _find_cross_stage_duplicate_defect(
    db: Session,
    project_id: str,
    version_id: str | None,
    anchors: set[str],
    bucket: str,
    norm_title: str,
    *,
    incoming_source_kind: str = "",
    incoming_defect_type: str = "",
    incoming_actual: str = "",
) -> DefectRow | None:
    """跨阶段根因去重检索：规范化标题精确命中，或同具体端点/业务模块锚点 + 兼容症状类与根因桶命中（严禁不同页面路由、不同症状类或泛型文件误归并）。"""
    stmt = (
        select(DefectRow)
        .where(
            DefectRow.project_id == project_id,
            DefectRow.status.notin_(("closed", "rejected_fp")),
        )
        .order_by(DefectRow.created_at.asc())
    )
    if version_id:
        stmt = stmt.where(DefectRow.version_id == version_id)
    existing_rows = db.scalars(stmt).all()
    if not existing_rows:
        return None

    clean_norm_title = re.sub(r"\s+", " ", (norm_title or "").strip().lower())
    if clean_norm_title:
        for row in existing_rows:
            if re.sub(r"\s+", " ", (row.title or "").strip().lower()) == clean_norm_title:
                return row

    if not anchors:
        return None

    tc_ids = [r.test_case_id for r in existing_rows if r.test_case_id]
    tc_traces: dict[str, dict[str, Any]] = {}
    if tc_ids:
        for tc in db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(tc_ids))).all():
            if isinstance(tc.trace, dict):
                tc_traces[tc.id] = tc.trace

    in_eff_ep = _effective_endpoint_anchors(anchors)
    in_files = {a for a in anchors if not a.startswith("/")}
    in_spec_files = {f for f in in_files if not _is_shared_infra_file(f)}
    in_infra_files = in_files - in_spec_files
    in_symptom = _classify_defect_symptom_class(norm_title, incoming_defect_type, incoming_actual)
    in_a11y_sub = (
        _classify_a11y_subtype(norm_title, incoming_defect_type, incoming_actual)
        if in_symptom == "a11y_contrast_or_label"
        else None
    )

    best_spec_fallback: DefectRow | None = None
    for row in existing_rows:
        # Symptom Class Hard Veto: never merge clearly different symptom classes even on the same page
        ex_symptom = _classify_defect_symptom_class(row.title or "", row.defect_type or "", row.actual or "")
        if in_symptom != ex_symptom:
            continue
        if in_symptom == "a11y_contrast_or_label":
            ex_a11y_sub = _classify_a11y_subtype(row.title or "", row.defect_type or "", row.actual or "")
            if in_a11y_sub and ex_a11y_sub and in_a11y_sub != ex_a11y_sub:
                continue

        ex_anchors, ex_bucket = _extract_defect_root_signature(
            row.title or "",
            row.defect_type or "",
            list(row.steps or []),
            row.actual or "",
            row.root_cause or "",
            list(row.evidence or []),
            trace=tc_traces.get(row.test_case_id or ""),
        )
        ex_eff_ep = _effective_endpoint_anchors(ex_anchors)
        ex_files = {a for a in ex_anchors if not a.startswith("/")}
        ex_spec_files = {f for f in ex_files if not _is_shared_infra_file(f)}
        ex_infra_files = ex_files - ex_spec_files

        # Hard veto 1: both defects name concrete API/UI route anchors and they are completely disjoint.
        if in_eff_ep and ex_eff_ep and not (in_eff_ep & ex_eff_ep):
            continue

        shared_ep = in_eff_ep & ex_eff_ep
        shared_spec_files = in_spec_files & ex_spec_files
        shared_infra_files = in_infra_files & ex_infra_files

        # Hard veto 2: require a shared specific endpoint or module/route file; shared infra files
        # (e.g. lib/insecurity.ts, models/user.ts) only qualify when neither defect has any endpoint
        # or specific route file AND both share bucket + meaningful title overlap.
        if not (shared_ep or shared_spec_files):
            if not shared_infra_files or in_eff_ep or ex_eff_ep or in_spec_files or ex_spec_files:
                continue
            if bucket != ex_bucket:
                continue
            if _semantic_token_overlap_count(norm_title, row.title or "") < 2:
                continue

        row_is_spec = (row.source_kind or "") == "spec_conflict"
        inc_is_spec = (incoming_source_kind or "") == "spec_conflict"
        both_spec = row_is_spec and inc_is_spec
        is_spec_vs_dynamic = row_is_spec != inc_is_spec
        has_shared_backend_ep = any(_is_backend_api_anchor(ep) for ep in shared_ep)

        # Same-page UI route guard: two UI/exploration findings sharing only a frontend page route
        # (and no backend API endpoint / source file) must share domain tokens beyond the route name
        # so distinct bugs on the same page never collapse into one ticket.
        if (
            shared_ep
            and not has_shared_backend_ep
            and not shared_spec_files
            and not is_spec_vs_dynamic
        ):
            non_route_overlap = _non_route_semantic_token_overlap(
                f"{norm_title} {incoming_actual}",
                f"{row.title or ''} {row.actual or ''}",
                shared_ep,
            )
            min_overlap = 2 if bucket in ("general", "ui_ux") else 1
            if non_route_overlap < min_overlap:
                continue

        if bucket == ex_bucket:
            if both_spec:
                if bucket == "general":
                    if _semantic_token_overlap_count(norm_title, row.title or "") >= 2:
                        return row
                    continue
                if shared_ep or _semantic_token_overlap_count(norm_title, row.title or "") >= 1:
                    return row
                continue
            if (
                bucket == "general"
                and not shared_ep
                and _semantic_token_overlap_count(norm_title, f"{row.title or ''} {row.actual or ''}") < 2
            ):
                continue
            return row

        # Cross-stage upgrade fallback ONLY between static spec_conflict and dynamic verification,
        # NEVER between two spec_conflicts or two conflicting concrete buckets.
        if (
            is_spec_vs_dynamic
            and (bucket == "general" or ex_bucket == "general")
            and best_spec_fallback is None
            and (
                has_shared_backend_ep
                or _non_route_semantic_token_overlap(
                    f"{norm_title} {incoming_actual}",
                    f"{row.title or ''} {row.actual or ''}",
                    shared_ep,
                )
                >= 2
            )
        ):
            best_spec_fallback = row

    return best_spec_fallback


_find_duplicate_defect = _find_cross_stage_duplicate_defect


def _merge_into_existing_defect(
    existing: DefectRow,
    *,
    severity: str,
    defect_type: str,
    auto_confirm: bool,
    steps: list[Any],
    expected: str,
    actual: str,
    root_cause: str,
    evidence: list[str],
    repro_count: int,
    repro_total: int,
    source_kind: str,
    created_by: dict[str, Any],
    requirement_id: str | None = None,
    test_case_id: str | None = None,
    source_run_id: str | None = None,
    is_verified: bool = False,
) -> DefectRow:
    """将跨阶段命中的同根因缺陷合并升级至已有 DefectRow，保留静/动态双证并记录 merged_sources。"""
    prev_source_kind = existing.source_kind or ""
    if source_run_id:
        existing.source_run_id = source_run_id
    if test_case_id and not existing.test_case_id:
        existing.test_case_id = test_case_id
    if requirement_id and not existing.requirement_id:
        existing.requirement_id = requirement_id
    if _DEFECT_SEV_RANK.get(severity, 0) > _DEFECT_SEV_RANK.get(existing.severity or "", 0):
        existing.severity = severity
    if (existing.defect_type or "") in ("", "其他", "功能/接口缺陷", "需求/源码冲突") and defect_type not in (
        "",
        "其他",
        "需求/源码冲突",
    ):
        existing.defect_type = defect_type[:64]
    is_same_static_merge = prev_source_kind == "spec_conflict" and source_kind == "spec_conflict"
    if root_cause and (
        not (existing.root_cause or "").strip()
        or (not is_same_static_merge and len(root_cause) > len(existing.root_cause or ""))
    ):
        existing.root_cause = root_cause
    if actual and (not existing.actual or (prev_source_kind == "spec_conflict" and source_kind != "spec_conflict")):
        existing.actual = actual[:1200]
    if expected and not existing.expected:
        existing.expected = expected
    if steps and (
        not existing.steps
        or (
            prev_source_kind == "spec_conflict"
            and source_kind != "spec_conflict"
            and existing.steps == ["静态源码审计 / 需求对照发现冲突"]
        )
    ):
        existing.steps = list(steps)

    merged_ev = list(existing.evidence or [])
    for ev in evidence or []:
        if ev and ev not in merged_ev:
            merged_ev.append(ev)
    existing.evidence = merged_ev

    existing.repro_count = max(int(existing.repro_count or 0), int(repro_count or 0))
    existing.repro_total = max(int(existing.repro_total or 0), int(repro_total or 0))

    if prev_source_kind == "spec_conflict" and source_kind and source_kind != "spec_conflict":
        existing.source_kind = source_kind

    if auto_confirm and is_verified and int(existing.repro_count or 0) >= 3 and existing.status == "pending_confirm":
        existing.status = "open"

    cb = dict(existing.created_by or {})
    merged_sources = list(cb.get("merged_sources") or [])
    orig_tag = prev_source_kind or str(cb.get("workflow") or "")
    if orig_tag and orig_tag not in merged_sources:
        merged_sources.append(orig_tag)
    incoming_tag = source_kind or str((created_by or {}).get("workflow") or "")
    if incoming_tag and incoming_tag not in merged_sources:
        merged_sources.append(incoming_tag)
    cb["merged_sources"] = merged_sources
    existing.created_by = cb
    return existing


def _record_spec_conflict(
    *,
    task_id: str,
    project_id: str,
    workflow: str,
    model: str,
    args: dict[str, Any],
    version_id: str | None = None,
    requirement_id: str | None = None,
    collector: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """将需求-源码冲突或源码静态隐患直报为 pending_confirm 缺陷单（source_kind='spec_conflict'），并推送事件。"""
    title = str(args.get("title") or "需求与源码实现冲突").strip()[:300]
    severity = str(args.get("severity") or "major").strip().lower()
    if severity not in ("critical", "major", "minor", "trivial"):
        severity = "major"
    defect_type = str(args.get("defect_type") or args.get("conflict_type") or "需求/源码冲突").strip()[:64]
    expected = str(args.get("expected") or args.get("expected_behavior") or args.get("spec_expectation") or "").strip()
    actual = str(
        args.get("actual")
        or args.get("actual_code_behavior")
        or args.get("actual_behavior")
        or args.get("code_behavior")
        or ""
    ).strip()
    root_cause = str(
        args.get("root_cause")
        or args.get("recommendation")
        or args.get("description")
        or args.get("analysis")
        or ""
    ).strip()

    evidence: list[str] = []
    for list_key in ("evidence", "code_refs", "doc_refs"):
        raw_ev = args.get(list_key)
        if isinstance(raw_ev, str):
            sx = raw_ev.strip()
            if sx and sx not in evidence:
                evidence.append(sx)
        elif isinstance(raw_ev, list):
            for x in raw_ev:
                sx = str(x).strip()
                if sx and sx not in evidence:
                    evidence.append(sx)
    for extra_key in ("code_ref", "location", "file_path", "doc_ref"):
        val = args.get(extra_key)
        if val and str(val).strip() and str(val).strip() not in evidence:
            evidence.append(str(val).strip())

    raw_steps = args.get("steps") or args.get("repro_steps") or []
    if isinstance(raw_steps, str):
        steps = [raw_steps.strip()] if raw_steps.strip() else []
    elif isinstance(raw_steps, list):
        steps = [str(s).strip() for s in raw_steps if str(s).strip()]
    else:
        steps = []

    resolved_version_id = version_id
    with session_scope() as db:
        if not resolved_version_id:
            ver = db.scalar(
                select(VersionRow)
                .where(VersionRow.project_id == project_id, VersionRow.status == "active")
                .order_by(VersionRow.created_at.desc())
            )
            if not ver:
                ver = db.scalar(
                    select(VersionRow)
                    .where(VersionRow.project_id == project_id)
                    .order_by(VersionRow.created_at.desc())
                )
            resolved_version_id = ver.id if ver else None

        if resolved_version_id:
            norm_title = re.sub(r"\s+", " ", title.strip().lower())
            anchors, bucket = _extract_defect_root_signature(
                title, defect_type, steps, actual, root_cause, evidence
            )
            dup = _find_cross_stage_duplicate_defect(
                db,
                project_id,
                resolved_version_id,
                anchors,
                bucket,
                norm_title,
                incoming_source_kind="spec_conflict",
                incoming_defect_type=defect_type,
                incoming_actual=actual,
            )
            if dup is not None:
                _merge_into_existing_defect(
                    dup,
                    severity=severity,
                    defect_type=defect_type,
                    auto_confirm=False,
                    steps=steps,
                    expected=expected,
                    actual=actual,
                    root_cause=root_cause,
                    evidence=evidence,
                    repro_count=0,
                    repro_total=0,
                    source_kind="spec_conflict",
                    created_by={"task_id": task_id, "workflow": workflow, "model": model},
                    requirement_id=requirement_id or args.get("requirement_id"),
                )
                db.flush()
                recorded = {
                    "recorded": True,
                    "deduplicated": True,
                    "defect_id": dup.id,
                    "defect_code": dup.code,
                    "version_id": resolved_version_id,
                    "status": dup.status,
                    "source_kind": dup.source_kind,
                    "severity": dup.severity,
                    "title": dup.title,
                }
            else:
                dcode = _next_code(db, DefectRow, project_id, "DEF")
                d = DefectRow(
                    code=dcode,
                    project_id=project_id,
                    version_id=resolved_version_id,
                    requirement_id=requirement_id or args.get("requirement_id"),
                    title=title,
                    severity=severity,
                    defect_type=defect_type,
                    status="pending_confirm",
                    steps=steps or ["静态源码审计 / 需求对照发现冲突"],
                    expected=expected,
                    actual=actual,
                    root_cause=root_cause,
                    evidence=evidence,
                    repro_count=0,
                    repro_total=0,
                    source_kind="spec_conflict",
                    created_by={"task_id": task_id, "workflow": workflow, "model": model},
                )
                db.add(d)
                db.flush()
                recorded = {
                    "recorded": True,
                    "defect_id": d.id,
                    "defect_code": d.code,
                    "version_id": resolved_version_id,
                    "status": d.status,
                    "source_kind": d.source_kind,
                    "severity": severity,
                    "title": title,
                }
        else:
            recorded = {
                "recorded": True,
                "defect_id": None,
                "defect_code": None,
                "version_id": None,
                "status": "task_only",
                "source_kind": "spec_conflict",
                "severity": severity,
                "title": title,
                "expected": expected,
                "actual": actual,
                "evidence": evidence,
            }

    if collector is not None:
        collector.append(recorded)
    emit_task_event(
        task_id,
        "spec_conflict_reported",
        f"上报需求/源码冲突 {recorded.get('defect_code') or '[任务清单]'} [{severity}]：{title}",
        recorded,
    )
    return recorded


_RE_ASSERTION_ID = re.compile(r"(?:expectation[_\s-]*id\s*[:=]\s*|\[\s*|\b)(E\d+)(?:\s*\]|\b)", re.IGNORECASE)
_RE_CJK_CHUNK = re.compile(r"[\u4e00-\u9fff]{2,}")
_RE_ASCII_TOK = re.compile(r"[a-z0-9_]{2,}")


def extract_failed_assertion_id(expectation_results: Any, error_message: str = "") -> str:
    """提取首个失败的预期断言 ID（如 `E1`），提取不到返回空串。"""
    if isinstance(expectation_results, list):
        for item in expectation_results:
            if isinstance(item, dict) and item.get("passed") is False:
                rid = item.get("expectation_id") or item.get("id")
                if rid is not None and str(rid).strip():
                    try:
                        return normalize_expectation_id(rid)
                    except ValueError:
                        return str(rid).strip().upper()
    msg = str(error_message or "")
    m = _RE_ASSERTION_ID.search(msg)
    if m:
        return m.group(1).upper()
    return ""


def classify_diff_type(defect_type: str, expected: str, actual: str, error_message: str = "") -> str:
    """将缺陷现象归一化为粗粒度差异类型，避免不同根因被错误合并。"""
    blob = f"{defect_type} {expected[:200]} {actual[:400]} {error_message[:400]}".lower()
    rules: list[tuple[str, tuple[str, ...]]] = [
        ("authz_bypass", ("越权", "idor", "forbidden", "unauthorized", " 403", " 401", "权限绕过", "未鉴权")),
        ("server_5xx", ("直抛500", "internal server error", "status 500", "status=500", " 500", " 502", " 503", " 504", "traceback")),
        ("timeout", ("timed out", "timeout", "超时", "deadline exceeded")),
        ("blank_or_render", ("空白", "白屏", "blank", "empty page", "打印页", "页面加载失败", "渲染失败")),
        ("amount_or_calc", ("金额", "折扣", "税额", "单价", "总价", "subtotal", "amount", "price", "计算", "精度")),
        ("validation", ("参数校验", "validation", " 400", " 422", "invalid param", "非法参数", "必填")),
        ("state_transition", ("状态流转", "状态机", "state transition", "重复提交", "已取消")),
        ("ui_layout", ("布局", "错位", "重叠", "溢出", "layout", "overflow", "contrast", "a11y", "交互")),
        ("data_mismatch", ("数据不一致", "mismatch", "assertionerror", "assert ", "!=", "expected ")),
    ]
    for label, kws in rules:
        if any(kw in blob for kw in kws):
            return label
    return "other"


def classify_attempt_outcome(raw_outcome: str, error_message: str = "") -> str:
    """将单次执行/复现结果归一化为 `failed|passed|error|timeout|skipped|different_assertion`。"""
    raw = str(raw_outcome or "").strip().lower()
    if raw in ("passed", "skipped", "timeout", "different_assertion"):
        return raw
    low = str(error_message or "").lower()
    is_timeout = any(k in low for k in ("timed out", "timeout", "超时", "deadline exceeded"))
    if raw == "error":
        return "timeout" if is_timeout else "error"
    if raw == "failed":
        if is_timeout and "assertionerror" not in low:
            return "timeout"
        return "failed"
    return "error"


def _defect_tokens(text: str) -> set[str]:
    low = str(text or "").lower()
    toks = set(_RE_ASCII_TOK.findall(low))
    for chunk in _RE_CJK_CHUNK.findall(low):
        if len(chunk) <= 3:
            toks.add(chunk)
        else:
            for i in range(len(chunk) - 1):
                toks.add(chunk[i : i + 2])
    stop = {"the", "and", "for", "with", "error", "failed", "test", "case", "失败", "异常", "错误", "问题", "缺陷", "用例"}
    return toks - stop


def compute_defect_fingerprint(
    *,
    surface: str = "",
    anchors: set[str] | list[str] | None = None,
    bucket: str = "",
    assertion_id: str = "",
    diff_type: str = "",
    defect_type: str = "",
    symptom_class: str = "",
    title: str = "",
    actual: str = "",
) -> str:
    """计算归一化故障指纹（SHA-256 前 40 位）。"""
    surf = str(surface or "").strip().lower()
    eff_anchors = sorted(_effective_endpoint_anchors(set(anchors or [])))[:5]
    if not eff_anchors:
        eff_anchors = sorted(str(a).strip().lower() for a in (anchors or []) if str(a).strip())[:5]
    aid = str(assertion_id or "").strip().upper()
    dt = str(diff_type or "").strip().lower() or "other"
    sym = str(symptom_class or "").strip().lower()
    bkt = str(bucket or "").strip().lower() or "general"
    title_toks: list[str] = []
    if not eff_anchors and not aid:
        generic_dt = {"", "其他", "功能/接口缺陷", "需求/源码冲突", "业务缺陷"}
        dt_part = "" if str(defect_type or "").strip() in generic_dt or dt != "other" else defect_type
        title_toks = sorted(_defect_tokens(f"{title} {dt_part}"))[:6]
        if not title_toks:
            title_toks = [re.sub(r"\s+", " ", f"{title} {actual[:120]}".strip().lower())]
    payload = json.dumps(
        {"s": surf, "a": eff_anchors, "b": bkt, "e": aid, "d": dt, "y": sym, "t": title_toks},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]


def classify_defect_match(
    existing: DefectRow,
    *,
    fingerprint: str,
    assertion_id: str,
    diff_type: str,
    defect_type: str,
    title: str,
    actual: str,
    anchors: set[str],
    bucket: str,
    ex_assertion_id: str = "",
    ex_diff_type: str = "",
    ex_anchors: set[str] | None = None,
    ex_bucket: str = "",
    same_test_case: bool = False,
) -> str:
    """判定入库缺陷与已有缺陷的匹配等级：`strong`（合并）/ `weak`（仅关联可能相关）/ `none`（拆分为独立缺陷）。"""
    in_sym = _classify_defect_symptom_class(title, defect_type, actual)
    ex_sym = _classify_defect_symptom_class(existing.title or "", existing.defect_type or "", existing.actual or "")
    if in_sym != ex_sym:
        return "none"

    ex_dt = ex_diff_type or classify_diff_type(existing.defect_type or "", existing.expected or "", existing.actual or "")
    ex_aid = ex_assertion_id or extract_failed_assertion_id(None, existing.actual or "")

    # 明确不同的断言 ID：绝不强合并；仅在差异类型一致且非 other 时标为弱匹配
    if assertion_id and ex_aid and assertion_id != ex_aid:
        return "weak" if (diff_type != "other" and diff_type == ex_dt) else "none"

    # 明确不同的差异类型（如金额计算错误 vs 打印页空白）：直接拆分为独立缺陷
    if diff_type != "other" and ex_dt != "other" and diff_type != ex_dt:
        return "none"

    # 先排除症状、断言和差异类型上的显式冲突，再允许指纹命中触发合并。
    if fingerprint and (existing.fingerprint or "").strip() and (existing.fingerprint or "").strip() == fingerprint:
        return "strong"

    in_eff = _effective_endpoint_anchors(anchors)
    ex_eff = _effective_endpoint_anchors(ex_anchors or set())
    shared_ep = in_eff & ex_eff
    in_files = {a for a in anchors if not a.startswith("/") and not _is_shared_infra_file(a)}
    ex_files = {a for a in (ex_anchors or set()) if not a.startswith("/") and not _is_shared_infra_file(a)}
    shared_files = in_files & ex_files

    norm_in_t = re.sub(r"\s+", " ", (title or "").strip().lower())
    norm_ex_t = re.sub(r"\s+", " ", (existing.title or "").strip().lower())
    tok_overlap = len(_defect_tokens(title) & _defect_tokens(existing.title or ""))

    if same_test_case:
        if assertion_id and ex_aid and assertion_id == ex_aid:
            return "strong"
        # 相同标题且差异类型兼容（排除一方具体一方 other 且正文完全无关）
        if norm_in_t and norm_in_t == norm_ex_t:
            if diff_type == ex_dt:
                return "strong"
            return "weak"
        if (shared_ep or shared_files) and bucket == ex_bucket and bucket != "general" and diff_type == ex_dt:
            return "strong"
        generic_types = {"", "其他", "功能/接口缺陷"}
        if (
            defect_type
            and defect_type == (existing.defect_type or "")
            and defect_type not in generic_types
            and diff_type == ex_dt
            and diff_type != "other"
            and tok_overlap >= 1
        ):
            return "strong" if tok_overlap >= 2 else "weak"
        if diff_type != "other" and diff_type == ex_dt and tok_overlap >= 1:
            return "weak"
        return "none"

    # 跨用例时，同一接口可能承载多种业务场景。仅凭接口和分类一致，只建立关联。
    if shared_ep and bucket == ex_bucket and diff_type == ex_dt:
        return "weak"
    return "none"


def ensure_defect_case_link(
    db: Session,
    defect_id: str,
    test_case_id: str | None,
    *,
    relation: str = "primary",
) -> None:
    """幂等写入缺陷与测试用例的 M:N 关联记录。"""
    if not test_case_id or not defect_id:
        return
    if db.get(TestCaseRow, test_case_id) is None:
        return
    exists = db.scalar(
        select(DefectCaseLinkRow).where(
            DefectCaseLinkRow.defect_id == defect_id,
            DefectCaseLinkRow.test_case_id == test_case_id,
        )
    )
    if exists is None:
        db.add(DefectCaseLinkRow(defect_id=defect_id, test_case_id=test_case_id, relation=clip_str(relation, 24, default="primary")))
        db.flush()


def link_related_defects(db: Session, defect_a: DefectRow, defect_b: DefectRow) -> None:
    """双向写入弱匹配“可能相关”缺陷关联列表。"""
    if defect_a.id == defect_b.id:
        return
    rel_a = list(defect_a.related_defect_ids or [])
    if defect_b.id not in rel_a:
        rel_a.append(defect_b.id)
        defect_a.related_defect_ids = rel_a
    rel_b = list(defect_b.related_defect_ids or [])
    if defect_a.id not in rel_b:
        rel_b.append(defect_a.id)
        defect_b.related_defect_ids = rel_b
    db.flush()


def record_defect_observation(
    db: Session,
    defect: DefectRow,
    *,
    attempt_id: str,
    test_case_id: str | None = None,
    run_id: str | None = None,
    build_id: str = "",
    surface: str = "",
    source_kind: str = "executable",
    outcome: str = "failed",
    assertion_id: str = "",
    diff_type: str = "",
    fingerprint: str = "",
    primary_assertion_id: str = "",
    is_independent_repro: bool = False,
    is_verified: bool = False,
    title: str = "",
    defect_type: str = "",
    steps: list[Any] | None = None,
    expected: str = "",
    actual: str = "",
    root_cause: str = "",
    evidence: list[str] | None = None,
    merged_from_defect_id: str | None = None,
    created_by: dict[str, Any] | None = None,
    matched_primary_override: bool | None = None,
) -> tuple[DefectObservationRow, bool]:
    """按唯一 `attempt_id` 幂等落库缺陷观察/复现尝试记录，重复 `attempt_id` 不重复计数。"""
    aid_key = clip_str(attempt_id, 128) or f"att:{uuid.uuid4().hex}"
    existing = db.scalar(select(DefectObservationRow).where(DefectObservationRow.attempt_id == aid_key))
    if existing is not None:
        return existing, False

    norm_outcome = classify_attempt_outcome(outcome, actual)
    norm_aid = str(assertion_id or "").strip().upper()
    norm_primary_aid = str(primary_assertion_id or "").strip().upper()
    norm_fp = str(fingerprint or "").strip()
    norm_build = clip_str(build_id, 128)

    if matched_primary_override is not None:
        matched_primary = bool(matched_primary_override) and norm_outcome == "failed"
    else:
        matched_primary = norm_outcome == "failed"
        if matched_primary and (defect.build_id or "").strip() and norm_build and (defect.build_id or "").strip() != norm_build:
            matched_primary = False
        if matched_primary and norm_primary_aid and norm_aid and norm_aid != norm_primary_aid:
            matched_primary = False
            norm_outcome = "different_assertion"
        elif (
            matched_primary
            and (defect.fingerprint or "").strip()
            and norm_fp
            and (defect.fingerprint or "").strip() != norm_fp
            and not (norm_primary_aid and norm_aid and norm_aid == norm_primary_aid)
        ):
            matched_primary = False

    safe_run_id = run_id if (run_id and db.get(TestRunRow, run_id) is not None) else None
    safe_tc_id = test_case_id if (test_case_id and db.get(TestCaseRow, test_case_id) is not None) else None

    obs = DefectObservationRow(
        defect_id=defect.id,
        attempt_id=aid_key,
        test_case_id=safe_tc_id,
        run_id=safe_run_id,
        build_id=norm_build,
        surface=clip_str(surface, 48),
        source_kind=clip_str(source_kind, 24, default="executable"),
        outcome=clip_str(norm_outcome, 24, default="failed"),
        assertion_id=clip_str(norm_aid, 64),
        diff_type=clip_str(diff_type, 64),
        fingerprint=clip_str(norm_fp, 128),
        is_independent_repro=bool(is_independent_repro),
        is_verified=bool(is_verified),
        matched_primary=bool(matched_primary),
        title=clip_str(title, 300),
        defect_type=clip_str(defect_type, 64),
        steps=list(steps or []),
        expected=str(expected or ""),
        actual=str(actual or "")[:4000],
        root_cause=str(root_cause or "")[:4000],
        evidence=list(evidence or []),
        merged_from_defect_id=merged_from_defect_id,
        created_by=dict(created_by or {}),
    )
    db.add(obs)
    db.flush()
    return obs, True


def recompute_defect_repro(db: Session, defect: DefectRow, *, auto_confirm: bool = False) -> dict[str, Any]:
    """根据 `defect_observations` 中唯一 `attempt_id` 聚合复现次数；仅 3 次已验证命中（含 ≥2 次独立复现）可自动转 `open`。"""
    obs = list(
        db.scalars(
            select(DefectObservationRow)
            .where(DefectObservationRow.defect_id == defect.id)
            .order_by(DefectObservationRow.created_at.asc(), DefectObservationRow.id.asc())
        ).all()
    )
    verified_obs = [o for o in obs if o.is_verified]
    verified_hits = sum(1 for o in verified_obs if o.matched_primary and o.outcome == "failed")
    indep_hits = sum(1 for o in verified_obs if o.matched_primary and o.outcome == "failed" and o.is_independent_repro)

    # 未核验的观察最多展示一次失败，不参与自动确认。出现已核验证据后，分母也只取已核验记录。
    if verified_obs:
        defect.repro_count = verified_hits
        defect.repro_total = len(verified_obs)
    elif obs:
        failed_unv = sum(1 for o in obs if o.outcome == "failed")
        defect.repro_count = min(1, failed_unv)
        defect.repro_total = max(1, len(obs))
    else:
        defect.repro_count = 0
        defect.repro_total = 0

    # 拆分或撤销合并会移走观察记录。证据不足时仅回退系统自动确认的状态，保留人工判断。
    if auto_confirm and defect.status == "pending_confirm" and verified_hits >= 3 and indep_hits >= 2:
        defect.status = "open"
        if not defect.confirmed_by:
            defect.confirmed_by = "auto_repro"
    elif defect.status == "open" and defect.confirmed_by == "auto_repro" and (verified_hits < 3 or indep_hits < 2):
        defect.status = "pending_confirm"
        defect.confirmed_by = None

    cb = dict(defect.created_by or {})
    cb["verified_hits"] = verified_hits
    cb["independent_repro_hits"] = indep_hits
    cb["observation_count"] = len(obs)
    cb["flaky"] = bool(verified_obs and 0 < verified_hits < len(verified_obs))
    defect.created_by = cb
    db.flush()
    return {
        "verified_hits": verified_hits,
        "independent_repro_hits": indep_hits,
        "verified_total": len(verified_obs),
        "observation_count": len(obs),
        "flaky": cb["flaky"],
    }


def _sync_defect_evidence_and_links(db: Session, defect: DefectRow, obs_list: list[DefectObservationRow]) -> None:
    ev: list[str] = []
    tc_ids: set[str] = set()
    for o in obs_list:
        for e in o.evidence or []:
            if e and e not in ev:
                ev.append(e)
        if o.test_case_id:
            tc_ids.add(o.test_case_id)
    defect.evidence = ev
    existing_links = list(
        db.scalars(select(DefectCaseLinkRow).where(DefectCaseLinkRow.defect_id == defect.id)).all()
    )
    for lk in existing_links:
        if lk.test_case_id not in tc_ids:
            db.delete(lk)
    for tcid in tc_ids:
        ensure_defect_case_link(db, defect.id, tcid, relation="linked")
    if defect.test_case_id and tc_ids and defect.test_case_id not in tc_ids or not defect.test_case_id and tc_ids:
        defect.test_case_id = next(iter(sorted(tc_ids)))
    db.flush()


def split_defect(
    db: Session,
    defect_id: str,
    observation_ids: list[str],
    *,
    title: str | None = None,
    user: str = "",
) -> DefectRow:
    """将指定观察记录从原缺陷拆分出一条独立的新缺陷，并重算两侧复现统计与用例关联。"""
    src = db.get(DefectRow, defect_id)
    if src is None:
        raise KeyError("缺陷不存在")
    req_ids = list(dict.fromkeys(str(x).strip() for x in (observation_ids or []) if str(x).strip()))
    if not req_ids:
        raise ValueError("请至少选择一条观察记录进行拆分")
    all_obs = list(
        db.scalars(
            select(DefectObservationRow)
            .where(DefectObservationRow.defect_id == defect_id)
            .order_by(DefectObservationRow.created_at.asc(), DefectObservationRow.id.asc())
        ).all()
    )
    req_set = set(req_ids)
    selected = [o for o in all_obs if o.id in req_set]
    remaining = [o for o in all_obs if o.id not in req_set]
    if not selected:
        raise ValueError("未找到匹配的观察记录")
    if not remaining:
        raise ValueError("至少需保留一条观察记录在原缺陷中，无法将全部记录拆空")

    first = selected[0]
    dcode = _next_code(db, DefectRow, src.project_id, "DEF")
    new_def = DefectRow(
        code=dcode,
        project_id=src.project_id,
        version_id=src.version_id,
        requirement_id=src.requirement_id,
        test_case_id=first.test_case_id or src.test_case_id,
        source_run_id=first.run_id,
        title=clip_str(title or first.title or src.title, 300),
        severity=src.severity,
        defect_type=clip_str(first.defect_type or src.defect_type, 64, default="其他"),
        status="pending_confirm",
        steps=list(first.steps or src.steps or []),
        expected=first.expected or src.expected or "",
        actual=(first.actual or src.actual or "")[:1200],
        root_cause=first.root_cause or src.root_cause or "",
        evidence=[],
        repro_count=0,
        repro_total=0,
        fingerprint=first.fingerprint or "",
        build_id=first.build_id or src.build_id or "",
        related_defect_ids=[],
        source_kind=first.source_kind or src.source_kind or "executable",
        created_by={"split_from_defect_id": src.id, "split_by": user},
    )
    db.add(new_def)
    db.flush()

    for o in selected:
        o.defect_id = new_def.id
        if o.merged_from_defect_id == src.id:
            o.merged_from_defect_id = None
    db.flush()

    _sync_defect_evidence_and_links(db, src, remaining)
    _sync_defect_evidence_and_links(db, new_def, selected)
    recompute_defect_repro(db, src, auto_confirm=False)
    recompute_defect_repro(db, new_def, auto_confirm=False)
    return new_def


def unmerge_defect(
    db: Session,
    defect_id: str,
    *,
    observation_ids: list[str] | None = None,
    source_defect_id: str | None = None,
    user: str = "",
) -> list[DefectRow]:
    """撤销误合并：将曾被归并进来的观察记录按来源拆回独立缺陷。"""
    src = db.get(DefectRow, defect_id)
    if src is None:
        raise KeyError("缺陷不存在")
    all_obs = list(
        db.scalars(
            select(DefectObservationRow)
            .where(DefectObservationRow.defect_id == defect_id)
            .order_by(DefectObservationRow.created_at.asc(), DefectObservationRow.id.asc())
        ).all()
    )
    if len(all_obs) <= 1:
        raise ValueError("当前缺陷仅有一条观察记录，没有可撤销合并的条目")

    if observation_ids:
        sel_set = {str(x).strip() for x in observation_ids if str(x).strip()}
        targets = [o for o in all_obs if o.id in sel_set]
    elif source_defect_id:
        targets = [o for o in all_obs if o.merged_from_defect_id == source_defect_id]
    else:
        targets = [o for o in all_obs if o.merged_from_defect_id is not None]
        if not targets:
            anchor_fp = (all_obs[0].fingerprint or src.fingerprint or "").strip()
            anchor_tc = all_obs[0].test_case_id
            targets = [
                o
                for o in all_obs[1:]
                if (o.fingerprint and anchor_fp and o.fingerprint != anchor_fp)
                or (o.test_case_id and anchor_tc and o.test_case_id != anchor_tc)
            ]
        if not targets:
            targets = [all_obs[-1]]

    if not targets or len(targets) >= len(all_obs):
        raise ValueError("没有可安全撤销合并的观察记录（至少需保留一条主观察记录）")

    groups: dict[str, list[str]] = {}
    for o in targets:
        gkey = o.merged_from_defect_id or o.fingerprint or o.test_case_id or o.id
        groups.setdefault(gkey, []).append(o.id)

    created: list[DefectRow] = []
    for oids in groups.values():
        nd = split_defect(db, defect_id, oids, user=user)
        cb = dict(nd.created_by or {})
        cb["unmerged_from_defect_id"] = defect_id
        nd.created_by = cb
        db.flush()
        created.append(nd)
    return created


def _upsert_case_defect(
    db: Session,
    *,
    project_id: str,
    version_id: str,
    requirement_id: str | None,
    test_case_id: str,
    title: str,
    severity: str,
    defect_type: str,
    auto_confirm: bool,
    steps: list[Any],
    expected: str,
    actual: str,
    root_cause: str,
    evidence: list[str],
    repro_count: int,
    repro_total: int,
    source_kind: str,
    created_by: dict[str, Any],
    source_run_id: str | None = None,
    trace: dict[str, Any] | None = None,
    attempt_id: str | None = None,
    attempts: list[dict[str, Any]] | None = None,
    build_id: str = "",
    surface: str = "",
    assertion_id: str = "",
    diff_type: str = "",
    fingerprint: str = "",
    is_verified: bool = False,
    expectation_results: Any = None,
) -> tuple[DefectRow, bool]:
    """跨阶段指纹级缺陷去重合并：强匹配合并并保留观察记录，弱匹配仅双向关联，不匹配拆分为独立缺陷。"""
    resolved_trace = trace
    tc_row = db.get(TestCaseRow, test_case_id) if test_case_id else None
    if resolved_trace is None and tc_row and isinstance(tc_row.trace, dict):
        resolved_trace = tc_row.trace
    norm_surface = surface or (str((tc_row.surfaces or [""])[0]) if tc_row and tc_row.surfaces else "")
    norm_title = re.sub(r"\s+", " ", (title or "").strip().lower())
    anchors, bucket = _extract_defect_root_signature(
        title, defect_type, steps, actual, root_cause, evidence, trace=resolved_trace
    )
    aid = str(assertion_id or "").strip().upper() or extract_failed_assertion_id(expectation_results, actual)
    dt = str(diff_type or "").strip().lower() or classify_diff_type(defect_type, expected, actual)
    sym = _classify_defect_symptom_class(title, defect_type, actual)
    fp = str(fingerprint or "").strip() or compute_defect_fingerprint(
        surface=norm_surface,
        anchors=anchors,
        bucket=bucket,
        assertion_id=aid,
        diff_type=dt,
        defect_type=defect_type,
        symptom_class=sym,
        title=title,
        actual=actual,
    )

    # 候选集：同用例 / 关联表同用例 / 同指纹
    cand_map: dict[str, DefectRow] = {}
    base_cands = list(
        db.scalars(
            select(DefectRow)
            .where(
                DefectRow.project_id == project_id,
                DefectRow.version_id == version_id,
                DefectRow.status.notin_(("closed", "rejected_fp")),
            )
            .order_by(DefectRow.created_at.desc())
        ).all()
    )
    linked_defect_ids: set[str] = set()
    if test_case_id:
        linked_defect_ids = set(
            db.scalars(
                select(DefectCaseLinkRow.defect_id).where(DefectCaseLinkRow.test_case_id == test_case_id)
            ).all()
        )
    same_case_cands: list[DefectRow] = []
    other_fp_cands: list[DefectRow] = []
    for row in base_cands:
        cand_map[row.id] = row
        if test_case_id and (row.test_case_id == test_case_id or row.id in linked_defect_ids):
            same_case_cands.append(row)
        elif fp and (row.fingerprint or "").strip() == fp:
            other_fp_cands.append(row)

    obs_aid_by_defect: dict[str, str] = {}
    check_ids = [r.id for r in [*same_case_cands, *other_fp_cands]]
    if check_ids:
        for ob in db.scalars(
            select(DefectObservationRow)
            .where(DefectObservationRow.defect_id.in_(check_ids), DefectObservationRow.assertion_id != "")
            .order_by(DefectObservationRow.created_at.asc())
        ).all():
            obs_aid_by_defect.setdefault(ob.defect_id, ob.assertion_id)

    existing: DefectRow | None = None
    weak_matches: list[DefectRow] = []
    for cand in [*same_case_cands, *other_fp_cands]:
        ex_anchors, ex_bucket = _extract_defect_root_signature(
            cand.title or "",
            cand.defect_type or "",
            list(cand.steps or []),
            cand.actual or "",
            cand.root_cause or "",
            list(cand.evidence or []),
            trace=resolved_trace if cand.test_case_id == test_case_id else None,
        )
        grade = classify_defect_match(
            cand,
            fingerprint=fp,
            assertion_id=aid,
            diff_type=dt,
            defect_type=defect_type,
            title=title,
            actual=actual,
            anchors=anchors,
            bucket=bucket,
            ex_assertion_id=obs_aid_by_defect.get(cand.id, ""),
            ex_anchors=ex_anchors,
            ex_bucket=ex_bucket,
            same_test_case=cand in same_case_cands,
        )
        if grade == "strong" and existing is None:
            existing = cand
        elif grade == "weak":
            weak_matches.append(cand)

    if existing is None:
        cross = _find_cross_stage_duplicate_defect(
            db,
            project_id,
            version_id,
            anchors,
            bucket,
            norm_title,
            incoming_source_kind=source_kind,
            incoming_defect_type=defect_type,
            incoming_actual=actual,
        )
        if cross is not None:
            is_spec_vs_dynamic = (cross.source_kind == "spec_conflict") != (source_kind == "spec_conflict")
            ex_dt = classify_diff_type(cross.defect_type or "", cross.expected or "", cross.actual or "")
            ex_aid = obs_aid_by_defect.get(cross.id) or extract_failed_assertion_id(None, cross.actual or "")
            diff_conflict = (not is_spec_vs_dynamic) and dt != "other" and ex_dt != "other" and dt != ex_dt
            aid_conflict = bool(aid and ex_aid and aid != ex_aid)
            if not diff_conflict and not aid_conflict:
                existing = cross
            elif not diff_conflict and cross not in weak_matches:
                weak_matches.append(cross)

    is_new = False
    if existing is not None:
        _merge_into_existing_defect(
            existing,
            severity=severity,
            defect_type=defect_type,
            auto_confirm=False,
            steps=steps,
            expected=expected,
            actual=actual,
            root_cause=root_cause,
            evidence=evidence,
            repro_count=0,
            repro_total=0,
            source_kind=source_kind,
            created_by=created_by,
            requirement_id=requirement_id,
            test_case_id=test_case_id or None,
            source_run_id=source_run_id,
            is_verified=False,
        )
        if not (existing.fingerprint or "").strip():
            existing.fingerprint = fp
        if not (existing.build_id or "").strip() and build_id:
            existing.build_id = clip_str(build_id, 128)
        target = existing
    else:
        dcode = _next_code(db, DefectRow, project_id, "DEF")
        target = DefectRow(
            code=dcode,
            project_id=project_id,
            version_id=version_id,
            requirement_id=requirement_id,
            test_case_id=test_case_id or None,
            source_run_id=source_run_id,
            title=title[:300],
            severity=severity,
            defect_type=defect_type[:64],
            status="pending_confirm",
            steps=steps,
            expected=expected,
            actual=actual[:1200],
            root_cause=root_cause,
            evidence=list(evidence or []),
            repro_count=0,
            repro_total=0,
            fingerprint=fp,
            build_id=clip_str(build_id, 128),
            related_defect_ids=[],
            source_kind=source_kind,
            created_by=dict(created_by or {}),
        )
        db.add(target)
        db.flush()
        is_new = True

    for wm in weak_matches:
        if wm.id != target.id:
            link_related_defects(db, target, wm)
    ensure_defect_case_link(db, target.id, test_case_id or None, relation="primary" if is_new else "linked")

    merged_marker = (f"src:{source_kind}:{fp[:12]}"[:36]) if (not is_new) else None
    target_primary_aid = obs_aid_by_defect.get(target.id, "") or aid
    if attempts is not None:
        for att in attempts:
            if not isinstance(att, dict):
                continue
            att_out = str(att.get("outcome") or "failed")
            att_build = str(att.get("build_id") or build_id).strip()
            att_aid = str(att.get("assertion_id") or aid).strip().upper()
            mp_override = att.get("matched_primary")
            if (
                mp_override is None
                and not is_new
                and classify_attempt_outcome(att_out, str(att.get("actual") or actual)) == "failed"
                and (not (target.build_id or "").strip() or not att_build or (target.build_id or "").strip() == att_build)
                and (not target_primary_aid or not att_aid or att_aid == target_primary_aid)
                and (not att.get("fingerprint") or str(att["fingerprint"]).strip() == (target.fingerprint or "").strip())
            ):
                mp_override = True
            record_defect_observation(
                db,
                target,
                attempt_id=str(att.get("attempt_id") or f"upsert:{source_kind}:{uuid.uuid4().hex}"),
                test_case_id=test_case_id or None,
                run_id=att.get("run_id") or source_run_id,
                build_id=att_build,
                surface=str(att.get("surface") or norm_surface),
                source_kind=str(att.get("source_kind") or source_kind),
                outcome=att_out,
                assertion_id=att_aid,
                diff_type=str(att.get("diff_type") or dt),
                fingerprint=str(att.get("fingerprint") or fp),
                primary_assertion_id=target_primary_aid,
                is_independent_repro=bool(att.get("is_independent_repro", False)),
                is_verified=bool(att.get("is_verified", is_verified)),
                title=str(att.get("title") or title),
                defect_type=str(att.get("defect_type") or defect_type),
                steps=att.get("steps") if isinstance(att.get("steps"), list) else steps,
                expected=str(att.get("expected") or expected),
                actual=str(att.get("actual") or actual),
                root_cause=str(att.get("root_cause") or root_cause),
                evidence=att.get("evidence") if isinstance(att.get("evidence"), list) else evidence,
                merged_from_defect_id=att.get("merged_from_defect_id") or merged_marker,
                created_by=created_by,
                matched_primary_override=mp_override,
            )
    else:
        record_defect_observation(
            db,
            target,
            attempt_id=attempt_id or f"upsert:{source_kind}:{target.id}:{uuid.uuid4().hex}",
            test_case_id=test_case_id or None,
            run_id=source_run_id,
            build_id=build_id,
            surface=norm_surface,
            source_kind=source_kind,
            outcome="failed",
            assertion_id=aid,
            diff_type=dt,
            fingerprint=fp,
            primary_assertion_id=aid,
            is_independent_repro=False,
            is_verified=is_verified,
            title=title,
            defect_type=defect_type,
            steps=steps,
            expected=expected,
            actual=actual,
            root_cause=root_cause,
            evidence=evidence,
            merged_from_defect_id=merged_marker,
            created_by=created_by,
        )

    recompute_defect_repro(db, target, auto_confirm=auto_confirm)
    return target, is_new


async def _auto_record_auth_replay_defects(
    *,
    task_id: str,
    project_id: str,
    version_id: str,
    cfg: ProjectConfig,
    http_log_paths: list[Path],
    auto_confirm: bool,
    source_meta: dict[str, Any],
    requirement_id: str | None = None,
) -> list[tuple[str, str]]:
    """复用实测 http.jsonl 执行零配置跨账号差分越权扫描并去重落库，返回 [(defect_id, defect_code)]。"""
    valid_logs: list[Path] = []
    for raw_p in http_log_paths:
        p = Path(raw_p)
        try:
            if p.exists() and p.is_file() and p.stat().st_size > 0:
                valid_logs.append(p)
        except OSError:
            continue
    if not valid_logs:
        return []

    repro_times = max(0, int(getattr(RuntimeSettings(), "repro_times", 2)))
    try:
        res = await asyncio.to_thread(
            run_cross_actor_replay,
            cfg,
            valid_logs,
            max_endpoints=25,
            repro_times=repro_times,
        )
    except Exception as exc:  # noqa: BLE001
        emit_task_event(
            task_id,
            "auth_replay_warning",
            f"跨账号越权自动扫描遇到非阻断异常（已跳过）：{type(exc).__name__}: {str(exc)[:200]}",
            {"error": f"{type(exc).__name__}: {exc}"},
        )
        return []

    findings = res.get("findings") or []
    if not findings:
        return []

    created: list[tuple[str, str]] = []
    events_to_emit: list[tuple[str, str, str]] = []
    with session_scope() as db:
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            ftitle = str(finding.get("title") or "").strip()
            fsteps = list(finding.get("steps") or [])
            factual = str(finding.get("actual") or "")
            fexpected = str(finding.get("expected") or "")
            froot_cause = (
                f"跨账号差分越权自动扫描发现（{finding['kind']}，"
                f"基线={finding['baseline_actor']}，挑战={finding['challenger_actor']}，"
                f"复现 {finding['repro_count']}/{finding['repro_total']}）"
            )
            fevidence = [finding["evidence_summary"], *(str(p) for p in valid_logs[:3])]
            url_path = str(finding.get("url_path") or "").strip()
            norm_title = re.sub(r"\s+", " ", ftitle.lower())
            anchors, bucket = _extract_defect_root_signature(
                ftitle,
                "越权放行",
                fsteps,
                f"{url_path} {factual}",
                froot_cause,
                fevidence,
            )
            dup = _find_cross_stage_duplicate_defect(
                db,
                project_id,
                version_id,
                anchors,
                bucket,
                norm_title,
                incoming_source_kind="auth_replay",
                incoming_defect_type="越权放行",
                incoming_actual=f"{url_path} {factual}",
            )
            fp_ar = compute_defect_fingerprint(
                anchors=anchors,
                bucket=bucket,
                diff_type="authz_bypass",
                defect_type="越权放行",
                symptom_class=_classify_defect_symptom_class(ftitle, "越权放行", factual),
                title=ftitle,
                actual=factual,
            )
            rc_ar = max(1, int(finding.get("repro_count") or 1))
            rt_ar = max(rc_ar, int(finding.get("repro_total") or 1))
            if dup is not None:
                _merge_into_existing_defect(
                    dup,
                    severity=finding["severity"],
                    defect_type="越权放行",
                    auto_confirm=False,
                    steps=fsteps,
                    expected=fexpected,
                    actual=factual,
                    root_cause=froot_cause,
                    evidence=fevidence,
                    repro_count=0,
                    repro_total=0,
                    source_kind="auth_replay",
                    created_by=source_meta,
                    requirement_id=requirement_id,
                )
                if not (dup.fingerprint or "").strip():
                    dup.fingerprint = fp_ar
                for idx_a in range(1, rt_ar + 1):
                    record_defect_observation(
                        db,
                        dup,
                        attempt_id=f"auth_replay:{task_id}:{fp_ar[:16]}:att:{idx_a}",
                        run_id=(source_meta or {}).get("run_id"),
                        source_kind="auth_replay",
                        outcome="failed" if idx_a <= rc_ar else "passed",
                        diff_type="authz_bypass",
                        fingerprint=fp_ar,
                        is_independent_repro=(idx_a > 1),
                        is_verified=True,
                        title=ftitle,
                        defect_type="越权放行",
                        steps=fsteps,
                        expected=fexpected,
                        actual=factual,
                        root_cause=froot_cause,
                        evidence=fevidence,
                        merged_from_defect_id=f"src:auth_replay:{fp_ar[:12]}"[:36],
                        created_by=source_meta,
                    )
                recompute_defect_repro(db, dup, auto_confirm=auto_confirm)
                events_to_emit.append(("defect_updated", dup.code, ftitle))
                continue

            dcode = _next_code(db, DefectRow, project_id, "DEF")
            d = DefectRow(
                code=dcode,
                project_id=project_id,
                version_id=version_id,
                requirement_id=requirement_id,
                title=ftitle[:300],
                severity=finding["severity"],
                defect_type="越权放行",
                status="pending_confirm",
                steps=fsteps,
                expected=fexpected,
                actual=factual,
                root_cause=froot_cause,
                evidence=fevidence,
                repro_count=0,
                repro_total=0,
                fingerprint=fp_ar,
                related_defect_ids=[],
                source_kind="auth_replay",
                created_by=dict(source_meta or {}),
            )
            db.add(d)
            db.flush()
            for idx_a in range(1, rt_ar + 1):
                record_defect_observation(
                    db,
                    d,
                    attempt_id=f"auth_replay:{task_id}:{fp_ar[:16]}:att:{idx_a}",
                    run_id=(source_meta or {}).get("run_id"),
                    source_kind="auth_replay",
                    outcome="failed" if idx_a <= rc_ar else "passed",
                    diff_type="authz_bypass",
                    fingerprint=fp_ar,
                    is_independent_repro=(idx_a > 1),
                    is_verified=True,
                    title=ftitle,
                    defect_type="越权放行",
                    steps=fsteps,
                    expected=fexpected,
                    actual=factual,
                    root_cause=froot_cause,
                    evidence=fevidence,
                    created_by=source_meta,
                )
            recompute_defect_repro(db, d, auto_confirm=auto_confirm)
            created.append((d.id, d.code))
            events_to_emit.append(("defect_created", dcode, ftitle))

    for ev_kind, dcode, ftitle in events_to_emit:
        if ev_kind == "defect_created":
            emit_task_event(task_id, "defect_created", f"跨账号越权自动扫描发现缺陷 {dcode}：{ftitle}")
        else:
            emit_task_event(task_id, "defect_updated", f"跨账号越权自动扫描归并更新缺陷 {dcode}：{ftitle}")
    return created


def _collect_failure_trace_and_invariants(
    tc_code: str,
    script_filename: str,
    res_evidence: list[str] | None,
    evidence_dirs: dict[str, Path] | None,
) -> tuple[Path | None, list[dict[str, Any]]]:
    """从失败用例证据与 outcomes.json 中定位首个 trace-*.zip 及前端隐性不变量记录。"""
    trace_file: Path | None = None
    invariants: list[dict[str, Any]] = []
    seen_inv: set[str] = set()
    dir_list = [Path(d) for d in (evidence_dirs or {}).values() if d]
    script_stem = Path(script_filename).stem

    def _add_inv(item: Any) -> None:
        if not isinstance(item, dict) or len(invariants) >= 20:
            return
        sig = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
        if sig not in seen_inv:
            seen_inv.add(sig)
            invariants.append(item)

    def _read_inv_jsonl(path: Path) -> None:
        if not path.exists() or not path.is_file():
            return
        with contextlib.suppress(OSError):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    _add_inv(json.loads(line))

    def _resolve_ev_path(raw: str) -> Path | None:
        if not raw or raw.startswith(("run:", "exploration:", "console:", "http_error:", "business_error:")):
            return None
        cand = Path(raw)
        if cand.is_absolute():
            return cand if cand.exists() and cand.is_file() else None
        for rd in dir_list:
            joined = rd / cand
            if joined.exists() and joined.is_file():
                return joined
        return None

    # 1. 优先从 res_row.evidence 定位本用例直接关联的 trace-*.zip 与 frontend_invariants.jsonl
    for ev_str in res_evidence or []:
        s = str(ev_str or "").strip()
        if not s:
            continue
        name = Path(s).name
        if trace_file is None and name.startswith("trace-") and name.endswith(".zip"):
            resolved = _resolve_ev_path(s)
            if resolved is not None:
                trace_file = resolved
        elif name == "frontend_invariants.jsonl":
            resolved = _resolve_ev_path(s)
            if resolved is not None:
                _read_inv_jsonl(resolved)

    # 2. 检查各 run_dir 的 outcomes.json（含该用例的 frontend_invariants 与复现轮次 trace-*.zip）
    for rd in dir_list:
        outcomes_file = rd / "outcomes.json"
        if outcomes_file.exists() and outcomes_file.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                raw_outcomes = json.loads(outcomes_file.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw_outcomes, list):
                    for o in raw_outcomes:
                        if not isinstance(o, dict):
                            continue
                        tp_id = str(o.get("test_point_id") or "")
                        nodeid = str(o.get("nodeid") or "")
                        matched = (
                            (tp_id and tp_id == tc_code)
                            or (script_stem and script_stem in nodeid)
                            or (len(raw_outcomes) == 1)
                        )
                        if not matched:
                            continue
                        for inv in o.get("frontend_invariants") or []:
                            _add_inv(inv)
                        for oev in o.get("evidence") or []:
                            s = str(oev or "").strip()
                            ename = Path(s).name
                            if trace_file is None and ename.startswith("trace-") and ename.endswith(".zip"):
                                cand = Path(s) if Path(s).is_absolute() else (rd / s)
                                if cand.exists() and cand.is_file():
                                    trace_file = cand
                            elif ename == "frontend_invariants.jsonl":
                                cand = Path(s) if Path(s).is_absolute() else (rd / s)
                                _read_inv_jsonl(cand)

    # 3. 目录兜底：按脚本文件名 stem 在 evidence/ 下匹配 trace-*.zip 或 frontend_invariants.jsonl
    if trace_file is None or not invariants:
        for rd in dir_list:
            ev_root = rd / "evidence"
            if not ev_root.exists():
                continue
            if trace_file is None:
                for zp in sorted(ev_root.rglob("trace-*.zip")):
                    if not script_stem or script_stem in str(zp.relative_to(ev_root)):
                        trace_file = zp
                        break
            if not invariants:
                for ip in sorted(ev_root.rglob("frontend_invariants.jsonl")):
                    if not script_stem or script_stem in str(ip.relative_to(ev_root)):
                        _read_inv_jsonl(ip)

    return trace_file, invariants


def defect_verification_to_view(v: DefectVerificationRow) -> dict[str, Any]:
    """序列化单条缺陷修复验证记录。"""
    return {
        "id": v.id,
        "defect_id": v.defect_id,
        "project_id": v.project_id,
        "version_id": v.version_id,
        "run_id": v.run_id,
        "manifest_id": v.manifest_id,
        "fix_build_id": v.fix_build_id or "",
        "baseline_build_id": v.baseline_build_id or "",
        "environment": v.environment or "default",
        "status": v.status,
        "original_assertion_id": v.original_assertion_id or "",
        "retest_case_ids": list(v.retest_case_ids or []),
        "regression_case_ids": list(v.regression_case_ids or []),
        "summary": v.summary or "",
        "evidence": dict(v.evidence or {}),
        "triggered_by": v.triggered_by or "",
        "created_at": v.created_at.isoformat() if v.created_at else None,
        "finished_at": v.finished_at.isoformat() if v.finished_at else None,
    }


def start_defect_verification(
    db: Session,
    defect: DefectRow,
    *,
    fix_build_id: str,
    environment: str = "default",
    include_related_regression: bool = True,
    triggered_by: str = "",
    model: str | None = None,
) -> tuple[DefectVerificationRow, TestRunRow | None, AgentTaskRow | None, dict[str, Any]]:
    """发起针对单个缺陷的修复验证（复测）。主用例缺失/过期时写入 blocked 记录且不关单。"""
    norm_fix_build = clip_str((fix_build_id or "").strip(), 128)
    norm_env = clip_str((environment or "default").strip(), 64, default="default")
    baseline_build = clip_str((defect.build_id or "").strip(), 128)

    links = db.scalars(
        select(DefectCaseLinkRow).where(DefectCaseLinkRow.defect_id == defect.id).order_by(DefectCaseLinkRow.created_at)
    ).all()
    primary_ids = list(
        dict.fromkeys(([defect.test_case_id] if defect.test_case_id else []) + [lk.test_case_id for lk in links])
    )
    primary_cases = (
        list(db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(primary_ids))).all()) if primary_ids else []
    )
    primary_map = {c.id: c for c in primary_cases}
    primary_cases = [primary_map[cid] for cid in primary_ids if cid in primary_map]

    first_obs = db.scalar(
        select(DefectObservationRow)
        .where(DefectObservationRow.defect_id == defect.id, DefectObservationRow.assertion_id != "")
        .order_by(DefectObservationRow.created_at.asc(), DefectObservationRow.id.asc())
    )
    orig_aid = (
        (first_obs.assertion_id or "").strip().upper()
        if first_obs is not None
        else extract_failed_assertion_id(None, defect.actual or "")
    )

    if not primary_cases:
        ver = DefectVerificationRow(
            defect_id=defect.id,
            project_id=defect.project_id,
            version_id=defect.version_id,
            fix_build_id=norm_fix_build,
            baseline_build_id=baseline_build,
            environment=norm_env,
            status="blocked",
            original_assertion_id=orig_aid,
            retest_case_ids=[],
            regression_case_ids=[],
            summary="该缺陷未关联任何自动化测试用例，无法自动复测，禁止自动关单。",
            evidence={"reason_code": "NO_LINKED_CASES", "missing_scripts": [], "stale_scripts": []},
            triggered_by=clip_str(triggered_by, 64),
            finished_at=datetime.now(UTC),
        )
        db.add(ver)
        defect.fix_build_id = norm_fix_build
        defect.verification_status = "blocked"
        db.flush()
        return ver, None, None, {"missing_scripts": [], "stale_scripts": [], "reason_code": "NO_LINKED_CASES"}

    regression_cases: list[TestCaseRow] = []
    if include_related_regression:
        req_ids = {c.requirement_id for c in primary_cases if c.requirement_id}
        if defect.requirement_id:
            req_ids.add(defect.requirement_id)
        modules = {(c.module or "").strip() for c in primary_cases if (c.module or "").strip()}
        p_set = set(primary_map)
        if req_ids or modules:
            cand_reg = db.scalars(
                select(TestCaseRow).where(
                    TestCaseRow.project_id == defect.project_id,
                    TestCaseRow.version_id == defect.version_id,
                    TestCaseRow.status == "approved",
                    TestCaseRow.in_regression.is_(True),
                )
            ).all()
            for rc in cand_reg:
                if rc.id in p_set:
                    continue
                if (rc.requirement_id and rc.requirement_id in req_ids) or (
                    (rc.module or "").strip() and (rc.module or "").strip() in modules
                ):
                    regression_cases.append(rc)

    all_cases = primary_cases + regression_cases
    sel = select_executable_scripts(db, all_cases)
    missing_dicts = [i.to_dict() for i in sel.missing]
    stale_dicts = [i.to_dict() for i in sel.stale]
    p_set = {c.id for c in primary_cases}
    primary_missing = [d for d in missing_dicts if d.get("case_id") in p_set]
    primary_stale = [d for d in stale_dicts if d.get("case_id") in p_set]
    if primary_missing or primary_stale:
        parts: list[str] = []
        if primary_missing:
            parts.append(f"缺失脚本 {len(primary_missing)} 条")
        if primary_stale:
            parts.append(f"过期脚本 {len(primary_stale)} 条")
        ver = DefectVerificationRow(
            defect_id=defect.id,
            project_id=defect.project_id,
            version_id=defect.version_id,
            fix_build_id=norm_fix_build,
            baseline_build_id=baseline_build,
            environment=norm_env,
            status="blocked",
            original_assertion_id=orig_aid,
            retest_case_ids=[c.id for c in primary_cases],
            regression_case_ids=[c.id for c in regression_cases],
            summary=f"主复测用例存在不可执行脚本（{'，'.join(parts)}），无法验证修复，禁止关单。",
            evidence={
                "reason_code": "PRIMARY_SCRIPT_UNAVAILABLE",
                "missing_scripts": primary_missing,
                "stale_scripts": primary_stale,
            },
            triggered_by=clip_str(triggered_by, 64),
            finished_at=datetime.now(UTC),
        )
        db.add(ver)
        defect.fix_build_id = norm_fix_build
        defect.verification_status = "blocked"
        db.flush()
        return (
            ver,
            None,
            None,
            {
                "missing_scripts": primary_missing,
                "stale_scripts": primary_stale,
                "reason_code": "PRIMARY_SCRIPT_UNAVAILABLE",
            },
        )

    runnable_ids = [c.id for c in all_cases if c.id in sel.runnable]
    ensure_execution_available(
        db, defect.project_id, defect.version_id, "repro", runnable_ids, norm_fix_build, norm_env,
        defect_id=defect.id, verification=True,
    )
    origin_map = {c.id: "scope" for c in primary_cases}
    for rc in regression_cases:
        origin_map[rc.id] = "regression"
    manifest, m_items = create_run_manifest(
        db,
        project_id=defect.project_id,
        version_id=defect.version_id,
        cases=all_cases,
        selection=sel,
        scope_type="fix_verify",
        scope_level="partial",
        include_regression=bool(regression_cases),
        origin_by_case_id=origin_map,
        build_id=norm_fix_build,
        environment=norm_env,
        created_by=triggered_by,
    )
    blocked_ids = {i.case_id for i in [*sel.missing, *sel.stale]}
    for mit in m_items:
        if mit.test_case_id in blocked_ids:
            mit.execution_status = "blocked"
    refresh_manifest_summary(db, manifest, items=m_items)

    reg_runnable_ids = [c.id for c in regression_cases if c.id in sel.runnable]
    ver = DefectVerificationRow(
        defect_id=defect.id,
        project_id=defect.project_id,
        version_id=defect.version_id,
        manifest_id=manifest.id,
        fix_build_id=norm_fix_build,
        baseline_build_id=baseline_build,
        environment=norm_env,
        status="running",
        original_assertion_id=orig_aid,
        retest_case_ids=[c.id for c in primary_cases],
        regression_case_ids=reg_runnable_ids,
        summary=f"正在针对构建 {norm_fix_build or '未命名'} 执行修复复测（主用例 {len(primary_cases)} 条，相邻回归 {len(reg_runnable_ids)} 条）",
        evidence={"missing_regression_scripts": [d for d in missing_dicts if d.get("case_id") not in p_set]},
        triggered_by=clip_str(triggered_by, 64),
    )
    db.add(ver)
    db.flush()

    run = TestRunRow(
        project_id=defect.project_id,
        version_id=defect.version_id,
        manifest_id=manifest.id,
        build_id=norm_fix_build,
        environment=norm_env,
        kind="repro",
        scope={
            "source": "fix_verify",
            "defect_verification_id": ver.id,
            "defect_id": defect.id,
            "defect_code": defect.code,
            "primary_case_ids": [c.id for c in primary_cases],
            "regression_case_ids": reg_runnable_ids,
            "case_ids": runnable_ids,
            "planned_case_ids": [c.id for c in all_cases],
            "manifest_id": manifest.id,
            "missing_scripts": missing_dicts,
            "stale_scripts": stale_dicts,
        },
        status="running",
        model=clip_str(model or "", 64),
        triggered_by=clip_str(triggered_by, 64),
    )
    db.add(run)
    db.flush()
    ver.run_id = run.id

    task = AgentTaskRow(
        project_id=defect.project_id,
        version_id=defect.version_id,
        workflow="test_execution",
        status="running",
        model=clip_str(model or "", 64),
        payload={
            "run_id": run.id,
            "case_ids": runnable_ids,
            "kind": "repro",
            "auto_diagnose": True,
            "manifest_id": manifest.id,
            "defect_verification_id": ver.id,
            "defect_id": defect.id,
        },
        created_by=clip_str(triggered_by, 64),
    )
    db.add(task)
    defect.fix_build_id = norm_fix_build
    defect.verification_status = "pending_retest"
    db.flush()
    return ver, run, task, {"missing_scripts": missing_dicts, "stale_scripts": stale_dicts}


def finalize_defect_verification(
    db: Session,
    run_id: str,
    *,
    healed_case_ids: set[str] | None = None,
) -> DefectVerificationRow | None:
    """根据 `test_execution` 批次结果收口缺陷修复验证：通过自动关单入回归，失败自动重开，阻塞/自愈不关单。"""
    run_row = db.get(TestRunRow, run_id)
    if run_row is None or not isinstance(run_row.scope, dict):
        return None
    ver_id = str(run_row.scope.get("defect_verification_id") or "").strip()
    if not ver_id:
        return None
    ver = db.get(DefectVerificationRow, ver_id)
    if ver is None:
        return None
    defect = db.get(DefectRow, ver.defect_id)
    if defect is None:
        return None

    primary_ids = list(dict.fromkeys(run_row.scope.get("primary_case_ids") or ver.retest_case_ids or []))
    regression_ids = list(dict.fromkeys(run_row.scope.get("regression_case_ids") or ver.regression_case_ids or []))
    healed_set = set(healed_case_ids or set())

    results = list(db.scalars(select(TestResultRow).where(TestResultRow.run_id == run_id)).all())
    res_by_case: dict[str, list[TestResultRow]] = {}
    for r in results:
        if r.test_case_id:
            res_by_case.setdefault(r.test_case_id, []).append(r)
            if r.healed_script_version is not None:
                healed_set.add(r.test_case_id)

    m_items = (
        list(db.scalars(select(RunManifestItemRow).where(RunManifestItemRow.manifest_id == ver.manifest_id)).all())
        if ver.manifest_id
        else []
    )
    blocked_manifest_by_case: dict[str, list[str]] = {}
    for mit in m_items:
        if mit.execution_status == "blocked" or mit.reason_code == "NOT_COLLECTED":
            blocked_manifest_by_case.setdefault(mit.test_case_id, []).append(
                mit.reason_code or mit.reason_detail or "BLOCKED"
            )

    def _orig_assertion_failed(r: TestResultRow, orig_aid: str) -> bool:
        if not orig_aid:
            return False
        for er in r.expectation_results or []:
            if not isinstance(er, dict):
                continue
            eid = str(er.get("id") or er.get("expectation_id") or "").strip().upper()
            if eid == orig_aid:
                passed = er.get("passed") if "passed" in er else er.get("ok")
                if passed is False or str(er.get("status") or "").lower() == "failed":
                    return True
        return False

    orig_aid = (ver.original_assertion_id or "").strip().upper()
    primary_failed: list[dict[str, Any]] = []
    primary_blocked: list[dict[str, Any]] = []
    primary_healed: list[str] = []
    primary_passed: list[str] = []

    # 主用例的所有参数都要有有效结果。还需核对清单，避免漏掉完全没有返回结果的阻塞项。
    for cid in primary_ids:
        if cid in healed_set:
            primary_healed.append(cid)
        c_res = res_by_case.get(cid) or []
        if not c_res:
            reasons = blocked_manifest_by_case.get(cid) or ["NO_RESULT"]
            primary_blocked.append({"case_id": cid, "reason": "未产生执行结果（" + ", ".join(reasons) + "）"})
            continue
        case_failed = False
        case_blocked = False
        for r in c_res:
            if r.outcome == "failed" or _orig_assertion_failed(r, orig_aid):
                case_failed = True
                primary_failed.append(
                    {
                        "case_id": cid,
                        "result_id": r.id,
                        "assertion_id": extract_failed_assertion_id(r.expectation_results, r.error_message or ""),
                        "error": (r.error_message or "")[:500],
                    }
                )
            elif r.outcome in ("error", "skipped"):
                case_blocked = True
                primary_blocked.append(
                    {"case_id": cid, "result_id": r.id, "reason": f"执行结果为 {r.outcome}: {(r.error_message or '')[:200]}"}
                )
            elif not bool(r.is_valid_for_gate):
                case_blocked = True
                primary_blocked.append({"case_id": cid, "result_id": r.id, "reason": "结果未命中全部必测断言"})
        if blocked_manifest_by_case.get(cid):
            case_blocked = True
            primary_blocked.append(
                {"case_id": cid, "reason": "清单条目存在阻塞：" + ", ".join(blocked_manifest_by_case[cid])}
            )
        if not case_failed and not case_blocked:
            primary_passed.append(cid)

    reg_issues: list[dict[str, Any]] = []
    for cid in regression_ids:
        c_res = res_by_case.get(cid) or []
        if not c_res or blocked_manifest_by_case.get(cid):
            reg_issues.append({"case_id": cid, "reason": "相邻回归用例未执行或阻塞"})
            continue
        for r in c_res:
            if r.outcome != "passed" or not bool(r.is_valid_for_gate):
                reg_issues.append({"case_id": cid, "result_id": r.id, "outcome": r.outcome})

    ev_payload: dict[str, Any] = {
        **(dict(ver.evidence or {})),
        "run_id": run_id,
        "primary_passed": primary_passed,
        "primary_failed": primary_failed,
        "primary_blocked": primary_blocked,
        "primary_healed": primary_healed,
        "regression_issues": reg_issues,
    }

    unhealed_primary_failed = [pf for pf in primary_failed if pf["case_id"] not in set(primary_healed)]
    if unhealed_primary_failed:
        ver.status = "failed"
        ver.summary = (
            f"构建 {ver.fix_build_id or '未命名'} 修复复测失败：{len(primary_failed)} 项主用例/原断言仍未通过，缺陷已自动重开。"
        )
        defect.verification_status = "reopened"
        defect.reopen_count = int(defect.reopen_count or 0) + 1
        defect.status = "open"
        for pf in primary_failed:
            record_defect_observation(
                db,
                defect,
                attempt_id=f"verify:{ver.id}:case:{pf['case_id']}",
                test_case_id=pf["case_id"],
                run_id=run_id,
                build_id=ver.fix_build_id or "",
                source_kind="fix_verify",
                outcome="failed",
                assertion_id=pf.get("assertion_id") or "",
                is_independent_repro=True,
                is_verified=True,
                title=defect.title,
                defect_type=defect.defect_type,
                actual=pf.get("error") or "",
                matched_primary_override=True,
                created_by={"workflow": "fix_verify", "verification_id": ver.id},
            )
        recompute_defect_repro(db, defect, auto_confirm=False)
        defect.status = "open"
        defect.verification_status = "reopened"
    elif primary_healed:
        ver.status = "blocked"
        ver.summary = "复测过程中触发了脚本自愈，脚本自愈不得直接视为业务修复，请人工复核后以新脚本重跑复测（未关单）。"
        defect.verification_status = "blocked"
    elif primary_blocked:
        ver.status = "blocked"
        ver.summary = f"主复测用例存在 {len(primary_blocked)} 项阻塞/异常/未收集结果，无法确认修复（未关单）。"
        defect.verification_status = "blocked"
    elif reg_issues:
        ver.status = "blocked"
        ver.summary = f"主用例已通过，但 {len(reg_issues)} 项相邻回归用例失败或阻塞，存在回归风险（未关单）。"
        defect.verification_status = "blocked"
    else:
        ver.status = "passed"
        ver.summary = (
            f"构建 {ver.fix_build_id or '未命名'} 修复复测全部通过"
            f"（主用例 {len(primary_passed)} 条，相邻回归 {len(regression_ids)} 条），已自动关单并沉淀回归。"
        )
        defect.verification_status = "verified"
        defect.verified_build_id = ver.fix_build_id or ""
        defect.status = "closed"
        defect.closed_by = "auto_verify_fix"
        if primary_ids:
            for tc in db.scalars(select(TestCaseRow).where(TestCaseRow.id.in_(primary_ids))).all():
                if tc.status == "approved":
                    tc.in_regression = True

    ver.evidence = ev_payload
    ver.finished_at = datetime.now(UTC)
    db.flush()
    return ver


