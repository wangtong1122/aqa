"""账号鉴权：默认采用「AI 自动看页面登录（ai_auto）」，同时兼容 4 种手动固定策略。

核心策略：
0. `ai_auto`（默认推荐）：用户只需提供测试账号（手机号/用户名/密码/固定验证码，或直接给 Token）和可选大白话说明；
   平台打开登录页后自动识别控件并由 AI 规划操作步骤（绝不向大模型发送明文密码/手机号/验证码，未配模型时自动走智能页面识别兜底），
   登录后自动捕获 Cookie 与 Authorization/Token 请求头，供页面测试和接口自动化共同复用。
1. `phone_test_mode`（高级手动）：全媒体 — 页面选测试模式、输手机号直登；接口按配置 POST 手机号。
2. `phone_sms`（高级手动）：工作号/智慧审计/全球通 H5 — 手机号 + 固定验证码（明文或 AES-ECB）。
3. `static_token`（高级手动）：直接配置固定 Authorization Token，免登录握手。
4. `custom_plugin`（高级手动）：加载项目 Python 插件（api_login / ui_login）。
5. `json_login`（兼容旧配置）：通用 JSON POST + JSONPath 提取 token。
"""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import inspect
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from jsonpath_ng import parse as jsonpath_parse

from aqa.config import Account, ProjectConfig
from aqa.secrets import decrypt_value

_LOGIN_SNAPSHOT_JS = """
() => {
  document.querySelectorAll('[data-aqa-login-idx]').forEach((el) => el.removeAttribute('data-aqa-login-idx'));
  const isVisible = (el) => {
    const st = window.getComputedStyle(el);
    if (!st || st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  const getLabel = (el) => {
    if (el.id) {
      const lb = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lb) return (lb.innerText || '').trim();
    }
    const parentLabel = el.closest('label, .el-form-item, .ant-form-item, .form-group, .field, mat-form-field, .mat-mdc-form-field');
    if (parentLabel) {
      const ml = parentLabel.querySelector('mat-label, label');
      return ((ml ? ml.innerText : parentLabel.innerText) || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
    }
    return '';
  };
  const nodes = Array.from(document.querySelectorAll(
    'input:not([type="hidden"]), button, [role="button"], [role="tab"], [role="checkbox"], a, label, .el-tabs__item, .van-tab, .el-radio, .el-checkbox, .ant-checkbox-wrapper, .van-checkbox'
  ));
  const elements = [];
  let idx = 0;
  for (const el of nodes) {
    if (el.closest('.cc-window, .cc-invisible, #cookieconsent')) continue;
    if (!isVisible(el)) continue;
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const type = (el.getAttribute('type') || '').toLowerCase();
    const text = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
    const placeholder = (el.getAttribute('placeholder') || '').trim().slice(0, 50);
    const name = (el.getAttribute('name') || el.id || '').trim().slice(0, 40);
    // 过滤无文本的非输入元素，保持快照紧凑
    if (tag !== 'input' && !text) continue;
    const innerCb = tag !== 'input' ? el.querySelector('input[type="checkbox"]') : null;
    const isWrapperCheckbox =
      tag !== 'input' &&
      Boolean(
        (innerCb && !isVisible(innerCb)) ||
          role === 'checkbox' ||
          el.classList.contains('el-checkbox') ||
          el.classList.contains('ant-checkbox-wrapper') ||
          el.classList.contains('van-checkbox')
      );
    const effectiveRole = isWrapperCheckbox ? (role || 'checkbox') : role;
    const checkedVal =
      tag === 'input' && (type === 'checkbox' || type === 'radio')
        ? Boolean(el.checked)
        : isWrapperCheckbox
          ? Boolean(
              (innerCb && innerCb.checked) ||
                el.classList.contains('is-checked') ||
                el.classList.contains('ant-checkbox-wrapper-checked') ||
                el.classList.contains('van-checkbox--checked') ||
                el.getAttribute('aria-checked') === 'true'
            )
          : undefined;
    el.setAttribute('data-aqa-login-idx', String(idx));
    const inOverlay = Boolean(el.closest('mat-dialog-container, [role="dialog"], .cc-window, .el-dialog, .ant-modal'));
    elements.push({
      idx,
      tag,
      role: effectiveRole,
      type,
      name,
      placeholder,
      text,
      aria_label: (el.getAttribute('aria-label') || '').trim().slice(0, 60),
      in_overlay: inOverlay,
      label: tag === 'input' ? getLabel(el) : '',
      checked: checkedVal,
      value_len: tag === 'input' && type !== 'checkbox' && type !== 'radio' ? (el.value || '').length : undefined,
    });
    idx += 1;
    if (idx >= 60) break;
  }
  return { url: location.href, title: document.title || '', elements };
}
"""

_TOKEN_KEY_RE = re.compile(r"(?:^|_|-)(access_?token|token|auth_?token|jwt|satoken|authorization|bearer)(?:$|_|-)", re.IGNORECASE)
_AUTH_HEADER_KEYS = ("authorization", "x-access-token", "x-token", "token", "satoken")
_CONTEXT_HEADER_KEYS = ("x-company-id", "x-team-id", "x-current-department", "x-tenant-id", "x-org-id")

MANAGED_ACCOUNT_MUTATION_REASON = (
    "AQA 托管账号防污染护栏：禁止修改、重置或注销平台共享托管测试账号凭证；"
    "请在脚本 setup 中动态注册 [AQA-TEST] 临时账号测试改密/重置/注销逻辑。"
)

