"""账号鉴权：支持 4 种内置认证策略 + 自定义插件，项目默认、账号级可覆盖。

内置策略：
1. `phone_test_mode`：全媒体 — 页面选测试模式、输手机号直登；接口按配置 POST 手机号。
2. `phone_sms`：工作号企管/员工端、智慧审计平台、全球通 H5 — 手机号 + 固定验证码（支持明文或 AES-ECB）。
3. `static_token`：直接配置静态 Authorization Token（或自定义头），免登录握手，支持 API 与页面注入。
4. `custom_plugin`：加载项目 Python 插件（api_login / ui_login），用于 FinOps 两步握手等复杂协议。
5. `json_login`（兼容默认）：通用 JSON POST + JSONPath 提取 token。
"""

from __future__ import annotations

import base64
import importlib.util
import inspect
import os
import re
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

import httpx
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from jsonpath_ng import parse as jsonpath_parse

from aqa.config import Account, ProjectConfig
from aqa.secrets import decrypt_value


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
        strategy = "custom_plugin" if self.plugin and self.project.auth.strategy == "json_login" else self.project.auth.strategy
        return strategy, AuthContext(project=self.project, options=self.base_options)

    def api_session(self, alias: str) -> ApiSession:
        if alias not in self._sessions:
            account = self.project.account(alias)
            creds = decrypt_credentials(account)
            strategy, ctx = self._effective(account)
            if strategy == "static_token":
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

    def ui_login(self, page: Any, alias: str, base: str = "web") -> None:
        account = self.project.account(alias)
        creds = decrypt_credentials(account)
        strategy, ctx = self._effective(account)

        if (strategy == "custom_plugin" or self.plugin) and not account.auth_override:
            fn = getattr(self.plugin, "ui_login", None) if self.plugin else None
            if fn:
                sig = inspect.signature(fn)
                if "base" in sig.parameters:
                    fn(ctx, page, account, creds, self.api_session(alias), base=base)
                else:
                    fn(ctx, page, account, creds, self.api_session(alias))
                return

        if _ui_login_by_strategy(strategy, ctx, page, account, creds, self.api_session(alias), base):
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
