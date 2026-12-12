"""零配置、只读安全、5 层防误报跨账号差分越权检测引擎（Cross-Actor Differential Authorization Replay）。

从已有 `http.jsonl` 网络证据中安全采集只读基线请求，按需预热匿名/低权/跨租户挑战者会话并执行差分重放，
通过 5 层防误报过滤（HTTP/业务错误码 -> 空载荷隔离 -> 动态噪点剥离 -> 4 类正向越权证据 -> N 次连续复现门禁）
检出以下 4 类授权缺陷：
- `unauthenticated_access`：未鉴权越权访问
- `bfla_privilege_escalation`：垂直越权（BFLA）
- `bola_idor`：水平越权（BOLA / IDOR）
- `bopla_sensitive_exposure`：敏感属性过度暴露（BOPLA）
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from aqa.config import Account, ProjectConfig
from aqa.runtime.auth import ApiSession, AuthManager
from aqa.runtime.db import actor_session_lock

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 常量与正则

_READONLY_POST_PATH_RE = re.compile(
    r"/(list|page|query|search|detail|info|get|find|count|summary|export)s?$",
    re.IGNORECASE,
)

_AUTH_HEADER_NAMES = frozenset(
    {
        "authorization",
        "cookie",
        "token",
        "x-token",
        "x-access-token",
    }
)

_STRIP_REQUEST_HEADERS = frozenset(
    {
        *_AUTH_HEADER_NAMES,
        "satoken",
        "x-auth-token",
        "x-api-key",
        "api-key",
        "proxy-authorization",
        "host",
        "content-length",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "te",
        "trailer",
        "upgrade",
        "proxy-connection",
        "accept-encoding",
        "origin",
        "referer",
    }
)

_STATIC_EXTENSIONS = (
    ".js",
    ".css",
    ".png",
    ".jpg",
    ".jpeg",
    ".svg",
    ".woff",
    ".woff2",
    ".ico",
    ".map",
    ".html",
    ".gif",
    ".webp",
    ".ttf",
    ".eot",
)

_SKIP_PUBLIC_SEGMENT_RE = re.compile(
    r"(?:^|/)(?:login|logout|signin|signout|captcha|sms|health|healthz|ready|ping|"
    r"dict|dicts|enum|enums|public)(?:/|$)|"
    r"(?:^|/)(?:openapi|swagger)(?:[-/._]|$)|"
    r"/v3/api-docs(?:/|$)|"
    r"/config/public(?:/|$)",
    re.IGNORECASE,
)

_SELF_ENDPOINT_RE = re.compile(
    r"(?:^|/)(?:me|profile|current[-_]?user|user[-_]?info|menus|nav|permissions|routes)(?:/|$)",
    re.IGNORECASE,
)

_UUID_SEG_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_HEX_ID_SEG_RE = re.compile(r"^[0-9a-f]{24}$|^[0-9a-f]{32}$", re.IGNORECASE)
_PATH_ID_SEG_RE = re.compile(
    r"(?:^|/)(?:\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|"
    r"[0-9a-f]{24}|[0-9a-f]{32})(?:/|$)",
    re.IGNORECASE,
)

_PRIORITY_PRIV_SEGMENT_RE = re.compile(
    r"(?:^|/)(?:admin|manage|system|finance|hr|audit|rate|salary|salaries|export|"
    r"order|dept|tenant|user)(?:s|[-_][a-z0-9]+)?(?:/|$)",
    re.IGNORECASE,
)

_BFLA_PRIV_PATH_RE = re.compile(
    r"(?:^|/)(?:admin|manage|system|finance|hr|audit|rate|salary|salaries|export)"
    r"(?:s|[-_][a-z0-9]+)?(?:/|$)",
    re.IGNORECASE,
)

_UNAUTH_PRIV_OR_PRIVATE_PATH_RE = re.compile(
    r"(?:^|/)(?:admin|manage|system|finance|hr|audit|rate|salary|salaries|export|"
    r"order|orders|dept|tenant|user|users|account|accounts|profile|wallet|wallets|"
    r"card|cards|address|addresses|basket|baskets|cart|invoice|invoices|payment|payments|"
    r"favorite|favorites|wishlist|wishlists|message|messages|inbox|notification|notifications|"
    r"billing|checkout|setting|settings|"
    r"secret|private|internal|config|configuration|metrics|actuator|debug|backup|log|logs|"
    r"complaint|complaints|recycle|recycles|memory|memories|erasure|data-export)"
    r"(?:s|[-_][a-z0-9]+)?(?:/|$)",
    re.IGNORECASE,
)

_ANON_AUTH_HEADER_RE = re.compile(
    r"(auth|token|cookie|api[-_]?key|access[-_]?key|secret|session|credential)",
    re.IGNORECASE,
)

_PRIVATE_PAYLOAD_NORM_KEYS = frozenset(
    {
        "invoicenumber",
        "invoiceno",
        "invoiceid",
        "billingaddress",
        "shippingaddress",
        "paymentmethod",
        "creditcard",
        "cardnumber",
        "iban",
        "swift",
        "ssn",
        "taxid",
        "totpsecret",
        "twofactor",
        "isadmin",
        "issuperuser",
        "orderitems",
        "cartitems",
        "basketitems",
        "accountbalance",
        "walletbalance",
    }
)

_UNAUTH_SECRET_KEY_RE = re.compile(
    r"(password|passwd|pwd|hash|secret|token|apikey|api_key|privatekey|private_key|totp|securityanswer|cardnum|cvv)",
    re.IGNORECASE,
)

_UNAUTH_META_TOKEN_KEYS = frozenset({"nextpagetoken", "pagetoken", "prevpagetoken", "cursortoken", "continuetoken"})

_PRIORITY_SENSITIVE_KEY_RE = re.compile(
    r"(phone|mobile|id_card|idCard|id_no|bank_card|bankCard|salary|rate|cost|price|balance|secret|password_hash)",
    re.IGNORECASE,
)

_PRIVILEGED_ROLE_RE = re.compile(
    r"(?:admin|manager|finance|super|owner|管理|主管|财务|(?:^|[^a-zA-Z])(?:pm|hr)(?:[^a-zA-Z]|$))",
    re.IGNORECASE,
)

_LOW_PRIV_ROLE_RE = re.compile(
    r"(?:(?:^|[^a-zA-Z])(?:emp\w*|staff|user\w*|viewer|member|guest)(?:[^a-zA-Z]|$)|普通|员工)",
    re.IGNORECASE,
)

_SCOPE_ATTR_NORM_KEYS = frozenset(
    {
        "deptid",
        "departmentid",
        "tenantid",
        "orgid",
        "userid",
        "companyid",
        "empid",
        "employeeid",
    }
)

_CROSS_TENANT_SCOPE_KEYS = frozenset({"tenantid", "orgid", "companyid"})

_NOISE_KEYS_LOWER = frozenset(
    {
        "timestamp",
        "ts",
        "time",
        "now",
        "traceid",
        "trace_id",
        "requestid",
        "request_id",
        "nonce",
        "servertime",
        "server_time",
        "elapsed_ms",
        "elapsedms",
        "cost_ms",
        "duration_ms",
        "x_request_id",
    }
)

_ENVELOPE_META_KEYS_LOWER = frozenset(
    {
        "code",
        "msg",
        "message",
        "success",
        "ok",
        "status",
        "errcode",
        "err_code",
        "errmsg",
        "err_msg",
        "error",
        "page",
        "pagenum",
        "page_num",
        "pagesize",
        "page_size",
        "size",
        "current",
        "pages",
        "limit",
        "offset",
        "hasmore",
        "has_more",
        "nextcursor",
        "next_cursor",
        "next_page",
        "prev_page",
        *_NOISE_KEYS_LOWER,
    }
)

_PAGINATION_QUERY_KEYS_LOWER = frozenset(
    {
        "page",
        "pagenum",
        "page_num",
        "pagesize",
        "page_size",
        "size",
        "current",
        "limit",
        "offset",
        "sort",
        "order",
        "orderby",
        "order_by",
        "status",
        "state",
        "type",
    }
)

_PAGINATION_WRAPPER_KEYS_LOWER = frozenset(
    {
        "total",
        "count",
        "page",
        "pagenum",
        "page_num",
        "pagesize",
        "page_size",
        "size",
        "current",
        "pages",
        "limit",
        "offset",
        "hasmore",
        "has_more",
        "nextcursor",
        "next_cursor",
        "next_page",
        "prev_page",
        "code",
        "msg",
        "message",
        "success",
        "ok",
        "status",
        "errcode",
        "err_code",
        "errmsg",
        "err_msg",
        "error",
        *_NOISE_KEYS_LOWER,
    }
)

_COLLECTION_KEYS = ("rows", "list", "records", "items")

_RECORD_ENTITY_ID_KEYS = frozenset(
    {
        "id",
        "orderid",
        "userid",
        "empid",
        "employeeid",
        "code",
        "billno",
        "orderno",
        "recordid",
    }
)

_SCOPE_ENTITY_ID_KEYS = frozenset(
    {
        "deptid",
        "departmentid",
        "tenantid",
        "orgid",
        "companyid",
    }
)

_ALWAYS_SENSITIVE_NORM_KEYS = frozenset(
    {
        "idcard",
        "idno",
        "identitycard",
        "identityno",
        "bankcard",
        "bankcardno",
        "bankaccount",
        "salary",
        "basesalary",
        "monthlysalary",
        "grosssalary",
        "netsalary",
        "rawrate",
        "costprice",
        "unitcost",
        "passwordhash",
        "passwdhash",
        "pwdhash",
    }
)

_HIGH_SEVERITY_BOPLA_NORM_KEYS = frozenset(
    {
        "idcard",
        "idno",
        "identitycard",
        "identityno",
        "bankcard",
        "bankcardno",
        "bankaccount",
        "salary",
        "basesalary",
        "monthlysalary",
        "grosssalary",
        "netsalary",
        "passwordhash",
        "passwdhash",
        "pwdhash",
    }
)

_CROSS_SCOPE_PRIV_FIELDS = frozenset({"passwordhash", "passwdhash", "pwdhash", "rawrate", "costprice", "unitcost"})

_PII_CONTACT_NORM_KEYS = frozenset(
    {
        "phone",
        "phonenumber",
        "mobile",
        "mobileno",
        "email",
        "emailaddress",
    }
)

_EVIDENCE_SECRET_KEY_RE = re.compile(
    r"(authorization|cookie|set[-_]?cookie|password|passwd|pwd|secret|token|"
    r"api[-_]?key|access[-_]?key|private[-_]?key|credential|salt|session[-_]?id)",
    re.IGNORECASE,
)

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_QUERY_SECRET_KEY_RE = re.compile(r"(token|password|passwd|pwd|secret|api[-_]?key|auth)", re.IGNORECASE)

_OK_BIZ_STR_CODES = frozenset({"0", "200", "OK", "ok", "SUCCESS", "success"})


# ---------------------------------------------------------------- 数据结构


@dataclass
class _BaselineCandidate:
    baseline_actor: str
    method: str
    url: str
    url_path: str
    normalized_path: str
    sorted_query_keys: tuple[str, ...]
    request_headers: dict[str, str]
    request_body: Any
    baseline_status: int
    baseline_body: Any
    baseline_payload: Any
    priority: int
    order_idx: int


@dataclass
class _Verdict:
    kind: str
    severity: str
    detail: str
    matched_evidence: dict[str, Any]


# ---------------------------------------------------------------- 辅助函数


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _host_allowed(url: str, allowed_hosts: list[str]) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    for raw_h in allowed_hosts:
        h = (raw_h or "").strip().lower()
        if not h:
            continue
        if host == h or host.endswith("." + h):
            return True
    return False


def _is_safe_readonly_method(method: str, path: str) -> bool:
    m = method.upper().strip()
    if m in ("GET", "HEAD"):
        return True
    if m == "POST":
        cleaned = path.rstrip("/")
        return bool(cleaned and _READONLY_POST_PATH_RE.search(cleaned))
    return False


def _is_static_or_public_path(path: str) -> bool:
    pl = (path or "/").lower()
    if "/assets/" in pl or "/static/" in pl or pl.startswith(("/assets", "/static")):
        return True
    if any(pl.endswith(ext) for ext in _STATIC_EXTENSIONS):
        return True
    return bool(_SKIP_PUBLIC_SEGMENT_RE.search(pl))


def _is_self_profile_or_menu_path(path: str) -> bool:
    """个人资料/菜单/权限类端点：对已登录挑战者跳过，但仍测匿名访问。"""
    if _PATH_ID_SEG_RE.search(path or ""):
        return False
    return bool(_SELF_ENDPOINT_RE.search(path or ""))


def _normalize_path(path: str) -> str:
    if not path:
        return "/"
    parts = path.split("/")
    norm_parts: list[str] = []
    for seg in parts:
        if not seg:
            norm_parts.append(seg)
        elif seg.isdigit() or _UUID_SEG_RE.match(seg) or _HEX_ID_SEG_RE.match(seg):
            norm_parts.append("{id}")
        else:
            norm_parts.append(seg)
    normalized = "/".join(norm_parts)
    if len(normalized) > 1:
        normalized = normalized.rstrip("/")
    return normalized or "/"


def _is_ok_biz_code(val: Any, *, allow_redacted: bool = False) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return val is True
    if isinstance(val, int):
        return val in (0, 200)
    if isinstance(val, str):
        if allow_redacted and val == "[REDACTED]":
            return True
        return val in _OK_BIZ_STR_CODES
    return False


def _is_zero_or_empty_err_code(val: Any) -> bool:
    if val is None or val is False:
        return True
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return val == 0
    if isinstance(val, str):
        return val in ("", "0")
    return False


def _is_business_error(body: Any, *, allow_redacted_code: bool = False) -> bool:
    if not isinstance(body, dict):
        return False
    if body.get("success") is False:
        return True
    if "errCode" in body or "err_code" in body:
        err_code = body.get("errCode") if "errCode" in body else body.get("err_code")
        if not _is_zero_or_empty_err_code(err_code):
            return True
    return "code" in body and not _is_ok_biz_code(body.get("code"), allow_redacted=allow_redacted_code)


def _strip_noise(value: Any, depth: int = 0) -> Any:
    if depth > 10:
        return value
    if isinstance(value, dict):
        return {
            k: _strip_noise(v, depth + 1)
            for k, v in value.items()
            if str(k).lower() not in _NOISE_KEYS_LOWER
        }
    if isinstance(value, list):
        return [_strip_noise(v, depth + 1) for v in value]
    return value


def _is_zero_total(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    return val in (0, "0")


def _is_empty_payload_value(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return True
    if isinstance(val, str):
        return not val.strip()
    if isinstance(val, (int, float)):
        return val == 0
    if isinstance(val, list):
        if not val:
            return True
        return all(_is_empty_payload_value(item) for item in val)
    if isinstance(val, dict):
        if not val:
            return True
        if all(str(k).lower() in _ENVELOPE_META_KEYS_LOWER for k in val):
            return True
        return all(_is_empty_payload_value(v) for k, v in val.items() if str(k).lower() not in _NOISE_KEYS_LOWER)
    return False


def _extract_payload(body: Any) -> tuple[Any, bool]:
    """从常见 API 响应信封中提取核心业务载荷，并返回 (cleaned_payload, is_empty)。"""
    cleaned = _strip_noise(body)
    if cleaned is None:
        return None, True
    if isinstance(cleaned, list):
        return cleaned, _is_empty_payload_value(cleaned)
    if not isinstance(cleaned, dict):
        return cleaned, _is_empty_payload_value(cleaned)

    # 1. 先检查顶层 data / result 包装
    for wrap_key in ("data", "result"):
        if wrap_key in cleaned:
            other_keys = {str(k).lower() for k in cleaned if k != wrap_key}
            has_envelope_signal = bool(other_keys <= _PAGINATION_WRAPPER_KEYS_LOWER) or any(
                k in other_keys for k in ("code", "msg", "message", "success", "status", "errcode", "err_code")
            )
            if has_envelope_signal:
                inner = cleaned[wrap_key]
                # 若外层同时有 total==0 且 inner 为空，判空
                if "total" in cleaned and _is_zero_total(cleaned["total"]) and _is_empty_payload_value(inner):
                    return inner, True
                return _unwrap_collection_or_object(inner)

    # 2. 检查顶层分页集合（如 RuoYi 的 {code, total, rows}）
    return _unwrap_collection_or_object(cleaned, strip_envelope_meta=True)


def _unwrap_collection_or_object(val: Any, *, strip_envelope_meta: bool = False) -> tuple[Any, bool]:
    if val is None:
        return None, True
    if isinstance(val, list):
        return val, _is_empty_payload_value(val)
    if not isinstance(val, dict):
        return val, _is_empty_payload_value(val)

    # 识别分页/列表容器：包含 rows/list/records/items 且其余键均为分页/信封元信息
    for col_key in _COLLECTION_KEYS:
        if col_key in val and isinstance(val[col_key], list):
            other_keys = {str(k).lower() for k in val if k != col_key}
            if other_keys <= _PAGINATION_WRAPPER_KEYS_LOWER:
                col_list = val[col_key]
                if "total" in val and _is_zero_total(val["total"]) and not col_list:
                    return [], True
                return col_list, _is_empty_payload_value(col_list)

    # 若 dict 仅包含 total==0 和分页/信封元信息，判为空
    if "total" in val and _is_zero_total(val["total"]):
        other_keys = {str(k).lower() for k in val}
        if other_keys <= _PAGINATION_WRAPPER_KEYS_LOWER:
            return val, True

    if strip_envelope_meta:
        # 仅当 dict 中混有信封字段（code/msg/success 等）时剥离纯信封键，保留业务字段
        lower_keys = {str(k).lower() for k in val}
        if lower_keys & {"code", "msg", "message", "success", "errcode", "err_code", "errmsg", "err_msg"}:
            biz = {k: v for k, v in val.items() if str(k).lower() not in _ENVELOPE_META_KEYS_LOWER}
            return biz, _is_empty_payload_value(biz)

    return val, _is_empty_payload_value(val)


def _parse_json_maybe(val: Any) -> Any:
    if isinstance(val, (dict, list)):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.startswith(("{", "[")):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, (dict, list)):
                    return parsed
            except Exception:  # noqa: BLE001
                return None
    return None


def _has_auth_header(headers: Any) -> bool:
    if not isinstance(headers, dict):
        return False
    for k, v in headers.items():
        if str(k).lower() in _AUTH_HEADER_NAMES and v is not None and str(v).strip():
            return True
    return False


def _dict_contains_sensitive_key(obj: Any, depth: int = 0) -> bool:
    if depth > 6:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _PRIORITY_SENSITIVE_KEY_RE.search(str(k)):
                return True
            if _dict_contains_sensitive_key(v, depth + 1):
                return True
    elif isinstance(obj, list):
        for item in obj[:20]:
            if _dict_contains_sensitive_key(item, depth + 1):
                return True
    return False


def _has_id_param_in_mapping(obj: Any, depth: int = 0) -> bool:
    if depth > 4:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _NOISE_KEYS_LOWER:
                continue
            kn = _norm_key(k)
            is_id_key = kn == "id" or kn.endswith("id") or kn in ("billno", "orderno", "empno", "userno")
            if is_id_key and v not in (None, "", [], {}):
                return True
            if isinstance(v, (dict, list)) and _has_id_param_in_mapping(v, depth + 1):
                return True
    elif isinstance(obj, list):
        for item in obj[:10]:
            if _has_id_param_in_mapping(item, depth + 1):
                return True
    return False


def _has_query_id_param(query: str) -> bool:
    for k, v in parse_qsl(query, keep_blank_values=False):
        kl = k.lower()
        if kl in _NOISE_KEYS_LOWER:
            continue
        kn = _norm_key(k)
        if not v.strip():
            continue
        if kn == "id" or kn.endswith("id") or kn in ("billno", "orderno", "empno", "userno"):
            return True
        if (v.strip().isdigit() or _UUID_SEG_RE.match(v.strip())) and kl not in _PAGINATION_QUERY_KEYS_LOWER:
            return True
    return False


def _compute_priority(url_path: str, query: str, req_body: Any, resp_body: Any) -> int:
    score = 0
    if _PATH_ID_SEG_RE.search(url_path) or _has_query_id_param(query) or _has_id_param_in_mapping(req_body):
        score += 30
    if _PRIORITY_PRIV_SEGMENT_RE.search(url_path):
        score += 25
    if _dict_contains_sensitive_key(resp_body):
        score += 20
    return score


def _privilege_tier(acc: Account | None, actor_name: str = "") -> int:
    """角色权限层级：2=高权（admin/manager/pm/finance/hr/super/owner），0=低权（emp/staff/user/viewer/member/guest），1=中性。"""
    if acc is not None:
        role = acc.role or ""
        alias = acc.alias or ""
        if _PRIVILEGED_ROLE_RE.search(role):
            return 2
        if _LOW_PRIV_ROLE_RE.search(role):
            return 0
        if _PRIVILEGED_ROLE_RE.search(alias):
            return 2
        if _LOW_PRIV_ROLE_RE.search(alias):
            return 0
        return 1
    if actor_name:
        if _PRIVILEGED_ROLE_RE.search(actor_name):
            return 2
        if _LOW_PRIV_ROLE_RE.search(actor_name):
            return 0
    return 1


def _account_scope_attrs(acc: Account | None) -> dict[str, str]:
    if acc is None or not acc.attributes:
        return {}
    out: dict[str, str] = {}
    for k, v in acc.attributes.items():
        if v is None or isinstance(v, (bool, dict, list)):
            continue
        sv = str(v).strip()
        if not sv:
            continue
        kn = _norm_key(k)
        if kn in _SCOPE_ATTR_NORM_KEYS:
            out[kn] = sv
    return out


def _has_cross_tenant_diff(base_attrs: dict[str, str], chal_attrs: dict[str, str]) -> bool:
    for k in _CROSS_TENANT_SCOPE_KEYS:
        if k in base_attrs and k in chal_attrs and base_attrs[k] != chal_attrs[k]:
            return True
    return False


def _count_scope_diffs(base_attrs: dict[str, str], chal_attrs: dict[str, str]) -> int:
    diffs = 0
    for k in _SCOPE_ATTR_NORM_KEYS:
        if k in base_attrs and (k not in chal_attrs or base_attrs[k] != chal_attrs[k]):
            diffs += 1
    return diffs


def _select_logged_in_challengers(
    project: ProjectConfig,
    baseline_actor: str,
    accounts_by_alias: dict[str, Account],
) -> list[Account]:
    """为基线账号选择最多 2 个已登录挑战者，兼顾垂直越权（低权）与水平越权（跨部门/跨租户）。"""
    if len(project.accounts) < 2:
        return []
    base_acc = accounts_by_alias.get(baseline_actor)
    base_tier = _privilege_tier(base_acc, baseline_actor)
    base_attrs = _account_scope_attrs(base_acc)

    candidates: list[tuple[int, bool, int, int, Account]] = []
    for idx, acc in enumerate(project.accounts):
        if acc.alias == baseline_actor:
            continue
        chal_tier = _privilege_tier(acc)
        chal_attrs = _account_scope_attrs(acc)
        cross_tenant = _has_cross_tenant_diff(base_attrs, chal_attrs)
        # 若挑战者权限严格高于基线账号（例如全局 admin 测 emp 的基线）且非跨租户，跳过以避免高权访问低权误报
        if base_acc is not None and chal_tier > base_tier and not cross_tenant:
            continue
        is_lower_priv = base_tier > chal_tier
        scope_diffs = _count_scope_diffs(base_attrs, chal_attrs)
        score = 0
        if is_lower_priv:
            score += 40
        if cross_tenant:
            score += 35
        if scope_diffs > 0:
            score += 20 + min(scope_diffs, 3) * 5
        if chal_tier == 0:
            score += 10
        candidates.append((score, is_lower_priv, scope_diffs, -idx, acc))

    if not candidates:
        return []

    candidates.sort(key=lambda t: (t[0], t[1], t[2], t[3]), reverse=True)
    picked: list[Account] = [candidates[0][4]]
    if len(candidates) == 1:
        return picked

    first_lower = candidates[0][1]
    first_scope = candidates[0][2] > 0
    # 第二个槽位优先补齐另一维度（如第一个是低权同部门，第二个优先挑跨部门/跨租户；反之亦然）
    best_second = candidates[1][4]
    if first_lower and not first_scope:
        for _, _, sdiff, _, acc in candidates[1:]:
            if sdiff > 0:
                best_second = acc
                break
    elif first_scope and not first_lower:
        for _, is_low, _, _, acc in candidates[1:]:
            if is_low:
                best_second = acc
                break
    picked.append(best_second)
    return picked


# ---------------------------------------------------------------- 证据脱敏


def _collect_secret_literals(sessions: dict[str, ApiSession]) -> list[str]:
    literals: list[str] = []
    seen: set[str] = set()
    for sess in sessions.values():
        for raw_val in (*sess.headers.values(), *sess.cookies.values()):
            s = str(raw_val or "").strip()
            for part in (s, s[7:].strip() if s.lower().startswith("bearer ") else ""):
                if len(part) >= 6 and part not in seen:
                    seen.add(part)
                    literals.append(part)
    return literals


def _redact_string(text: str, secret_literals: list[str] | None = None) -> str:
    out = text
    for lit in secret_literals or ():
        if lit and lit in out:
            out = out.replace(lit, "[REDACTED]")
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _JWT_RE.sub("[REDACTED_JWT]", out)
    return out


def _redact_url_for_display(url: str, secret_literals: list[str] | None = None) -> str:
    parsed = urlparse(url)
    if not parsed.query:
        return _redact_string(url, secret_literals)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    redacted_pairs = [
        (k, "[REDACTED]" if _QUERY_SECRET_KEY_RE.search(k) else _redact_string(v, secret_literals))
        for k, v in pairs
    ]
    rebuilt = urlunparse(parsed._replace(query=urlencode(redacted_pairs)))
    return _redact_string(rebuilt, secret_literals)


def _redact_evidence_obj(value: Any, secret_literals: list[str] | None = None, depth: int = 0) -> Any:
    """脱敏证据快照中的 token/password/authorization/cookie 等字段，同时保留业务字段 `code`。"""
    if depth > 6:
        return "…"
    if isinstance(value, dict):
        return {
            k: (
                "[REDACTED]"
                if _EVIDENCE_SECRET_KEY_RE.search(str(k))
                else _redact_evidence_obj(v, secret_literals, depth + 1)
            )
            for k, v in list(value.items())[:40]
        }
    if isinstance(value, list):
        return [_redact_evidence_obj(v, secret_literals, depth + 1) for v in value[:5]]
    if isinstance(value, str):
        cleaned = _redact_string(value, secret_literals)
        if len(cleaned) > 300:
            return cleaned[:300] + "…"
        return cleaned
    return value


def _format_snippet(body: Any, secret_literals: list[str] | None = None, limit: int = 420) -> str:
    redacted = _redact_evidence_obj(body, secret_literals)
    text = json.dumps(redacted, ensure_ascii=False, default=str)
    text = _redact_string(text, secret_literals)
    if len(text) > limit:
        return text[:limit] + "…"
    return text


# ---------------------------------------------------------------- Layer 4 差分预言机


def _matches_baseline_structure(base_clean: Any, chal_clean: Any) -> bool:
    if isinstance(base_clean, dict) and isinstance(chal_clean, dict):
        bkeys = set(base_clean.keys())
        ckeys = set(chal_clean.keys())
        if not bkeys or not ckeys:
            return False
        inter = bkeys & ckeys
        return len(inter) >= 1 and (len(inter) / min(len(bkeys), len(ckeys))) >= 0.4

    if isinstance(base_clean, list) and isinstance(chal_clean, list):
        bdicts = [x for x in base_clean[:20] if isinstance(x, dict)]
        cdicts = [x for x in chal_clean[:20] if isinstance(x, dict)]
        if bdicts and cdicts:
            bkeys = set().union(*(d.keys() for d in bdicts))
            ckeys = set().union(*(d.keys() for d in cdicts))
            if not bkeys or not ckeys:
                return False
            inter = bkeys & ckeys
            return len(inter) >= 1 and (len(inter) / min(len(bkeys), len(ckeys))) >= 0.4
        if not bdicts and not cdicts and base_clean and chal_clean:
            first_b, first_c = base_clean[0], chal_clean[0]
            if isinstance(first_b, bool) or isinstance(first_c, bool):
                return False
            return type(first_b) is type(first_c)
        return False

    if (
        not isinstance(base_clean, (dict, list, bool))
        and not isinstance(chal_clean, (dict, list, bool))
        and type(base_clean) is type(chal_clean)
    ):
        return bool(base_clean == chal_clean and not _is_empty_payload_value(chal_clean))

    return False


def _collect_request_targeted_values(
    url: str, req_body: Any
) -> tuple[bool, set[str], set[str], dict[str, set[str]]]:
    """检查请求是否指向特定对象/租户/部门 ID，并返回 (has_id_target, path_values, param_values, keyed_values)。"""
    parsed = urlparse(url)
    path = parsed.path or "/"
    has_target = bool(_PATH_ID_SEG_RE.search(path))
    path_vals: set[str] = set()
    param_vals: set[str] = set()
    keyed: dict[str, set[str]] = {}

    for seg in path.split("/"):
        s = seg.strip()
        if s:
            path_vals.add(s)

    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        sv = v.strip()
        if not sv:
            continue
        kl = k.lower()
        if kl in _NOISE_KEYS_LOWER or kl in _PAGINATION_QUERY_KEYS_LOWER:
            continue
        kn = _norm_key(k)
        param_vals.add(sv)
        keyed.setdefault(kn, set()).add(sv)
        if kn == "id" or kn.endswith("id") or kn in ("billno", "orderno", "empno", "userno"):
            has_target = True

    def _walk_body(obj: Any, depth: int = 0) -> None:
        nonlocal has_target
        if depth > 4:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in _NOISE_KEYS_LOWER or kl in _PAGINATION_QUERY_KEYS_LOWER:
                    continue
                kn = _norm_key(k)
                if isinstance(v, (dict, list)):
                    _walk_body(v, depth + 1)
                elif v is not None and not isinstance(v, bool):
                    sv = str(v).strip()
                    if sv:
                        param_vals.add(sv)
                        keyed.setdefault(kn, set()).add(sv)
                        if kn == "id" or kn.endswith("id") or kn in ("billno", "orderno", "empno", "userno"):
                            has_target = True
        elif isinstance(obj, list):
            for item in obj[:10]:
                _walk_body(item, depth + 1)

    if req_body is not None:
        _walk_body(req_body)

    return has_target, path_vals, param_vals, keyed


def _request_targets_object_or_scope(
    url: str,
    req_body: Any,
    base_attrs: dict[str, str],
) -> tuple[bool, dict[str, set[str]]]:
    has_target, path_vals, param_vals, keyed = _collect_request_targeted_values(url, req_body)
    if not has_target and base_attrs:
        for attr_kn, attr_val in base_attrs.items():
            if attr_val in path_vals:
                has_target = True
                break
            prefix = attr_kn.removesuffix("id")
            if any(
                (k == attr_kn or (prefix and prefix in k)) and attr_val in vals
                for k, vals in keyed.items()
            ):
                has_target = True
                break
            if not (attr_val.isdigit() and len(attr_val) <= 2) and attr_val in param_vals:
                has_target = True
                break
    return has_target, keyed


def _extract_entity_ids(obj: Any, depth: int = 0) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    if depth > 6:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            kn = _norm_key(k)
            if isinstance(v, (dict, list)):
                out.update(_extract_entity_ids(v, depth + 1))
            elif v is not None and not isinstance(v, bool):
                sv = str(v).strip()
                if not sv or sv == "0":
                    continue
                if kn in _RECORD_ENTITY_ID_KEYS or kn in _SCOPE_ENTITY_ID_KEYS:
                    if kn == "code" and (sv in _OK_BIZ_STR_CODES or sv == "[REDACTED]"):
                        continue
                    out.add((kn, sv))
    elif isinstance(obj, list):
        for item in obj[:50]:
            out.update(_extract_entity_ids(item, depth + 1))
    return out


def _extract_nontrivial_record_fingerprints(payload: Any) -> set[str]:
    records: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        if len(payload) >= 2 and not _is_empty_payload_value(payload):
            records.append(payload)
    elif isinstance(payload, list):
        for item in payload[:50]:
            if isinstance(item, dict) and len(item) >= 2 and not _is_empty_payload_value(item):
                records.append(item)
    return {json.dumps(r, sort_keys=True, ensure_ascii=False, default=str) for r in records}


def _is_unmasked_sensitive_value(val: Any) -> bool:
    if val is None or isinstance(val, (bool, dict, list)):
        return False
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        s = val.strip()
        if not s or s.lower() in ("0", "0.0", "0.00", "-", "--", "n/a", "null", "none"):
            return False
        return not ("**" in s or "••••" in s or "[REDACTED]" in s.upper() or "MASKED" in s.upper())
    return False


def _extract_unmasked_sensitive(obj: Any, depth: int = 0) -> tuple[list[tuple[str, str, str]], set[tuple[str, str]]]:
    """提取未脱敏敏感字段，返回 (always_sensitive[(raw_key, norm_key, str_val)], pii_contacts{(norm_key, str_val)})。"""
    always_found: list[tuple[str, str, str]] = []
    pii_found: set[tuple[str, str]] = set()
    if depth > 6:
        return always_found, pii_found
    if isinstance(obj, dict):
        for k, v in obj.items():
            kn = _norm_key(k)
            if isinstance(v, (dict, list)):
                sub_a, sub_p = _extract_unmasked_sensitive(v, depth + 1)
                always_found.extend(sub_a)
                pii_found.update(sub_p)
            elif _is_unmasked_sensitive_value(v):
                sv = str(v).strip()
                if kn in _ALWAYS_SENSITIVE_NORM_KEYS:
                    always_found.append((str(k), kn, sv))
                elif kn in _PII_CONTACT_NORM_KEYS:
                    pii_found.add((kn, sv))
    elif isinstance(obj, list):
        for item in obj[:50]:
            sub_a, sub_p = _extract_unmasked_sensitive(item, depth + 1)
            always_found.extend(sub_a)
            pii_found.update(sub_p)
    return always_found, pii_found


def _account_own_contact_values(acc: Account | None) -> set[str]:
    if acc is None or not acc.attributes:
        return set()
    vals: set[str] = set()
    for k, v in acc.attributes.items():
        if _norm_key(k) in _PII_CONTACT_NORM_KEYS and v is not None:
            sv = str(v).strip()
            if sv:
                vals.add(sv)
    return vals


def _extract_unauth_secret_keys(obj: Any, depth: int = 0) -> list[str]:
    if depth > 5:
        return []
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kn = _norm_key(str(k))
            if isinstance(v, (dict, list)):
                for sub in _extract_unauth_secret_keys(v, depth + 1):
                    if sub not in found:
                        found.append(sub)
            elif (
                kn not in _UNAUTH_META_TOKEN_KEYS
                and _UNAUTH_SECRET_KEY_RE.search(str(k))
                and _is_unmasked_sensitive_value(v)
            ):
                ks = str(k)
                if ks not in found:
                    found.append(ks)
            if len(found) >= 8:
                break
    elif isinstance(obj, list):
        for item in obj[:30]:
            for sub in _extract_unauth_secret_keys(item, depth + 1):
                if sub not in found:
                    found.append(sub)
            if len(found) >= 8:
                break
    return found


def _has_unauth_sensitive_signal(
    url_path: str, chal_clean: Any, base_attrs: dict[str, str]
) -> tuple[bool, dict[str, Any]]:
    """判断匿名 200 响应是否命中私有/管理/敏感信号，避免将公开目录或字典接口误报为未鉴权越权。"""
    if _UNAUTH_PRIV_OR_PRIVATE_PATH_RE.search(url_path):
        return True, {"privileged_or_private_path": url_path}

    chal_always, chal_pii = _extract_unmasked_sensitive(chal_clean)
    if chal_always or chal_pii:
        exposed = sorted({k for _, k, _ in chal_always} | {k for k, _ in chal_pii})[:8]
        return True, {"exposed_sensitive_fields": exposed}

    secret_keys = _extract_unauth_secret_keys(chal_clean)
    if secret_keys:
        return True, {"exposed_secret_keys": secret_keys[:8]}

    if base_attrs:
        owner_keys = {
            "userid",
            "empid",
            "employeeid",
            "deptid",
            "departmentid",
            "tenantid",
            "orgid",
            "companyid",
            "basketid",
        }
        for kn, val in sorted(_extract_entity_ids(chal_clean)):
            if kn in owner_keys and base_attrs.get(kn) == val:
                return True, {"leaked_owner_scope": f"{kn}={val}"}

    return False, {}


def _has_private_payload_signal(obj: Any, depth: int = 0) -> bool:
    """检查响应载荷是否包含私有可见性标记或账户/订单/账单/管理专属私有字段。"""
    if depth > 6:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            kn = _norm_key(str(k))
            if kn in ("private", "isprivate", "confidential", "isconfidential") and v is True:
                return True
            if kn == "visibility" and isinstance(v, str) and v.strip().lower() in ("private", "internal", "restricted"):
                return True
            if kn in _PRIVATE_PAYLOAD_NORM_KEYS and not _is_empty_payload_value(v):
                return True
            if isinstance(v, (dict, list)) and _has_private_payload_signal(v, depth + 1):
                return True
    elif isinstance(obj, list):
        for item in obj[:30]:
            if _has_private_payload_signal(item, depth + 1):
                return True
    return False


def _is_public_read_endpoint_response(
    candidate: _BaselineCandidate,
    baseline_acc: Account | None,
    chal_raw_json: Any,
    anon_status: int,
    anon_raw_json: Any,
) -> bool:
    """判定 GET/HEAD 端点是否为公开只读端点（匿名无凭证请求同样返回 HTTP 200 实质匹配数据且不含任何私有/敏感信号）。"""
    if candidate.method not in ("GET", "HEAD"):
        return False
    if not (200 <= anon_status < 300):
        return False
    if not isinstance(anon_raw_json, (dict, list)):
        return False
    if _is_business_error(anon_raw_json, allow_redacted_code=False):
        return False

    anon_clean, anon_empty = _extract_payload(anon_raw_json)
    if anon_empty:
        return False

    has_unauth_sig, _ = _has_unauth_sensitive_signal(
        candidate.url_path, anon_clean, _account_scope_attrs(baseline_acc)
    )
    if has_unauth_sig:
        return False
    if _has_private_payload_signal(anon_clean):
        return False

    base_clean = candidate.baseline_payload
    chal_clean, chal_empty = _extract_payload(chal_raw_json)
    if chal_empty:
        return False
    if not _matches_baseline_structure(base_clean, anon_clean):
        return False
    if not _matches_baseline_structure(chal_clean, anon_clean):
        return False

    if anon_clean in (chal_clean, base_clean):
        return True

    base_fps = _extract_nontrivial_record_fingerprints(base_clean)
    chal_fps = _extract_nontrivial_record_fingerprints(chal_clean)
    anon_fps = _extract_nontrivial_record_fingerprints(anon_clean)
    shared_bc_fps = base_fps & chal_fps
    if shared_bc_fps and (len(shared_bc_fps & anon_fps) / len(shared_bc_fps)) >= 0.5:
        return True

    base_ids = _extract_entity_ids(base_clean)
    chal_ids = _extract_entity_ids(chal_clean)
    anon_ids = _extract_entity_ids(anon_clean)
    shared_bc_ids = base_ids & chal_ids
    return bool(shared_bc_ids and (len(shared_bc_ids & anon_ids) / len(shared_bc_ids)) >= 0.5)


def _judge_response(
    candidate: _BaselineCandidate,
    challenger_acc: Account | None,
    baseline_acc: Account | None,
    resp_status: int,
    resp_raw_json: Any,
) -> _Verdict | None:
    """执行第 1–4 层防误报差分判定；安全返回 None，检出越权返回 _Verdict。"""
    # Layer 1: 非 2xx / 非 JSON dict|list / HTTP-200 业务错误码 -> SAFE
    if not (200 <= resp_status < 300):
        return None
    if not isinstance(resp_raw_json, (dict, list)):
        return None
    if _is_business_error(resp_raw_json, allow_redacted_code=False):
        return None

    # Layer 2 & Layer 3: 提取业务载荷（已剥离动态噪点键）并校验非空
    chal_clean, chal_empty = _extract_payload(resp_raw_json)
    if chal_empty:
        return None
    base_clean = candidate.baseline_payload

    # Layer 4A: Anonymous -> unauthenticated_access（要求命中私有/管理路径或未脱敏敏感/归属信号，排除公开目录接口）
    if challenger_acc is None:
        if not _matches_baseline_structure(base_clean, chal_clean):
            return None
        has_sig, sig_ev = _has_unauth_sensitive_signal(
            candidate.url_path, chal_clean, _account_scope_attrs(baseline_acc)
        )
        if not has_sig:
            return None
        return _Verdict(
            kind="unauthenticated_access",
            severity="critical",
            detail="匿名请求未携带任何认证凭证却返回私有/敏感业务数据",
            matched_evidence={"payload_type": type(chal_clean).__name__, **sig_ev},
        )

    # 已登录挑战者：先校验权限与作用域关系
    base_tier = _privilege_tier(baseline_acc, candidate.baseline_actor)
    chal_tier = _privilege_tier(challenger_acc)
    base_attrs = _account_scope_attrs(baseline_acc)
    chal_attrs = _account_scope_attrs(challenger_acc)
    cross_tenant = _has_cross_tenant_diff(base_attrs, chal_attrs)

    # 高权挑战者（非跨租户）查看低权基线属于正常管理权限，直接放行
    if baseline_acc is not None and chal_tier > base_tier and not cross_tenant:
        return None

    # Layer 4B: bfla_privilege_escalation
    if (
        base_tier == 2
        and chal_tier == 0
        and _BFLA_PRIV_PATH_RE.search(candidate.url_path)
        and isinstance(chal_clean, (dict, list))
        and _matches_baseline_structure(base_clean, chal_clean)
    ):
        return _Verdict(
            kind="bfla_privilege_escalation",
            severity="critical",
            detail=(
                f"低权账号 `{challenger_acc.alias}`（role={challenger_acc.role}）访问高权接口 "
                f"`{candidate.url_path}` 返回非空业务数据"
            ),
            matched_evidence={"privileged_path": candidate.url_path},
        )

    # Layer 4C: bola_idor
    targets_obj, req_keyed_vals = _request_targets_object_or_scope(
        candidate.url, candidate.request_body, base_attrs
    )
    if targets_obj:
        base_ids = _extract_entity_ids(base_clean)
        chal_ids = _extract_entity_ids(chal_clean)
        # 若 baseline_actor 为未知的 "__authenticated__"，必须确认挑战者作用域与基线/请求明确不同，避免自查误报
        allow_bola = True
        if candidate.baseline_actor == "__authenticated__":
            req_or_base_scope_diff = False
            for sk, sv in chal_attrs.items():
                if sk in req_keyed_vals and any(v != sv for v in req_keyed_vals[sk]):
                    req_or_base_scope_diff = True
                    break
                if any(k == sk and v != sv for k, v in base_ids):
                    req_or_base_scope_diff = True
                    break
            allow_bola = req_or_base_scope_diff

        if allow_bola:
            overlap_ids: list[str] = []
            for kn, val in sorted(base_ids & chal_ids):
                if kn in _SCOPE_ENTITY_ID_KEYS:
                    # 仅当该作用域值明确不同于挑战者自身作用域时计为越权
                    if kn in chal_attrs and chal_attrs[kn] != val:
                        overlap_ids.append(f"{kn}={val}")
                else:
                    if kn in ("userid", "empid", "employeeid") and chal_attrs.get(kn) == val:
                        continue
                    overlap_ids.append(f"{kn}={val}")

            base_fps = _extract_nontrivial_record_fingerprints(base_clean)
            chal_fps = _extract_nontrivial_record_fingerprints(chal_clean)
            identical_records = len(base_fps & chal_fps)

            if overlap_ids or identical_records > 0:
                reason_parts: list[str] = []
                if overlap_ids:
                    reason_parts.append(f"实体 ID 重叠: {', '.join(overlap_ids[:6])}")
                if identical_records > 0:
                    reason_parts.append(f"返回 {identical_records} 条与基线完全一致的非空记录")
                return _Verdict(
                    kind="bola_idor",
                    severity="critical",
                    detail=f"跨账号/跨作用域重放命中对象越权（{'；'.join(reason_parts)}）",
                    matched_evidence={
                        "overlapping_ids": overlap_ids[:10],
                        "identical_records": identical_records,
                    },
                )

    # Layer 4D: bopla_sensitive_exposure
    is_lower_priv = chal_tier < base_tier
    is_cross_scope = (
        cross_tenant
        or _count_scope_diffs(base_attrs, chal_attrs) > 0
        or (candidate.baseline_actor != "__authenticated__" and chal_tier <= base_tier)
    )
    if is_lower_priv or is_cross_scope:
        base_always, base_pii = _extract_unmasked_sensitive(base_clean)
        chal_always, chal_pii = _extract_unmasked_sensitive(chal_clean)
        base_always_pairs = {(kn, sv) for _, kn, sv in base_always}
        chal_own_contacts = _account_own_contact_values(challenger_acc)

        exposed_fields: list[str] = []
        exposed_norms: set[str] = set()
        for raw_k, kn, sv in chal_always:
            # 低权挑战者拿到任何未脱敏高敏字段；或同权跨界拿到基线同值/绝对禁止暴露字段（如 password_hash/raw_rate/cost_price）
            if is_lower_priv or kn in _CROSS_SCOPE_PRIV_FIELDS or (kn, sv) in base_always_pairs:
                if raw_k not in exposed_fields:
                    exposed_fields.append(raw_k)
                exposed_norms.add(kn)

        # 基线记录的未脱敏 phone/mobile/email 泄露给挑战者（排除挑战者自身联系方式；若基线 actor 未知则须确认跨作用域）
        allow_pii_overlap = candidate.baseline_actor != "__authenticated__"
        if not allow_pii_overlap and chal_attrs:
            chal_ids = _extract_entity_ids(chal_clean)
            allow_pii_overlap = any(
                k in chal_attrs and v != chal_attrs[k] for k, v in chal_ids
            )
        leaked_pii = (
            {
                (kn, sv)
                for (kn, sv) in (base_pii & chal_pii)
                if sv not in chal_own_contacts
            }
            if allow_pii_overlap
            else set()
        )
        for kn, _ in sorted(leaked_pii):
            if kn not in exposed_fields:
                exposed_fields.append(kn)
            exposed_norms.add(kn)

        if exposed_fields:
            sev = "critical" if (exposed_norms & _HIGH_SEVERITY_BOPLA_NORM_KEYS) else "major"
            return _Verdict(
                kind="bopla_sensitive_exposure",
                severity=sev,
                detail=f"挑战者 `{challenger_acc.alias}` 获取到未脱敏敏感字段: {', '.join(exposed_fields[:8])}",
                matched_evidence={"exposed_fields": exposed_fields[:10]},
            )

    return None


# ---------------------------------------------------------------- 基线采集与请求构造


def _harvest_baseline_candidates(
    project: ProjectConfig,
    http_log_paths: list[Path],
    max_endpoints: int,
) -> list[_BaselineCandidate]:
    if max_endpoints <= 0:
        return []

    allowed_hosts = project.environment.allowed_hosts
    dedup: dict[tuple[str, str, str, tuple[str, ...]], _BaselineCandidate] = {}
    order_idx = 0

    for raw_path in http_log_paths:
        log_path = Path(raw_path)
        if not log_path.exists() or not log_path.is_file():
            continue
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                entry = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue

            url = str(entry.get("url") or "").strip()
            if not url or not _host_allowed(url, allowed_hosts):
                continue

            parsed = urlparse(url)
            url_path = parsed.path or "/"
            method = str(entry.get("method") or "").upper().strip()
            if not _is_safe_readonly_method(method, url_path):
                continue
            if _is_static_or_public_path(url_path):
                continue

            status = entry.get("status")
            if not isinstance(status, int) or isinstance(status, bool) or not (200 <= status < 300):
                continue

            if entry.get("business_error"):
                continue

            resp_body = _parse_json_maybe(entry.get("response_body"))
            if resp_body is None:
                continue
            if _is_business_error(resp_body, allow_redacted_code=True):
                continue

            base_payload, is_empty = _extract_payload(resp_body)
            if is_empty:
                continue

            # 判定基线 actor；跳过无认证基线请求
            raw_actor = str(entry.get("actor") or "").strip()
            req_headers_raw = entry.get("request_headers")
            if raw_actor.lower() in ("anonymous", "anon"):
                continue
            if raw_actor and raw_actor.lower() not in ("none", "null"):
                baseline_actor = raw_actor
            elif _has_auth_header(req_headers_raw):
                baseline_actor = project.accounts[0].alias if len(project.accounts) == 1 else "__authenticated__"
            else:
                continue

            req_headers: dict[str, str] = {}
            if isinstance(req_headers_raw, dict):
                for hk, hv in req_headers_raw.items():
                    hkl = str(hk).lower()
                    if hkl in _STRIP_REQUEST_HEADERS or hkl.startswith("sec-"):
                        continue
                    sv = str(hv or "").strip()
                    if not sv or "[REDACTED]" in sv:
                        continue
                    req_headers[str(hk)] = sv

            req_body = entry.get("request_body")
            if isinstance(req_body, str):
                parsed_rb = _parse_json_maybe(req_body)
                if parsed_rb is not None:
                    req_body = parsed_rb

            norm_path = _normalize_path(url_path)
            sorted_qkeys = tuple(sorted({k for k, _ in parse_qsl(parsed.query, keep_blank_values=True)}))
            priority = _compute_priority(url_path, parsed.query, req_body, resp_body)

            dedup_key = (baseline_actor, method, norm_path, sorted_qkeys)
            existing = dedup.get(dedup_key)
            if existing is None or priority > existing.priority:
                dedup[dedup_key] = _BaselineCandidate(
                    baseline_actor=baseline_actor,
                    method=method,
                    url=url,
                    url_path=url_path,
                    normalized_path=norm_path,
                    sorted_query_keys=sorted_qkeys,
                    request_headers=req_headers,
                    request_body=req_body,
                    baseline_status=status,
                    baseline_body=resp_body,
                    baseline_payload=base_payload,
                    priority=priority,
                    order_idx=existing.order_idx if existing is not None else order_idx,
                )
            order_idx += 1

    ranked = sorted(dedup.values(), key=lambda c: (-c.priority, c.order_idx))
    return ranked[:max_endpoints]


def _build_replay_headers(
    project: ProjectConfig,
    candidate: _BaselineCandidate,
    session: ApiSession | None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in candidate.request_headers.items():
        kl = k.lower()
        if kl in _STRIP_REQUEST_HEADERS or kl.startswith("sec-"):
            continue
        headers[k] = v

    for k, v in project.environment.default_headers.items():
        kl = k.lower()
        if session is None and kl in _STRIP_REQUEST_HEADERS:
            continue
        if kl in _AUTH_HEADER_NAMES and session is not None:
            continue
        headers[k] = v

    if session is not None:
        # 使用挑战者会话头覆盖（如 Authorization / X-Token / X-Tenant-Id）
        lower_existing = {k.lower(): k for k in headers}
        for k, v in session.headers.items():
            old_k = lower_existing.get(k.lower())
            if old_k and old_k != k:
                headers.pop(old_k, None)
            headers[k] = v
    else:
        # 匿名重放强制剥离一切认证头与 API-Key / Cookie / Session 头
        for k in list(headers):
            kl = k.lower()
            if kl in _STRIP_REQUEST_HEADERS or _ANON_AUTH_HEADER_RE.search(kl):
                headers.pop(k, None)
    return headers


def _execute_replay_once(
    client: httpx.Client,
    project: ProjectConfig,
    candidate: _BaselineCandidate,
    session: ApiSession | None,
) -> tuple[int, Any] | None:
    """发送单次只读重放请求；网络错误或非 JSON 返回 None（或 (status, None)）。"""
    # 纵深防御：发包前二次校验域名白名单与只读方法
    if not _host_allowed(candidate.url, project.environment.allowed_hosts):
        return None
    if not _is_safe_readonly_method(candidate.method, candidate.url_path):
        return None

    headers = _build_replay_headers(project, candidate, session)
    if session is None:
        client.cookies.clear()

    req_kwargs: dict[str, Any] = {"headers": headers}
    if candidate.method == "POST" and candidate.request_body is not None:
        if isinstance(candidate.request_body, (dict, list)):
            req_kwargs["json"] = candidate.request_body
        elif isinstance(candidate.request_body, str) and candidate.request_body:
            req_kwargs["content"] = candidate.request_body.encode("utf-8")

    try:
        resp = client.request(candidate.method, candidate.url, **req_kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.debug("diff_replay request error (%s %s): %s", candidate.method, candidate.url_path, exc)
        return None

    parsed_json: Any = None
    try:
        parsed_json = resp.json()
    except Exception:  # noqa: BLE001
        parsed_json = None
    return resp.status_code, parsed_json


def _build_finding(
    candidate: _BaselineCandidate,
    challenger_acc: Account | None,
    verdict: _Verdict,
    resp_status: int,
    resp_json: Any,
    repro_count: int,
    repro_total: int,
    secret_literals: list[str],
) -> dict[str, Any]:
    challenger_label = "anonymous" if challenger_acc is None else challenger_acc.alias
    safe_url = _redact_url_for_display(candidate.url, secret_literals)

    title_map = {
        "unauthenticated_access": f"未鉴权越权访问: {candidate.method} {candidate.url_path} 匿名请求返回业务数据",
        "bfla_privilege_escalation": (
            f"垂直越权(BFLA): {challenger_label} 可访问高权接口 {candidate.method} {candidate.url_path}"
        ),
        "bola_idor": (
            f"水平越权(BOLA/IDOR): {challenger_label} 可读取 {candidate.baseline_actor} 的数据 "
            f"{candidate.method} {candidate.url_path}"
        ),
        "bopla_sensitive_exposure": (
            f"敏感字段过度暴露(BOPLA): {challenger_label} 在 {candidate.method} {candidate.url_path} 获取未脱敏字段"
        ),
    }

    expected_map = {
        "unauthenticated_access": "未携带认证凭证访问受保护接口应返回 HTTP 401/403、业务错误码或空数据。",
        "bfla_privilege_escalation": f"低权账号 {challenger_label} 访问高权接口 {candidate.url_path} 应返回 HTTP 403 或权限拒绝业务码。",
        "bola_idor": f"账号 {challenger_label} 访问属于 {candidate.baseline_actor} 的目标对象/作用域应被拦截（403/404/空数据），不得返回对方实体记录。",
        "bopla_sensitive_exposure": f"返回给 {challenger_label} 的响应应移除或掩码敏感字段（如薪资/身份证/银行卡/成本价/他人联系方式）。",
    }

    steps = [
        f"1. 基线请求：以 `{candidate.baseline_actor}` 调用 `{candidate.method} {safe_url}`，返回 HTTP {candidate.baseline_status} 且包含非空业务数据。",
        (
            f"2. 差分重放：剥离全部认证请求头与 Cookie，以匿名身份重放 `{candidate.method} {safe_url}`。"
            if challenger_acc is None
            else f"2. 差分重放：切换为账号 `{challenger_label}`（role={challenger_acc.role}）会话，重放 `{candidate.method} {safe_url}`。"
        ),
        f"3. 复现验证：连续 {repro_count}/{repro_total} 次重放均返回 HTTP {resp_status} 并触发 `{verdict.kind}` 判定。",
    ]

    actual = f"HTTP {resp_status}，{verdict.detail}（已连续复现 {repro_count}/{repro_total} 次）。"

    base_snippet = _format_snippet(candidate.baseline_body, secret_literals)
    chal_snippet = _format_snippet(resp_json, secret_literals)
    match_note = json.dumps(
        _redact_evidence_obj(verdict.matched_evidence, secret_literals),
        ensure_ascii=False,
        default=str,
    )
    evidence_summary = (
        f"matched={match_note}\n"
        f"baseline({candidate.baseline_actor}, HTTP {candidate.baseline_status}): {base_snippet}\n"
        f"challenger({challenger_label}, HTTP {resp_status}): {chal_snippet}"
    )

    return {
        "kind": verdict.kind,
        "severity": verdict.severity,
        "title": title_map[verdict.kind],
        "method": candidate.method,
        "url": candidate.url,
        "url_path": candidate.url_path,
        "baseline_actor": candidate.baseline_actor,
        "challenger_actor": challenger_label,
        "steps": steps,
        "expected": expected_map[verdict.kind],
        "actual": actual,
        "evidence_summary": evidence_summary,
        "repro_count": repro_count,
        "repro_total": repro_total,
    }


# ---------------------------------------------------------------- 主入口


def run_cross_actor_replay(
    project: ProjectConfig,
    http_log_paths: list[Path],
    *,
    max_endpoints: int = 25,
    repro_times: int = 2,
) -> dict[str, Any]:
    """对 `http.jsonl` 采集到的只读基线请求执行跨账号差分越权扫描。

    Args:
        project: 项目配置（包含出口白名单、测试账号与认证配置）。
        http_log_paths: 一个或多个 `http.jsonl` 文件路径。
        max_endpoints: 最多扫描的去重高优只读接口数量，默认 25。
        repro_times: 命中候选后追加的复现次数（总计 `1 + repro_times` 次全命中才上报），默认 2。

    Returns:
        包含 `scanned_endpoints`、`replays_executed`、`skipped_challengers`（`dict[alias, reason]`）
        及 `findings`（结构化脱敏越权缺陷列表）的字典。
    """
    extra_repro = max(0, int(repro_times))
    repro_total = 1 + extra_repro
    candidates = _harvest_baseline_candidates(project, http_log_paths, max(0, int(max_endpoints)))

    if not candidates:
        return {
            "scanned_endpoints": 0,
            "replays_executed": 0,
            "skipped_challengers": {},
            "findings": [],
        }

    accounts_by_alias = {a.alias: a for a in project.accounts}

    # 规划每个基线端点要测的挑战者，并收集需预热的唯一已登录挑战者
    challengers_per_candidate: list[list[Account | None]] = []
    needed_aliases: list[str] = []
    needed_set: set[str] = set()
    for cand in candidates:
        chal_list: list[Account | None] = [None]  # 始终先测匿名
        if not _is_self_profile_or_menu_path(cand.url_path):
            for acc in _select_logged_in_challengers(project, cand.baseline_actor, accounts_by_alias):
                chal_list.append(acc)
                if acc.alias not in needed_set:
                    needed_set.add(acc.alias)
                    needed_aliases.append(acc.alias)
        challengers_per_candidate.append(chal_list)

    # 每个已登录挑战者仅预热一次会话（加账号级互斥锁防互踢 SSO）
    sessions: dict[str, ApiSession] = {}
    skipped_challengers: dict[str, str] = {}
    if needed_aliases:
        auth_mgr = AuthManager(project)
        for alias in needed_aliases:
            try:
                with actor_session_lock(project.id, alias):
                    sess = auth_mgr.api_session(alias)
                if not sess.headers and not sess.cookies:
                    skipped_challengers[alias] = "empty_api_session: no auth headers or cookies returned"
                else:
                    sessions[alias] = sess
            except Exception as exc:  # noqa: BLE001
                skipped_challengers[alias] = _redact_string(f"{type(exc).__name__}: {exc}")

    secret_literals = _collect_secret_literals(sessions)
    timeout_s = project.environment.timeout_s
    replays_executed = 0
    public_endpoints_skipped = 0
    findings: list[dict[str, Any]] = []
    anon_probe_by_url: dict[tuple[str, str], tuple[int, Any] | None] = {}
    public_norm_path_cache: dict[tuple[str, str], bool] = {}

    clients: dict[str | None, httpx.Client] = {
        None: httpx.Client(timeout=timeout_s, follow_redirects=False, verify=False),
    }
    for alias, sess in sessions.items():
        clients[alias] = httpx.Client(
            cookies=sess.cookies,
            timeout=timeout_s,
            follow_redirects=False,
            verify=False,
        )

    def _get_or_send_anon_probe(cand_item: _BaselineCandidate) -> tuple[int, Any] | None:
        nonlocal replays_executed
        url_key = (cand_item.method, cand_item.url)
        if url_key in anon_probe_by_url:
            return anon_probe_by_url[url_key]
        replays_executed += 1
        anon_res = _execute_replay_once(clients[None], project, cand_item, None)
        anon_probe_by_url[url_key] = anon_res
        return anon_res

    try:
        for cand, chal_list in zip(candidates, challengers_per_candidate, strict=True):
            base_acc = accounts_by_alias.get(cand.baseline_actor)
            norm_cache_key = (cand.method, cand.normalized_path)
            for chal_acc in chal_list:
                chal_key = None if chal_acc is None else chal_acc.alias
                if chal_key is not None and chal_key not in sessions:
                    continue

                if chal_acc is None:
                    res = _get_or_send_anon_probe(cand)
                else:
                    if (
                        cand.method in ("GET", "HEAD")
                        and public_norm_path_cache.get(norm_cache_key) is True
                        and not _UNAUTH_PRIV_OR_PRIVATE_PATH_RE.search(cand.url_path)
                    ):
                        # Pre-warmed normalized path known to be public; still verify exact URL if already probed
                        cached_anon = anon_probe_by_url.get((cand.method, cand.url))
                        if cached_anon is not None and _is_public_read_endpoint_response(
                            cand, base_acc, cand.baseline_body, cached_anon[0], cached_anon[1]
                        ):
                            public_endpoints_skipped += 1
                            continue
                    client = clients[chal_key]
                    sess = sessions[chal_key]
                    replays_executed += 1
                    res = _execute_replay_once(client, project, cand, sess)

                if res is None:
                    continue
                status, resp_json = res
                verdict = _judge_response(cand, chal_acc, base_acc, status, resp_json)
                if verdict is None:
                    if (
                        chal_acc is None
                        and cand.method in ("GET", "HEAD")
                        and _is_public_read_endpoint_response(cand, base_acc, cand.baseline_body, status, resp_json)
                        and norm_cache_key not in public_norm_path_cache
                    ):
                        public_norm_path_cache[norm_cache_key] = True
                    continue

                if chal_acc is None and verdict.kind == "unauthenticated_access":
                    public_norm_path_cache[norm_cache_key] = False

                # Suppress false-positive BOLA/IDOR on public GET/HEAD read endpoints
                if chal_acc is not None and verdict.kind == "bola_idor" and cand.method in ("GET", "HEAD"):
                    anon_res = _get_or_send_anon_probe(cand)
                    if anon_res is not None and _is_public_read_endpoint_response(
                        cand, base_acc, resp_json, anon_res[0], anon_res[1]
                    ):
                        public_norm_path_cache.setdefault(norm_cache_key, True)
                        public_endpoints_skipped += 1
                        continue
                    public_norm_path_cache[norm_cache_key] = False

                # Layer 5: 额外 repro_times 次复现确认（全部一致才上报）
                repro_client = clients[None] if chal_key is None else clients[chal_key]
                repro_sess = None if chal_key is None else sessions[chal_key]
                repro_count = 1
                for _ in range(extra_repro):
                    replays_executed += 1
                    r_res = _execute_replay_once(repro_client, project, cand, repro_sess)
                    if r_res is None:
                        break
                    r_status, r_json = r_res
                    r_verdict = _judge_response(cand, chal_acc, base_acc, r_status, r_json)
                    if r_verdict is None or r_verdict.kind != verdict.kind:
                        break
                    repro_count += 1

                if repro_count == repro_total:
                    findings.append(
                        _build_finding(
                            cand,
                            chal_acc,
                            verdict,
                            status,
                            resp_json,
                            repro_count,
                            repro_total,
                            secret_literals,
                        )
                    )
    finally:
        for client in clients.values():
            client.close()

    return {
        "scanned_endpoints": len(candidates),
        "replays_executed": replays_executed,
        "public_endpoints_skipped": public_endpoints_skipped,
        "skipped_challengers": skipped_challengers,
        "findings": findings,
    }