_ACCOUNT_IDENT_KEYS = frozenset({"email", "username", "user", "phone", "mobile", "tel", "account", "login"})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_GET_PASSWORD_PATH_RE = re.compile(
    r"(?:change[-_]?password|reset[-_]?password|update[-_]?password|new[-_]?password|set[-_]?password|password/change|password/reset)",
    re.IGNORECASE,
)
_GET_PASSWORD_QUERY_KEYS = frozenset(
    {
        "current",
        "new",
        "repeat",
        "password",
        "newpassword",
        "new_password",
        "oldpassword",
        "old_password",
        "confirmpassword",
        "confirm_password",
        "passwd",
        "pwd",
    }
)
_DESTRUCTIVE_CRED_PATH_RE = re.compile(
    r"(?:change[-_]?password|reset[-_]?password|update[-_]?password|new[-_]?password|set[-_]?password|"
    r"forgot[-_]?password|delete[-_]?account|close[-_]?account|deactivate[-_]?account|cancel[-_]?account|"
    r"unregister|data[-_]?erasure|(?:/|[-_])erase(?:/|$|[-_])|/password(?:/|$)|/passwd(?:/|$)|/pwd(?:/|$))",
    re.IGNORECASE,
)
_USER_RESOURCE_PATH_RE = re.compile(
    r"/(?:api(?:/v\d+)?/users/[^/]+|rest/user(?:/.*)?)(?:/|$)",
    re.IGNORECASE,
)
_SENSITIVE_USER_FIELD_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "newpassword",
        "new_password",
        "repeat",
        "deluxetoken",
        "deluxe_token",
        "deletedat",
        "deleted_at",
        "deleted",
        "isactive",
        "is_active",
        "disabled",
        "email",
        "totpsecret",
        "totp_secret",
    }
)


def _collect_managed_account_targets(project: ProjectConfig) -> tuple[set[str], set[str]]:
    """收集项目托管账号别名及其已知 email/username/phone 标识（仅作内存比对，绝不外泄）。"""
    aliases: set[str] = set()
    identifiers: set[str] = set()
    for acc in project.accounts:
        alias = (acc.alias or "").strip()
        if alias:
            aliases.add(alias)
            identifiers.add(alias.lower())
        for k, v in (acc.attributes or {}).items():
            if not isinstance(v, str):
                continue
            val = v.strip()
            if not val:
                continue
            kl = str(k).strip().lower()
            if kl in _ACCOUNT_IDENT_KEYS or any(tok in kl for tok in ("email", "user", "phone", "mobile")) or "@" in val:
                identifiers.add(val.lower())
        for k, raw_val in (acc.credentials or {}).items():
            kl = str(k).strip().lower()
            if kl not in _ACCOUNT_IDENT_KEYS and not any(tok in kl for tok in ("email", "user", "phone", "mobile")):
                continue
            with contextlib.suppress(Exception):
                plain = decrypt_value(str(raw_val)).strip()
                if plain:
                    identifiers.add(plain.lower())
    return aliases, identifiers


def _walk_payload_structure(obj: Any, keys_out: set[str], vals_out: set[str], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k).strip().lower()
            if ks:
                keys_out.add(ks)
            _walk_payload_structure(v, keys_out, vals_out, depth + 1)
    elif isinstance(obj, list):
        for item in obj[:100]:
            _walk_payload_structure(item, keys_out, vals_out, depth + 1)
    elif isinstance(obj, str):
        s = obj.strip().lower()
        if s:
            vals_out.add(s)


def _parse_request_payload(body: Any) -> tuple[set[str], set[str], str]:
    keys_out: set[str] = set()
    vals_out: set[str] = set()
    if body is None:
        return keys_out, vals_out, ""
    if isinstance(body, (dict, list)):
        _walk_payload_structure(body, keys_out, vals_out)
        return keys_out, vals_out, ""
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", "replace").strip()
    elif isinstance(body, str):
        text = body.strip()
    else:
        text = str(body).strip()
    if not text:
        return keys_out, vals_out, ""
    with contextlib.suppress(Exception):
        parsed = json.loads(text)
        if isinstance(parsed, (dict, list)):
            _walk_payload_structure(parsed, keys_out, vals_out)
            return keys_out, vals_out, ""
    if "=" in text:
        qs = parse_qs(text, keep_blank_values=True)
        if qs:
            for k, vs in qs.items():
                ks = k.strip().lower()
                if ks:
                    keys_out.add(ks)
                for v in vs:
                    vs_clean = v.strip().lower()
                    if vs_clean:
                        vals_out.add(vs_clean)
            return keys_out, vals_out, ""
    return keys_out, vals_out, text.lower()


def _detect_managed_account_mutation(
    project: ProjectConfig,
    actor_alias: str | None,
    method: str,
    url: str,
    body: Any = None,
) -> str | None:
    method_u = (method or "GET").strip().upper()
    parsed = urlparse(str(url or ""))
    path = unquote(parsed.path or "").lower()
    qs = parse_qs(parsed.query, keep_blank_values=True)
    query_keys = {k.strip().lower() for k in qs if k.strip()}
    query_vals = {v.strip().lower() for vs in qs.values() for v in vs if v.strip()}
    body_keys, body_vals, raw_body = _parse_request_payload(body)

    is_destructive = False
    if method_u == "GET":
        if _GET_PASSWORD_PATH_RE.search(path) and (
            bool(query_keys & _GET_PASSWORD_QUERY_KEYS)
            or any("pass" in k or "pwd" in k for k in query_keys)
        ):
            is_destructive = True
    elif method_u in _MUTATING_METHODS:
        if _DESTRUCTIVE_CRED_PATH_RE.search(path):
            is_destructive = True
        elif _USER_RESOURCE_PATH_RE.search(path):
            if method_u == "DELETE":
                is_destructive = True
            elif method_u in ("PUT", "PATCH"):
                all_keys = body_keys | query_keys
                if all_keys & _SENSITIVE_USER_FIELD_KEYS or (
                    raw_body
                    and any(
                        re.search(rf"\b{re.escape(k)}\b", raw_body)
                        for k in ("password", "passwd", "deluxetoken", "deluxe_token", "deletedat", "deleted_at")
                    )
                ):
                    is_destructive = True

    if not is_destructive:
        return None

    managed_aliases, managed_identifiers = _collect_managed_account_targets(project)
    alias_clean = (actor_alias or "").strip()
    if alias_clean and alias_clean in managed_aliases:
        return MANAGED_ACCOUNT_MUTATION_REASON

    path_segments = {seg.strip().lower() for seg in path.split("/") if seg.strip()}
    candidate_vals = query_vals | body_vals | path_segments
    if candidate_vals & managed_identifiers:
        return MANAGED_ACCOUNT_MUTATION_REASON

    if raw_body:
        for ident in managed_identifiers:
            if len(ident) >= 3 and re.search(rf"(?<![a-z0-9_.+-]){re.escape(ident)}(?![a-z0-9_.+-])", raw_body):
                return MANAGED_ACCOUNT_MUTATION_REASON

    return None


