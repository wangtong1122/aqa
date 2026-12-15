"""跨阶段缺陷去重（3-in-1 根因归并）、需求-源码冲突提单、越权差分自动沉淀与 Trace 不变量抽取。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.config import ProjectConfig, RuntimeSettings
from aqa.db.session import session_scope
from aqa.db.tables import (
    DefectRow,
    TestCaseRow,
    VersionRow,
)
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

    if auto_confirm and existing.repro_count > 0 and existing.status == "pending_confirm":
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
) -> tuple[DefectRow, bool]:
    """跨阶段 3-in-1 根因缺陷去重合并：优先按 (project_id, version_id, test_case_id) 精确匹配，其次按根因签名跨阶段归并升级。"""
    existing = (
        db.scalar(
            select(DefectRow)
            .where(
                DefectRow.project_id == project_id,
                DefectRow.version_id == version_id,
                DefectRow.test_case_id == test_case_id,
                DefectRow.status.notin_(("closed", "rejected_fp")),
            )
            .order_by(DefectRow.created_at.desc())
        )
        if test_case_id
        else None
    )
    if existing is None:
        resolved_trace = trace
        if resolved_trace is None and test_case_id:
            tc_row = db.get(TestCaseRow, test_case_id)
            if tc_row and isinstance(tc_row.trace, dict):
                resolved_trace = tc_row.trace
        norm_title = re.sub(r"\s+", " ", (title or "").strip().lower())
        anchors, bucket = _extract_defect_root_signature(
            title,
            defect_type,
            steps,
            actual,
            root_cause,
            evidence,
            trace=resolved_trace,
        )
        existing = _find_cross_stage_duplicate_defect(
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

    if existing is not None:
        _merge_into_existing_defect(
            existing,
            severity=severity,
            defect_type=defect_type,
            auto_confirm=auto_confirm,
            steps=steps,
            expected=expected,
            actual=actual,
            root_cause=root_cause,
            evidence=evidence,
            repro_count=repro_count,
            repro_total=repro_total,
            source_kind=source_kind,
            created_by=created_by,
            requirement_id=requirement_id,
            test_case_id=test_case_id or None,
            source_run_id=source_run_id,
        )
        db.flush()
        return existing, False

    dcode = _next_code(db, DefectRow, project_id, "DEF")
    row = DefectRow(
        code=dcode,
        project_id=project_id,
        version_id=version_id,
        requirement_id=requirement_id,
        test_case_id=test_case_id or None,
        source_run_id=source_run_id,
        title=title[:300],
        severity=severity,
        defect_type=defect_type[:64],
        status="open" if auto_confirm else "pending_confirm",
        steps=steps,
        expected=expected,
        actual=actual[:1200],
        root_cause=root_cause,
        evidence=list(evidence or []),
        repro_count=repro_count,
        repro_total=repro_total,
        source_kind=source_kind,
        created_by=dict(created_by or {}),
    )
    db.add(row)
    db.flush()
    return row, True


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
            if dup is not None:
                _merge_into_existing_defect(
                    dup,
                    severity=finding["severity"],
                    defect_type="越权放行",
                    auto_confirm=auto_confirm,
                    steps=fsteps,
                    expected=fexpected,
                    actual=factual,
                    root_cause=froot_cause,
                    evidence=fevidence,
                    repro_count=int(finding["repro_count"]),
                    repro_total=int(finding["repro_total"]),
                    source_kind="auth_replay",
                    created_by=source_meta,
                    requirement_id=requirement_id,
                )
                db.flush()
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
                status="open" if auto_confirm else "pending_confirm",
                steps=fsteps,
                expected=fexpected,
                actual=factual,
                root_cause=froot_cause,
                evidence=fevidence,
                repro_count=finding["repro_count"],
                repro_total=finding["repro_total"],
                source_kind="auth_replay",
                created_by=dict(source_meta or {}),
            )
            db.add(d)
            db.flush()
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