def check_managed_account_mutation(
    project: ProjectConfig,
    actor_alias: str | None,
    method: str,
    url: str,
    body: Any = None,
) -> str | None:
    """托管账号防污染护栏：禁止对平台共享托管账号执行改密、重置密码、注销/擦除或敏感账户字段变更。"""
    if os.environ.get("AQA_ALLOW_MANAGED_CRED_MUTATION") == "1":
        return None
    return _detect_managed_account_mutation(project, actor_alias, method, url, body)


def _extract_token_from_obj(obj: Any, depth: int = 0) -> str:
    if depth > 5:
        return ""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and len(v) >= 8 and _TOKEN_KEY_RE.search(str(k)):
                return v
        for v in obj.values():
            found = _extract_token_from_obj(v, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj[:10]:
            found = _extract_token_from_obj(item, depth + 1)
            if found:
                return found
    return ""


def _resolve_login_url(ctx: AuthContext, base: str) -> str:
    opts = ctx.options
    explicit = opts.get(f"{base}_login_url") or opts.get("login_url") or opts.get(f"{base}_login_path") or opts.get("web_login_path")
    base_url = ctx.base_urls.get(base) or next(iter(ctx.base_urls.values()), "")
    if explicit:
        s = str(explicit)
        return s if s.startswith(("http://", "https://")) else urljoin(base_url.rstrip("/") + "/", s.lstrip("/"))
    return base_url or "/"


def _plan_login_with_llm(
    snapshot: dict[str, Any], available_cred_keys: list[str], login_hint: str, project_id: str
) -> list[dict[str, Any]] | None:
    """调用大模型分析登录页控件结构并返回操作计划；绝不发送任何明文账号/密码/验证码。"""
    proxy_url = os.environ.get("AQA_PROXY_URL", "").strip()
    secret = os.environ.get("AQA_TASK_TOKEN_SECRET", "").strip()
    if not proxy_url or len(secret) < 32:
        return None
    try:
        from aqa.config import load_models
        from aqa.secrets import sign_task_token

        alias = load_models().model_for("ai_login")
        tok = sign_task_token(secret, task_id="ai-login", project=project_id, workflow="ai_login", model=alias)
        prompt = (
            "你是自动化测试登录助手。请根据下面登录页的可交互控件清单、可用的凭证字段名（仅字段名，不含真实值）和登录说明，"
            "输出完成登录所需的 JSON 步骤数组（只输出纯 JSON 数组，不要解释）。\n"
            "每个步骤支持字段：\n"
            '- {"action":"click","idx":<控件idx>}\n'
            '- {"action":"fill","idx":<控件idx>,"cred_key":"<从可用凭证字段名中选一个>"}\n'
            '- {"action":"check","idx":<复选框idx>}\n'
            "规则：\n"
            "1. 如果页面存在遮挡登录表单的欢迎弹窗/引导弹窗/Cookie 横幅（in_overlay=true 且不含登录输入框，如 Dismiss/Close Welcome/Me want it/Accept/关闭/我知道了），请先点击关闭弹窗；如果需要先切换登录方式（如「测试模式」「验证码登录」「密码登录」），也放在第一步。\n"
            "2. 禁止点击「获取验证码」「发送验证码」「注册」「忘记密码」。\n"
            "3. 若页面已有同意协议复选框且未勾选，请在点登录前勾选它。\n\n"
            f"可用凭证字段名：{json.dumps(available_cred_keys, ensure_ascii=False)}\n"
            f"人工补充说明：{login_hint or '无'}\n"
            f"当前页面：{snapshot.get('url')}（{snapshot.get('title')}）\n"
            f"控件清单：\n{json.dumps(snapshot.get('elements') or [], ensure_ascii=False)}"
        )
        r = httpx.post(
            f"{proxy_url.rstrip('/')}/v1/messages",
            headers={"Content-Type": "application/json", "anthropic-version": "2023-06-01", "Authorization": f"Bearer {tok}"},
            json={"model": alias, "max_tokens": 2048, "messages": [{"role": "user", "content": prompt}]},
            timeout=35.0,
        )
        if r.status_code != 200:
            return None
        blocks = r.json().get("content") or []
        txt = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
        txt = re.sub(r"<think>[\s\S]*?</think>", "", txt, flags=re.IGNORECASE).strip()
        m = re.search(r"\[[\s\S]*\]", txt)
        if not m:
            return None
        parsed = json.loads(m.group(0))
        return parsed if isinstance(parsed, list) else None
    except Exception:  # noqa: BLE001
        return None


def _plan_login_heuristic(
    snapshot: dict[str, Any], available_cred_keys: list[str], login_hint: str, *, allow_mode_switch: bool = True
) -> tuple[list[dict[str, Any]], bool]:
    """智能自适应页面登录规划器（零硬编码选择器，供无模型或模型兜底时直接使用）。

    返回 (steps, switched_mode)。若先切换了登录页签/模式，会返回 switched_mode=True 以便刷新 DOM 后再填表。
    """
    elements: list[dict[str, Any]] = snapshot.get("elements") or []
    avail = set(available_cred_keys)
    has_phone = "phone" in avail
    has_user = bool({"username", "email"} & avail)
    user_cred_key = "email" if "email" in avail and "username" not in avail else "username"
    has_code = bool({"sms_code", "code"} & avail)
    has_pwd = "password" in avail

    # 1. 检测是否需要先切换登录方式（测试模式 / 验证码登录 / 密码登录 / 备注关键词）
    inputs = [el for el in elements if el.get("tag") == "input" and el.get("type") not in ("checkbox", "radio", "submit", "button")]

    def _meta(el: dict[str, Any]) -> str:
        return f"{el.get('placeholder', '')} {el.get('label', '')} {el.get('name', '')} {el.get('type', '')}".lower()

    has_visible_phone = any(el.get("type") == "tel" or re.search(r"手机|mobile|phone|tel", _meta(el)) for el in inputs)
    has_visible_code = any(re.search(r"验证码|动态码|短信|sms|otp|code|captcha", _meta(el)) for el in inputs)
    has_visible_pwd = any(el.get("type") == "password" or re.search(r"密码|pass|pwd", _meta(el)) for el in inputs)

    if allow_mode_switch:
        mode_patterns: list[re.Pattern[str]] = []
        if "测试模式" in login_hint or (has_phone and not has_code and not has_pwd):
            mode_patterns.append(re.compile(r"测试模式|测试登录|免密登录", re.IGNORECASE))
        if ("验证码" in login_hint or (has_phone and has_code and not has_pwd)) and not (has_visible_phone and has_visible_code):
            mode_patterns.append(re.compile(r"验证码登录|短信登录|手机登录", re.IGNORECASE))
        if ("密码" in login_hint or (has_pwd and not has_code)) and not has_visible_pwd:
            mode_patterns.append(re.compile(r"密码登录|账号密码|账号登录", re.IGNORECASE))
        for pat in mode_patterns:
            for el in elements:
                if el.get("tag") == "input" and el.get("type") not in ("radio", "button", "submit"):
                    continue
                txt = el.get("text") or ""
                if txt and len(txt) <= 18 and pat.search(txt):
                    return [{"action": "click", "idx": el["idx"], "reason": f"切换登录方式：{txt}"}], True

    steps: list[dict[str, Any]] = []
    used_idx: set[int] = set()

    def _pick_input(pattern: re.Pattern[str], prefer_type: str = "") -> dict[str, Any] | None:
        for el in inputs:
            if el["idx"] in used_idx:
                continue
            if prefer_type and el.get("type") == prefer_type:
                return el
            if pattern.search(_meta(el)):
                return el
        return None

    # 2. 按语义匹配各输入框（绝不写死 selector）
    if "company" in avail or "tenant" in avail:
        ck = "company" if "company" in avail else "tenant"
        target = _pick_input(re.compile(r"企业|公司|租户|company|tenant|corp"))
        if target:
            used_idx.add(target["idx"])
            steps.append({"action": "fill", "idx": target["idx"], "cred_key": ck})

    if has_phone:
        target = _pick_input(re.compile(r"手机|mobile|phone|tel"), prefer_type="tel")
        if not target and not has_user:
            target = next((el for el in inputs if el["idx"] not in used_idx and el.get("type") != "password"), None)
        if target:
            used_idx.add(target["idx"])
            steps.append({"action": "fill", "idx": target["idx"], "cred_key": "phone"})

    if has_user:
        target = _pick_input(re.compile(r"用户名|账号|账户|工号|邮箱|user|account|email|login"))
        if not target:
            target = next((el for el in inputs if el["idx"] not in used_idx and el.get("type") != "password"), None)
        if target:
            used_idx.add(target["idx"])
            steps.append({"action": "fill", "idx": target["idx"], "cred_key": user_cred_key})

    if has_code:
        ck = "sms_code" if "sms_code" in avail else "code"
        target = _pick_input(re.compile(r"验证码|动态码|短信|sms|otp|code|captcha"))
        if target:
            used_idx.add(target["idx"])
            steps.append({"action": "fill", "idx": target["idx"], "cred_key": ck})

    if has_pwd:
        target = _pick_input(re.compile(r"密码|pass|pwd"), prefer_type="password")
        if target:
            used_idx.add(target["idx"])
            steps.append({"action": "fill", "idx": target["idx"], "cred_key": "password"})

    # 3. 协议复选框自动勾选
    agree_re = re.compile(r"同意|协议|隐私|条款|agree|policy|terms", re.IGNORECASE)
    for el in elements:
        is_cb = (el.get("tag") == "input" and el.get("type") == "checkbox") or el.get("role") == "checkbox"
        if (
            is_cb
            and not el.get("checked")
            and agree_re.search(f"{el.get('label', '')} {el.get('text', '')}")
        ):
            steps.append({"action": "check", "idx": el["idx"]})
            break

    # 4. 提交按钮（排除“获取验证码”等干扰按钮）
    submit_re = re.compile(r"(登录|登\s*录|立即登录|进入系统|确认登录|sign\s*in|log\s*in)", re.IGNORECASE)
    ignore_re = re.compile(r"(验证码|注册|忘记|找回|取消|切换|测试模式|密码登录|短信登录|手机登录)", re.IGNORECASE)
    for el in elements:
        if el.get("tag") not in ("button", "input", "a") and el.get("role") != "button":
            continue
        if el.get("tag") == "input" and el.get("type") not in ("submit", "button"):
            continue
        txt = (el.get("text") or "").strip()
        if txt and submit_re.search(txt) and not ignore_re.search(txt):
            steps.append({"action": "click", "idx": el["idx"]})
            break

    return steps, False


def _is_checkbox_wrapper(loc: Any) -> bool:
    try:
        return bool(
            loc.evaluate(
                """(el) => {
                  const tag = el.tagName.toLowerCase();
                  if (tag === 'input') return false;
                  return Boolean(
                    el.classList.contains('el-checkbox') ||
                    el.classList.contains('ant-checkbox-wrapper') ||
                    el.classList.contains('van-checkbox') ||
                    el.getAttribute('role') === 'checkbox' ||
                    el.querySelector('input[type="checkbox"]')
                  );
                }"""
            )
        )
    except Exception:  # noqa: BLE001
        return False


def _check_login_checkbox(loc: Any) -> None:
    """安全勾选原生或 UI 组件库（Element UI / Ant Design / Vant）复选框，避开协议弹窗链接。"""
    already = False
    with contextlib.suppress(Exception):
        already = bool(
            loc.evaluate(
                """(el) => {
                  const cb = el.tagName.toLowerCase() === 'input' ? el : el.querySelector('input[type="checkbox"]');
                  return Boolean(
                    (cb && cb.checked) ||
                    el.classList.contains('is-checked') ||
                    el.classList.contains('ant-checkbox-wrapper-checked') ||
                    el.classList.contains('van-checkbox--checked') ||
                    el.getAttribute('aria-checked') === 'true'
                  );
                }"""
            )
        )
    if already:
        return
    tag_name = ""
    with contextlib.suppress(Exception):
        tag_name = str(loc.evaluate("(el) => el.tagName.toLowerCase()") or "")
    if tag_name == "input":
        loc.check(timeout=3000)
        return
    inner_box = loc.locator(".el-checkbox__inner, .ant-checkbox-inner, .van-checkbox__icon, .el-checkbox__input").first
    if inner_box.count() > 0:
        inner_box.click(timeout=3000)
        return
    inner_cb = loc.locator('input[type="checkbox"]').first
    if inner_cb.count() > 0:
        inner_cb.check(timeout=3000, force=True)
        return
    loc.click(timeout=3000)


def _execute_login_steps(page: Any, steps: list[dict[str, Any]], creds: dict[str, str]) -> bool:
    """在本地 Playwright 执行动作计划，仅在本地填充解密后的真实凭证。"""
    submitted = False
    for step_idx, st in enumerate(steps):
        action = str(st.get("action") or "").lower()
        idx = st.get("idx")
        if idx is None:
            continue
        loc = page.locator(f'[data-aqa-login-idx="{idx}"]').first
        if loc.count() == 0:
            continue
        if action == "fill":
            ck = str(st.get("cred_key") or "")
            val = (
                creds.get(ck)
                or (creds.get("code") if ck == "sms_code" else creds.get("sms_code") if ck == "code" else "")
                or (creds.get("email") if ck == "username" else creds.get("username") if ck == "email" else "")
            )
            if val:
                loc.fill(val, timeout=5000)
        elif action == "check":
            with contextlib.suppress(Exception):
                _check_login_checkbox(loc)
        elif action == "click":
            visible = False
            with contextlib.suppress(Exception):
                visible = bool(loc.is_visible())
            if not visible:
                continue
            has_later_fill = any(
                str(later.get("action") or "").lower() == "fill" for later in steps[step_idx + 1 :]
            )
            has_later_click = any(
                str(later.get("action") or "").lower() == "click" for later in steps[step_idx + 1 :]
            )
            if _is_checkbox_wrapper(loc):
                with contextlib.suppress(Exception):
                    _check_login_checkbox(loc)
                if not has_later_fill and not has_later_click:
                    submitted = True
            elif has_later_fill:
                with contextlib.suppress(Exception):
                    loc.click(timeout=2500)
            else:
                loc.click(timeout=5000)
                submitted = True
    return submitted


def _ai_auto_ui_login(ctx: AuthContext, page: Any, account: Account, creds: dict[str, str], base: str = "web") -> ApiSession:
    """AI 自动看页面完成登录，并自动捕获 Cookie + 认证 Token 请求头。"""
    # 若该账号只配置了直接 Token（无账号/手机号/密码），免开登录表单直接注入 Token
    if (creds.get("token") or creds.get("authorization")) and not (creds.get("phone") or creds.get("username") or creds.get("password")):
        sess = _static_token_login(ctx, account, creds)
        if sess.headers:
            page.context.set_extra_http_headers(sess.headers)
        ls_key = ctx.options.get("local_storage_key")
        if ls_key and sess.headers:
            token_val = next(iter(sess.headers.values()))
            page.add_init_script(f"window.localStorage.setItem({ls_key!r}, {token_val!r});")
        return sess

    captured_headers: dict[str, str] = {}
    captured_context_headers: dict[str, str] = {}
    captured_resp_tokens: list[str] = []

    def _on_response(resp: Any) -> None:
        if resp.status >= 400:
            return
        ct = (resp.headers.get("content-type") or "").lower()
        if "json" not in ct:
            return
        with contextlib.suppress(Exception):
            tok = _extract_token_from_obj(resp.json())
            if tok:
                captured_resp_tokens.append(tok)

    def _on_request(req: Any) -> None:
        hdrs = req.headers or {}
        for k, v in hdrs.items():
            kl = k.lower()
            if kl in _AUTH_HEADER_KEYS and v and len(str(v)) >= 8:
                canonical = "Authorization" if kl == "authorization" else k
                captured_headers[canonical] = str(v)
            elif kl in _CONTEXT_HEADER_KEYS and v is not None and str(v).strip() != "":
                captured_context_headers[kl] = str(v).strip()

    page.on("response", _on_response)
    page.on("request", _on_request)

    try:
        login_url = _resolve_login_url(ctx, base)
        page.goto(login_url, wait_until="domcontentloaded", timeout=20000)
        with contextlib.suppress(Exception):
            page.wait_for_load_state("networkidle", timeout=4000)

        # 先自动关闭遮挡登录表单的常见欢迎弹窗/Cookie 横幅（如 Angular Material Welcome Dialog / cc-dismiss）
        for dismiss_sel in (
            'button[aria-label*="Close Welcome" i]',
            'mat-dialog-container button.close-dialog',
            '.cc-btn.cc-dismiss',
            'a[aria-label="dismiss cookie message"]',
        ):
            with contextlib.suppress(Exception):
                btn = page.locator(dismiss_sel).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=2000)
                    page.wait_for_timeout(200)
        with contextlib.suppress(Exception):
            page.evaluate(
                "() => document.querySelectorAll('.cc-window, .cc-invisible').forEach(e => { e.style.display = 'none'; })"
            )

        before_url = page.url
        login_hint = " ".join(
            x for x in (str(ctx.options.get("login_hint") or ""), account.description) if x
        ).strip()
        # 把非空的可用凭证键名提供给规划器（永远不发真实值）
        avail_keys = [k for k, v in creds.items() if v]
        if account.attributes.get("company") and "company" not in creds:
            creds = {**creds, "company": str(account.attributes["company"])}
            avail_keys.append("company")

        use_llm = not bool(ctx.options.get("disable_llm_plan"))
        for round_idx in range(2):
            snapshot = page.evaluate(_LOGIN_SNAPSHOT_JS)
            steps = _plan_login_with_llm(snapshot, avail_keys, login_hint, ctx.project.id) if use_llm else None
            switched = False
            if not steps:
                steps, switched = _plan_login_heuristic(
                    snapshot, avail_keys, login_hint, allow_mode_switch=(round_idx == 0)
                )
            if not steps:
                break
            _execute_login_steps(page, steps, creds)
            page.wait_for_timeout(400)
            if not switched:
                # 若 LLM 在第 1 轮只做了切换动作（没有 fill），继续第 2 轮填表提交
                if round_idx == 0 and not any(s.get("action") == "fill" for s in steps):
                    continue
                break

        # 等待登录跳转或 Token 落盘（最多 6 秒）
        for _ in range(24):
            url_changed = page.url != before_url and "login" not in page.url.lower()
            if url_changed and (captured_headers or captured_resp_tokens):
                break
            if url_changed:
                page.wait_for_timeout(300)
                break
            if captured_headers or captured_resp_tokens:
                page.wait_for_timeout(300)
                break
            page.wait_for_timeout(250)
        with contextlib.suppress(Exception):
            page.wait_for_load_state("networkidle", timeout=3000)

        # 读取浏览器 Cookie 与 localStorage / sessionStorage 中的 Token
        cookies = {c["name"]: c["value"] for c in page.context.cookies() if c.get("name")}
        storage_token = ""
        with contextlib.suppress(Exception):
            storage_dump = page.evaluate(
                "() => ({ ls: Object.assign({}, window.localStorage), ss: Object.assign({}, window.sessionStorage) })"
            )
            storage_token = _extract_token_from_obj(storage_dump)

        headers = dict(captured_headers)
        if not headers:
            tok = (captured_resp_tokens[-1] if captured_resp_tokens else "") or storage_token
            if tok:
                scheme = "" if tok.lower().startswith("bearer ") else "Bearer "
                headers["Authorization"] = f"{scheme}{tok}"
        final_headers = {**captured_context_headers, **headers}
        return ApiSession(headers=final_headers, cookies=cookies, extra={"captured_url": page.url})
    finally:
        with contextlib.suppress(Exception):
            page.remove_listener("response", _on_response)
            page.remove_listener("request", _on_request)


def _find_chromium_for_auth(pw: Any) -> str | None:
    default_exe = pw.chromium.executable_path
    if default_exe and Path(default_exe).exists():
        return None
    for pat in (
        "Library/Caches/ms-playwright/chromium-*/chrome-mac-*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        ".cache/ms-playwright/chromium-*/chrome-linux/chrome",
    ):
        found = sorted(Path.home().glob(pat))
        if found:
            return str(found[-1])
    return None


def _ai_auto_api_login(ctx: AuthContext, account: Account, creds: dict[str, str]) -> ApiSession:
    """API 测试在 ai_auto 模式下：自动用无头浏览器走一遍真实登录页，抓出真实 Cookie 与 Token 给接口测试复用。"""
    if (creds.get("token") or creds.get("authorization")) and not (creds.get("phone") or creds.get("username") or creds.get("password")):
        return _static_token_login(ctx, account, creds)

    from concurrent.futures import ThreadPoolExecutor

    from playwright.sync_api import sync_playwright

    base = account.surface if account.surface in ctx.base_urls else ("web" if "web" in ctx.base_urls else next(iter(ctx.base_urls), "api"))

    def _run_in_fresh_thread() -> ApiSession:
        with sync_playwright() as pw:
            exe = _find_chromium_for_auth(pw)
            browser = pw.chromium.launch(headless=True, executable_path=exe)
            context = browser.new_context(ignore_https_errors=True)
            page = context.new_page()
            try:
                return _ai_auto_ui_login(ctx, page, account, creds, base=base)
            finally:
                browser.close()

    # 在独立工作线程中启动 sync_playwright，避免与同进程 pytest-playwright 的 asyncio 事件循环冲突
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_run_in_fresh_thread).result()


@dataclass
class ApiSession:
    headers: dict[str, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    cookie_domain: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class AuthContext:
    project: ProjectConfig
    options: dict[str, Any]

    @property
    def base_urls(self) -> dict[str, str]:
        return self.project.environment.base_urls

    def client(self, base: str = "api") -> httpx.Client:
        return httpx.Client(
            base_url=self.base_urls.get(base, ""),
            headers=self.project.environment.default_headers,
            timeout=self.project.environment.timeout_s,
            follow_redirects=False,
        )


def resolve_options(options: dict[str, Any]) -> dict[str, Any]:
    """xxx_env: ENV_NAME 解析为 xxx: <环境变量值>。"""
    out: dict[str, Any] = {}
    for k, v in options.items():
        if k.endswith("_env") and isinstance(v, str):
            out[k[:-4]] = os.environ.get(v, "")
        else:
            out[k] = v
    return out


def decrypt_credentials(account: Account) -> dict[str, str]:
    return {k: decrypt_value(v) for k, v in account.credentials.items()}


def encrypt_aes_ecb_b64(plain: str, key: str) -> str:
    key_bytes = key.encode("utf-8")
    if len(key_bytes) not in (16, 24, 32):
        raise ValueError(f"AES 密钥长度必须为 16/24/32 字节，当前 {len(key_bytes)}")
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plain.encode("utf-8")) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key_bytes), modes.ECB()).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode("ascii")


_plugin_cache: dict[str, ModuleType | None] = {}


def load_plugin(project: ProjectConfig) -> ModuleType | None:
    if not project.auth.plugin:
        return None
    path = project.resolve(project.auth.plugin)
    key = str(path)
    if key not in _plugin_cache:
        spec = importlib.util.spec_from_file_location(f"aqa_auth_{project.id}", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载鉴权插件 {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _plugin_cache[key] = module
    return _plugin_cache[key]


def _fill(template: str, account: Account, creds: dict[str, str], ctx: AuthContext) -> str:
    def repl(m: re.Match[str]) -> str:
        scope, key = m.group(1), m.group(2)
        if scope == "cred":
            return creds.get(key, "")
        if scope == "attr":
            return str(account.attributes.get(key, ""))
        if scope == "base":
            return ctx.base_urls.get(key, "")
        if scope == "opt":
            return str(ctx.options.get(key, ""))
        return m.group(0)

    return re.sub(r"\{(cred|attr|base|opt)\.([A-Za-z0-9_]+)\}", repl, template)


def _extract_token_headers(resp: httpx.Response, opts: dict[str, Any], alias: str) -> ApiSession:
    session = ApiSession(cookies=dict(resp.cookies))
    token_path = opts.get("token_jsonpath")
    if token_path:
        matches = jsonpath_parse(token_path).find(resp.json())
        if not matches:
            raise RuntimeError(f"账号 {alias} 登录响应中找不到 token（{token_path}）")
        header = opts.get("token_header", "Authorization")
        scheme = opts.get("token_scheme", "Bearer ")
        session.headers[header] = f"{scheme}{matches[0].value}"
    return session


def _static_token_login(ctx: AuthContext, account: Account, creds: dict[str, str]) -> ApiSession:
    """策略 3：直接使用配置的静态 Authorization Token（可配自定义头和前缀）。"""
    token = creds.get("token") or creds.get("authorization") or str(ctx.options.get("token") or "")
    if not token:
        raise RuntimeError(f"账号 {account.alias} 使用 static_token 策略但未配置 token")
    header = str(ctx.options.get("header_name") or "Authorization")
    scheme = str(ctx.options.get("scheme") if ctx.options.get("scheme") is not None else "Bearer ")
    value = token if (not scheme or token.lower().startswith(scheme.strip().lower() + " ")) else f"{scheme}{token}"
    headers = {header: value}
    extra = ctx.options.get("extra_headers")
    if isinstance(extra, dict):
        headers.update({str(k): _fill(str(v), account, creds, ctx) for k, v in extra.items()})
    return ApiSession(headers=headers)


def _phone_test_mode_login(ctx: AuthContext, account: Account, creds: dict[str, str]) -> ApiSession:
    """策略 1（全媒体）：测试模式 + 手机号直接登录。"""
    opts = ctx.options
    path = opts.get("login_path")
    if not path:
        return ApiSession()
    phone_field = str(opts.get("phone_field") or "phone")
    body: dict[str, Any] = {phone_field: creds.get("phone", "")}
    mode_field = opts.get("mode_field")
    if mode_field:
        body[str(mode_field)] = opts.get("mode_value", "test")
    extra_body = opts.get("extra_body")
    if isinstance(extra_body, dict):
        body.update({k: _fill(str(v), account, creds, ctx) for k, v in extra_body.items()})
    with ctx.client(str(opts.get("login_base") or "api")) as client:
        resp = client.post(str(path), json=body)
    if resp.status_code >= 400:
        raise RuntimeError(f"测试模式登录失败 ({account.alias}): HTTP {resp.status_code}")
    return _extract_token_headers(resp, opts, account.alias)


def _phone_sms_login(ctx: AuthContext, account: Account, creds: dict[str, str]) -> ApiSession:
    """策略 2（工作号/智慧审计/全球通H5）：手机号 + 固定验证码登录（支持明文或 AES-ECB）。"""
    opts = ctx.options
    path = opts.get("login_path")
    if not path:
        raise RuntimeError("phone_sms 策略需要配置 auth.options.login_path")
    phone = creds.get("phone", "")
    code = creds.get("sms_code") or creds.get("code") or str(opts.get("fixed_sms_code") or "123456")
    if str(opts.get("encrypt_mode") or "none").lower() == "aes_ecb":
        aes_key = str(opts.get("aes_key") or "")
        if not aes_key:
            raise RuntimeError("phone_sms 开启 aes_ecb 但未提供 aes_key / aes_key_env")
        phone = encrypt_aes_ecb_b64(phone, aes_key)
        code = encrypt_aes_ecb_b64(code, aes_key)
    phone_field = str(opts.get("phone_field") or "phone")
    code_field = str(opts.get("code_field") or "code")
    body: dict[str, Any] = {phone_field: phone, code_field: code}
    extra_body = opts.get("extra_body")
    if isinstance(extra_body, dict):
        body.update({k: _fill(str(v), account, creds, ctx) for k, v in extra_body.items()})
    with ctx.client(str(opts.get("login_base") or "api")) as client:
        resp = client.post(str(path), json=body)
    if resp.status_code >= 400:
        raise RuntimeError(f"手机号验证码登录失败 ({account.alias}): HTTP {resp.status_code}")
    return _extract_token_headers(resp, opts, account.alias)


def _json_login(ctx: AuthContext, account: Account, creds: dict[str, str]) -> ApiSession:
    """内置通用 JSON 登录：POST login_path，body 模板用 {cred.xxx} 占位，token 用 JSONPath 提取。"""
    opts = ctx.options
    path = opts.get("login_path")
    if not path:
        raise RuntimeError("未配置鉴权插件，且 auth.options.login_path 为空")
    body = {k: _fill(str(v), account, creds, ctx) for k, v in (opts.get("login_body") or {}).items()}
    with ctx.client(str(opts.get("login_base") or "api")) as client:
        resp = client.post(str(path), json=body)
    if resp.status_code >= 400:
        raise RuntimeError(f"账号 {account.alias} 登录失败: HTTP {resp.status_code}")
    return _extract_token_headers(resp, opts, account.alias)


def _ui_login_by_strategy(
    strategy: str, ctx: AuthContext, page: Any, account: Account, creds: dict[str, str], session: ApiSession, base: str
) -> bool:
    """按内置策略执行页面登录；返回 True 表示已处理。"""
    opts = ctx.options
    if strategy == "static_token":
        # 页面级注入：给浏览器上下文附加额外请求头，并按需写入 localStorage
        if session.headers:
            page.context.set_extra_http_headers(session.headers)
        ls_key = opts.get("local_storage_key")
        if ls_key and session.headers:
            token_val = next(iter(session.headers.values()))
            page.add_init_script(f"window.localStorage.setItem({ls_key!r}, {token_val!r});")
        return True

    if strategy == "phone_test_mode":
        login_path = opts.get(f"{base}_login_path") or opts.get("web_login_path") or "/"
        page.goto(str(login_path))
        mode_sel = opts.get("test_mode_selector")
        if mode_sel:
            page.locator(str(mode_sel)).first.click()
        else:
            mode_text = opts.get("test_mode_text") or "测试模式"
            loc = page.get_by_text(str(mode_text)).first
            if loc.count() > 0:
                loc.click()
        phone_sel = opts.get("phone_selector")
        if phone_sel:
            page.locator(str(phone_sel)).fill(creds.get("phone", ""))
        else:
            page.get_by_placeholder(re.compile("手机号")).fill(creds.get("phone", ""))
        submit_sel = opts.get("submit_selector")
        if submit_sel:
            page.locator(str(submit_sel)).click()
        else:
            page.get_by_role("button", name=re.compile("登录|进入")).first.click()
        wait_re = opts.get("post_login_url_regex") or r"^(?!.*login).*$"
        page.wait_for_url(re.compile(str(wait_re)), timeout=15000)
        return True

    if strategy == "phone_sms":
        login_path = opts.get(f"{base}_login_path") or opts.get("web_login_path") or "/#/login"
        page.goto(str(login_path))
        phone_sel = opts.get("phone_selector")
        if phone_sel:
            page.locator(str(phone_sel)).fill(creds.get("phone", ""))
        else:
            page.get_by_placeholder(re.compile("手机号")).fill(creds.get("phone", ""))
        code = creds.get("sms_code") or creds.get("code") or str(opts.get("fixed_sms_code") or "123456")
        code_sel = opts.get("code_selector")
        if code_sel:
            page.locator(str(code_sel)).fill(code)
        else:
            page.get_by_placeholder(re.compile("验证码")).fill(code)
        agree_sel = opts.get("agreement_selector")
        if agree_sel:
            cb = page.locator(str(agree_sel)).first
            if cb.count() > 0:
                cb.click()
        submit_sel = opts.get("submit_selector")
        if submit_sel:
            page.locator(str(submit_sel)).click()
        else:
            page.get_by_role("button", name=re.compile("登录|进入")).first.click()
        wait_re = opts.get("post_login_url_regex") or r"^(?!.*login).*$"
        page.wait_for_url(re.compile(str(wait_re)), timeout=15000)
        return True

    return False


class AuthManager:
    def __init__(self, project: ProjectConfig):
        self.project = project
        self.base_options = resolve_options(project.auth.options)
        self.plugin = load_plugin(project)
        self._sessions: dict[str, ApiSession] = {}

    def _effective(self, account: Account) -> tuple[str, AuthContext]:
        if account.auth_override:
            strategy = str(account.auth_override.get("strategy") or self.project.auth.strategy)
            merged = {**self.base_options, **resolve_options(account.auth_override.get("options") or {})}
            return strategy, AuthContext(project=self.project, options=merged)
        strategy = self.project.auth.strategy
        if self.plugin and strategy in ("json_login", "ai_auto"):
            strategy = "custom_plugin"
        elif strategy == "ai_auto" and self.base_options.get("login_path") and self.base_options.get("login_body"):
            # 兼容旧版未显式写 strategy、但手写了 login_path + login_body 的配置
            strategy = "json_login"
        return strategy, AuthContext(project=self.project, options=self.base_options)

    def api_session(self, alias: str) -> ApiSession:
        if alias not in self._sessions:
            account = self.project.account(alias)
            creds = decrypt_credentials(account)
            strategy, ctx = self._effective(account)
            if strategy == "ai_auto":
                self._sessions[alias] = _ai_auto_api_login(ctx, account, creds)
            elif strategy == "static_token":
                self._sessions[alias] = _static_token_login(ctx, account, creds)
            elif strategy == "phone_test_mode":
                self._sessions[alias] = _phone_test_mode_login(ctx, account, creds)
            elif strategy == "phone_sms":
                self._sessions[alias] = _phone_sms_login(ctx, account, creds)
            elif strategy == "custom_plugin" or self.plugin:
                fn = getattr(self.plugin, "api_login", None) if self.plugin else None
                if not fn:
                    raise RuntimeError("custom_plugin 策略需要插件实现 api_login")
                self._sessions[alias] = fn(ctx, account, creds)
            else:
                self._sessions[alias] = _json_login(ctx, account, creds)
        return self._sessions[alias]

    def verify_actor_health(self, alias: str) -> dict[str, Any]:
        """预检托管账号登录健康度：确认能获取非空鉴权 Header 或 Cookie，异常时安全收敛为结构化状态。"""
        try:
            sess = self.api_session(alias)
        except Exception as exc:  # noqa: BLE001
            return {
                "alias": alias,
                "ok": False,
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            }
        has_header = any(str(v or "").strip() for v in (sess.headers or {}).values())
        has_cookie = any(str(v or "").strip() for v in (sess.cookies or {}).values())
        if has_header or has_cookie:
            return {"alias": alias, "ok": True, "error": ""}
        self._sessions.pop(alias, None)
        return {
            "alias": alias,
            "ok": False,
            "error": f"账号 {alias} 登录后未获取到有效的认证 Header 或 Cookie",
        }

    def ui_login(self, page: Any, alias: str, base: str = "web") -> None:
        account = self.project.account(alias)
        creds = decrypt_credentials(account)
        strategy, ctx = self._effective(account)

        if strategy == "ai_auto":
            sess = _ai_auto_ui_login(ctx, page, account, creds, base=base)
            self._sessions[alias] = sess
            return

        if (strategy == "custom_plugin" or self.plugin) and not account.auth_override:
            fn = getattr(self.plugin, "ui_login", None) if self.plugin else None
            if fn:
                sig = inspect.signature(fn)
                if "base" in sig.parameters:
                    fn(ctx, page, account, creds, self.api_session(alias), base=base)
                else:
                    fn(ctx, page, account, creds, self.api_session(alias))
                return

        session = self.api_session(alias) if strategy == "static_token" else ApiSession()
        if _ui_login_by_strategy(strategy, ctx, page, account, creds, session, base):
            return

        steps = self.project.auth.ui_login_steps
        if not steps:
            raise RuntimeError(f"策略 {strategy} 未配置页面登录步骤")
        for step in steps:
            target = _fill(step.target, account, creds, ctx)
            value = _fill(step.value, account, creds, ctx)
            if step.action == "goto":
                page.goto(target)
            elif step.action == "fill":
                page.locator(target).fill(value)
            elif step.action == "click":
                page.locator(target).click()
            elif step.action == "check":
                page.locator(target).check()
            elif step.action == "press":
                page.locator(target).press(value or "Enter")
            elif step.action == "wait_for":
                page.locator(target).wait_for()
            elif step.action == "wait_url":
                page.wait_for_url(re.compile(target))
