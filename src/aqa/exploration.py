"""AI 自主探索浏览器会话引擎（Playwright 同步封装，运行在独立线程中供 MCP 工具调用）。

核心能力：
- 复用 4 种内置认证策略与自定义插件（AuthManager.ui_login）自动登录被测 Web / H5；
- 强制出口域名白名单（allowed_hosts），拦截一切外网跳转；
- 危险按钮守卫：默认拦截包含“删除/清空/注销/重置/销毁”等高危文案的点击，防止探索破坏测试环境；
- 弹窗优先分层 DOM 快照（带编号 [0], [1]...，支持局部 scope_selector 与分页），提取 Toast/表单报错/表格汇总；
- 全量 XHR/Fetch/JSON 抓包脱敏落盘 http.jsonl，同时捕获 HTTP >= 400 与 HTTP 200 JSON 业务错误码（business_errors）；
- 完备交互动作：click / fill / select_option / hover / upload_file / press / scroll / back / dialog 处理 / 账号切换；
- 状态指纹去重（URL + 页面主标题 + 交互控件摘要），帮助 Agent 避免在已逛过的页面死循环。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aqa.config import ProjectConfig
from aqa.guard.hooks import PROTECTED_PATH_PATTERNS
from aqa.runtime.auth import AuthManager
from aqa.runtime.context import redact

DANGEROUS_CLICK_RE = re.compile(
    r"(删除|清空|销毁|注销账号|全部删除|彻底删除|批量删除|重置数据库|格式化|下线全部|delete\s+all|truncate|drop\s+table|destroy)",
    re.IGNORECASE,
)

_NET_SECRET_KEY_RE = re.compile(
    r"(authorization|cookie|set-cookie|password|passwd|pwd|secret|token|api[-_]?key|access[-_]?key|private[-_]?key|credential|salt|session)",
    re.IGNORECASE,
)

_OK_BIZ_CODES = (0, 200, "0", "200", "OK", "ok", "SUCCESS", "success", True, None)


def _redact_network_body(value: Any, depth: int = 0) -> Any:
    """脱敏网络响应/请求体中的凭证字段，同时保留业务字段 code 以便识别 HTTP 200 业务异常。"""
    if depth > 8:
        return "…"
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if _NET_SECRET_KEY_RE.search(str(k)) else _redact_network_body(v, depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_network_body(v, depth + 1) for v in value[:200]]
    if isinstance(value, str) and len(value) > 4000:
        return value[:4000] + f"…(+{len(value) - 4000} chars)"
    return value


def _extract_business_error(parsed: Any) -> dict[str, Any] | None:
    """检测 HTTP 200 JSON 响应体中的业务错误（code 非成功值 / success=false / errCode 非空）。"""
    if not isinstance(parsed, dict):
        return None
    if parsed.get("success") is False:
        return {
            "code": parsed.get("code"),
            "success": False,
            "message": str(parsed.get("msg") or parsed.get("message") or parsed.get("error") or "success=false")[:300],
        }
    err_code = parsed.get("errCode") if "errCode" in parsed else parsed.get("err_code")
    if err_code not in (None, 0, "0", "", False):
        return {
            "code": err_code,
            "errCode": err_code,
            "message": str(parsed.get("errMsg") or parsed.get("msg") or parsed.get("message") or "")[:300],
        }
    if "code" in parsed:
        code = parsed.get("code")
        if code not in _OK_BIZ_CODES:
            return {
                "code": code,
                "message": str(parsed.get("msg") or parsed.get("message") or parsed.get("error") or "")[:300],
            }
    return None


@contextmanager
def _acquire_actor_lock(project_id: str, actor: str | None):
    try:
        from aqa.runtime.db import actor_session_lock  # type: ignore[attr-defined]
    except ImportError:
        actor_session_lock = None
    if actor_session_lock is not None:
        with actor_session_lock(project_id, actor):
            yield
    else:
        yield


# 在页面中抽取弹窗优先的分层可交互控件清单、Toast/表单报错/表格与正文摘要（纯只读 JS）
SNAPSHOT_JS = """
(scopeSelector) => {
  document.querySelectorAll('[data-aqa-idx]').forEach((el) => el.removeAttribute('data-aqa-idx'));
  const isVisible = (el) => {
    const style = window.getComputedStyle(el);
    if (!style || style.visibility === 'hidden' || style.display === 'none' || style.opacity === '0') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1;
  };

  let root = document;
  if (scopeSelector && typeof scopeSelector === 'string' && scopeSelector.trim()) {
    const scoped = document.querySelector(scopeSelector.trim());
    if (scoped) root = scoped;
  }

  const MODAL_SEL = '.el-dialog, .el-drawer, .ant-modal, .ant-drawer, [role="dialog"], .van-popup, .modal.show';
  const activeModals = Array.from(document.querySelectorAll(MODAL_SEL)).filter(isVisible);
  const inActiveModal = (el) => activeModals.some((m) => m.contains(el));

  const INTERACTIVE_SEL = [
    'a[href]', 'button', 'input:not([type="hidden"])', 'textarea', 'select',
    '[role="button"]', '[role="tab"]', '[role="menuitem"]', '[role="combobox"]',
    '[role="checkbox"]', '[role="switch"]',
    '.el-menu-item', '.el-sub-menu__title', '.el-select', '.ant-select',
    '.van-tab', '.van-tabbar-item'
  ].join(', ');

  const rawNodes = Array.from(root.querySelectorAll(INTERACTIVE_SEL)).filter(isVisible);
  const ordered = [
    ...rawNodes.filter(inActiveModal),
    ...rawNodes.filter((el) => !inActiveModal(el)),
  ];

  const MAX_COLLECT = 350;
  const elements = [];
  let idx = 0;
  for (const el of ordered) {
    el.setAttribute('data-aqa-idx', String(idx));
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const text = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
    const placeholder = (el.getAttribute('placeholder') || '').trim().slice(0, 50);
    const inputType = el.getAttribute('type') || '';
    const href = el.getAttribute('href') || '';
    const disabled = Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true');
    const inModal = inActiveModal(el);
    elements.push({
      idx,
      in_modal: inModal,
      tag,
      role,
      type: inputType,
      text,
      placeholder,
      href: href.slice(0, 100),
      disabled,
    });
    idx += 1;
    if (idx >= MAX_COLLECT) break;
  }

  const headings = Array.from(root.querySelectorAll('h1, h2, h3, .el-page-header__content, .el-dialog__title, .ant-modal-title, .van-nav-bar__title'))
    .filter(isVisible)
    .map((e) => (e.innerText || '').replace(/\\s+/g, ' ').trim())
    .filter(Boolean)
    .slice(0, 15);

  const toastsAndAlerts = Array.from(document.querySelectorAll(
    '.el-message, .el-notification, .el-alert, .ant-message, .ant-notification, .ant-alert, [role="alert"], .van-toast, .van-notify'
  ))
    .filter(isVisible)
    .map((e) => (e.innerText || '').replace(/\\s+/g, ' ').trim())
    .filter(Boolean)
    .slice(0, 15);

  const formErrors = Array.from(document.querySelectorAll(
    '.el-form-item__error, .ant-form-item-explain-error, .van-field__error-message, .invalid-feedback, [aria-invalid="true"]'
  ))
    .filter(isVisible)
    .map((e) => (e.innerText || e.getAttribute('aria-errormessage') || '').replace(/\\s+/g, ' ').trim())
    .filter(Boolean)
    .slice(0, 20);

  const tablesSummary = Array.from(root.querySelectorAll('table, .el-table, .ant-table'))
    .filter(isVisible)
    .slice(0, 6)
    .map((tbl) => {
      const headers = Array.from(tbl.querySelectorAll('thead th, .el-table__header th'))
        .map((th) => (th.innerText || '').replace(/\\s+/g, ' ').trim())
        .filter(Boolean)
        .slice(0, 20);
      const rowCount = tbl.querySelectorAll('tbody tr, .el-table__body tr').length;
      return { headers, row_count: rowCount };
    });

  const textSource = root === document ? (document.body ? document.body.innerText : '') : (root.innerText || '');
  const bodyText = textSource.replace(/[ \\t]+/g, ' ').replace(/\\n{3,}/g, '\\n\\n').trim().slice(0, 6000);

  return {
    title: document.title || '',
    url: location.href,
    has_active_modal: activeModals.length > 0,
    total_interactive_elements: ordered.length,
    headings,
    toasts_and_alerts: toastsAndAlerts,
    form_errors: formErrors,
    tables_summary: tablesSummary,
    elements,
    bodyText,
  };
}
"""


def _find_chromium_executable() -> str | None:
    """优先使用当前 Playwright 版本内置浏览器；若本地仅缓存了其他 revision 则自动复用。"""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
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


@dataclass
class StepEvent:
    step: int
    action: str
    target: str
    url: str
    title: str
    screenshot: str = ""
    state_hash: str = ""
    revisited: bool = False
    console_errors: list[str] = field(default_factory=list)
    failed_requests: list[dict[str, Any]] = field(default_factory=list)
    business_errors: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step, "action": self.action, "target": self.target, "url": self.url,
            "title": self.title, "screenshot": self.screenshot, "state_hash": self.state_hash,
            "revisited": self.revisited, "console_errors": self.console_errors,
            "failed_requests": self.failed_requests, "business_errors": self.business_errors,
            "note": self.note, "ts": self.ts,
        }


class BrowserExplorerSession:
    """管理一次 AI 自主探索的 Playwright 生命周期、安全守卫与状态追踪。"""

    def __init__(
        self,
        project: ProjectConfig,
        surface_code: str,
        screenshot_dir: Path,
        *,
        max_steps: int = 20,
        allow_destructive: bool = False,
    ) -> None:
        self.project = project
        self.surface_code = surface_code
        self.screenshot_dir = screenshot_dir
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        self.max_steps = max_steps
        self.allow_destructive = allow_destructive

        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._auth = AuthManager(project)
        self._current_actor: str | None = None

        self.steps: list[StepEvent] = []
        self.visited_states: dict[str, str] = {}  # state_hash -> url
        self.visited_urls: list[str] = []
        self.network_logs: list[dict[str, Any]] = []
        self._pending_console_errors: list[str] = []
        self._pending_failed_requests: list[dict[str, Any]] = []
        self._pending_business_errors: list[dict[str, Any]] = []
        self._pending_api_responses: list[dict[str, Any]] = []
        self._pending_dialogs: list[dict[str, Any]] = []
        self._next_dialog_action: dict[str, Any] = {"accept": True, "prompt_text": ""}
        self._last_elements: list[dict[str, Any]] = []

    def _host_allowed(self, url: str) -> bool:
        if url.startswith(("data:", "blob:", "about:")):
            return True
        host = urlparse(url).hostname or ""
        allowed = self.project.environment.allowed_hosts
        return host in allowed or any(host.endswith("." + h) for h in allowed)

    def _append_http_log(self, entry: dict[str, Any]) -> None:
        self.network_logs.append(entry)
        if len(self.network_logs) > 500:
            self.network_logs = self.network_logs[-500:]
        with suppress(Exception):
            http_log = self.screenshot_dir / "http.jsonl"
            with http_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

    def start(self, actor: str | None = None, start_path: str = "/") -> dict[str, Any]:
        from playwright.sync_api import sync_playwright

        exe = _find_chromium_executable()
        launch_args = ["--no-sandbox", "--disable-dev-shm-usage"] if (os.path.exists("/.dockerenv") or os.environ.get("AQA_SANDBOX") == "1") else []
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True, executable_path=exe, args=launch_args)
        self._open_context(actor=actor, surface_code=self.surface_code)
        base_url = self.project.environment.base_urls.get(self.surface_code) or next(
            iter(self.project.environment.base_urls.values()), "/"
        )
        cur_url = self._page.url if self._page else ""
        already_loaded = cur_url.startswith(("http://", "https://"))
        if start_path and start_path.strip() != "/":
            self.goto(start_path.strip(), record_step=False)
        elif not already_loaded:
            self.goto(base_url, record_step=False)
        return self.snapshot(action="start", target=f"{actor or 'anonymous'}@{self.surface_code}{start_path}")

    def _open_context(self, *, actor: str | None, surface_code: str) -> None:
        if self._context is not None:
            self._context.close()
        self.surface_code = surface_code
        self._current_actor = actor
        base_url = self.project.environment.base_urls.get(surface_code) or next(iter(self.project.environment.base_urls.values()))
        is_h5 = "h5" in surface_code.lower()
        viewport = {"width": 390, "height": 844} if is_h5 else {"width": 1440, "height": 900}
        self._context = self._browser.new_context(
            base_url=base_url, viewport=viewport, is_mobile=is_h5, locale="zh-CN", ignore_https_errors=True
        )
        self._context.route("**/*", lambda route: route.continue_() if self._host_allowed(route.request.url) else route.abort())
        self._page = self._context.new_page()
        self._page.set_default_timeout(12000)

        self._page.on("pageerror", lambda exc: self._pending_console_errors.append(f"pageerror: {str(exc)[:300]}"))
        self._page.on(
            "console",
            lambda msg: self._pending_console_errors.append(f"console.error: {msg.text[:300]}")
            if msg.type == "error"
            else None,
        )

        def _on_dialog(dialog: Any) -> None:
            cfg = self._next_dialog_action
            accept = bool(cfg.get("accept", True))
            prompt_text = str(cfg.get("prompt_text") or "")
            self._pending_dialogs.append(
                {"type": dialog.type, "message": str(dialog.message)[:300], "accepted": accept, "prompt_text": prompt_text}
            )
            with suppress(Exception):
                if accept:
                    if dialog.type == "prompt" and prompt_text:
                        dialog.accept(prompt_text)
                    else:
                        dialog.accept()
                else:
                    dialog.dismiss()

        self._page.on("dialog", _on_dialog)

        def _on_resp(resp: Any) -> None:
            req = resp.request
            res_type = str(getattr(req, "resource_type", "") or "").lower()
            ct = str(resp.headers.get("content-type") or "").lower()
            is_api = res_type in ("xhr", "fetch") or "json" in ct
            if not is_api and resp.status < 400:
                return

            req_body: Any = None
            with suppress(Exception):
                post_data = req.post_data
                if post_data:
                    try:
                        req_body = _redact_network_body(json.loads(post_data))
                    except Exception:  # noqa: BLE001
                        req_body = _redact_network_body(post_data[:1500])

            raw_parsed: Any = None
            body_redacted: Any = ""
            with suppress(Exception):
                if "json" in ct or res_type in ("xhr", "fetch"):
                    txt = resp.text()
                    try:
                        raw_parsed = json.loads(txt)
                        body_redacted = _redact_network_body(raw_parsed)
                    except Exception:  # noqa: BLE001
                        body_redacted = _redact_network_body(txt[:2000])
                elif "text" in ct:
                    body_redacted = _redact_network_body(resp.text()[:1000])

            biz_err = _extract_business_error(raw_parsed) if (200 <= resp.status < 300 and raw_parsed is not None) else None

            if resp.status >= 400:
                preview_text = (
                    json.dumps(body_redacted, ensure_ascii=False)[:400]
                    if isinstance(body_redacted, (dict, list))
                    else str(body_redacted)[:400]
                )
                self._pending_failed_requests.append(
                    {"status": resp.status, "method": req.method, "url": resp.url, "body": preview_text}
                )

            if biz_err is not None:
                self._pending_business_errors.append(
                    {
                        "status": resp.status,
                        "method": req.method,
                        "url": resp.url,
                        **biz_err,
                        "body": body_redacted,
                    }
                )

            entry = {
                "ts": datetime.now(UTC).isoformat(),
                "method": req.method,
                "url": resp.url,
                "status": resp.status,
                "resource_type": res_type,
                "content_type": ct[:100],
                "request_headers": redact(dict(req.headers or {})),
                "request_body": req_body,
                "response_headers": redact(dict(resp.headers or {})),
                "response_body": body_redacted,
                "business_error": biz_err,
            }
            self._append_http_log(entry)

            if is_api:
                preview = (
                    json.dumps(body_redacted, ensure_ascii=False)[:300]
                    if isinstance(body_redacted, (dict, list))
                    else str(body_redacted)[:300]
                )
                self._pending_api_responses.append(
                    {
                        "method": req.method,
                        "url": resp.url,
                        "status": resp.status,
                        "business_error": biz_err,
                        "body_preview": preview,
                    }
                )

        self._page.on("response", _on_resp)
        if actor:
            with _acquire_actor_lock(self.project.id, actor):
                self._auth.ui_login(self._page, actor, base=surface_code)

    def _check_budget(self) -> None:
        if len(self.steps) >= self.max_steps:
            raise RuntimeError(f"已达到本次探索最大步数上限（{self.max_steps} 步），请汇总发现并结束探索")

    def get_network_logs(self, url_filter: str = "", include_body: bool = True, limit: int = 20) -> list[dict[str, Any]]:
        """检索本次探索期间记录的脱敏 XHR/Fetch/JSON 网络日志。"""
        flt = (url_filter or "").strip().lower()
        cap = max(1, min(int(limit or 20), 200))
        items = [
            e for e in self.network_logs
            if not flt or flt in str(e.get("url") or "").lower() or flt in str(e.get("method") or "").lower()
        ][-cap:]
        if include_body:
            return items
        return [
            {k: v for k, v in e.items() if k not in ("request_body", "response_body", "request_headers", "response_headers")}
            for e in items
        ]

    def set_next_dialog_action(self, accept: bool = True, prompt_text: str = "") -> dict[str, Any]:
        """预置下一次浏览器原生 alert / confirm / prompt 弹窗的处理策略。"""
        self._next_dialog_action = {"accept": bool(accept), "prompt_text": str(prompt_text or "")}
        return {"configured": True, **self._next_dialog_action}

    def snapshot(
        self,
        *,
        action: str = "snapshot",
        target: str = "",
        note: str = "",
        scope_selector: str = "",
        element_offset: int = 0,
        element_limit: int = 200,
    ) -> dict[str, Any]:
        assert self._page is not None
        if action in ("click", "press", "fill", "select_option", "hover", "upload_file"):
            self._page.wait_for_timeout(250)
        with suppress(Exception):
            self._page.wait_for_load_state("networkidle", timeout=3500)
        data = self._page.evaluate(SNAPSHOT_JS, scope_selector or "")
        self._last_elements = data.get("elements") or []
        url = str(data.get("url") or self._page.url)
        title = str(data.get("title") or "")
        total_elems = int(data.get("total_interactive_elements") or len(self._last_elements))

        sig_src = f"{url}|{'|'.join(data.get('headings') or [])}|{total_elems}|{bool(data.get('has_active_modal'))}"
        state_hash = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:12]
        revisited = state_hash in self.visited_states
        self.visited_states.setdefault(state_hash, url)
        if url not in self.visited_urls:
            self.visited_urls.append(url)

        step_no = len(self.steps) + 1
        shot_name = f"step-{step_no:03d}.png"
        try:
            self._page.screenshot(path=str(self.screenshot_dir / shot_name), full_page=False)
        except Exception:  # noqa: BLE001
            shot_name = ""

        c_errs = self._pending_console_errors[:]
        f_reqs = self._pending_failed_requests[:]
        b_errs = self._pending_business_errors[:]
        api_resps = self._pending_api_responses[:]
        dialogs = self._pending_dialogs[:]
        self._pending_console_errors.clear()
        self._pending_failed_requests.clear()
        self._pending_business_errors.clear()
        self._pending_api_responses.clear()
        self._pending_dialogs.clear()

        ev = StepEvent(
            step=step_no, action=action, target=target, url=url, title=title, screenshot=shot_name,
            state_hash=state_hash, revisited=revisited, console_errors=c_errs[:20],
            failed_requests=f_reqs[:20], business_errors=b_errs[:20], note=note,
        )
        self.steps.append(ev)

        offset = max(0, int(element_offset or 0))
        limit = max(1, min(int(element_limit or 200), 350))
        elem_lines = []
        for e in self._last_elements[offset : offset + limit]:
            label = e.get("text") or e.get("placeholder") or e.get("href") or ""
            extra = f" type={e['type']}" if e.get("type") else ""
            modal_tag = "[modal] " if e.get("in_modal") else ""
            dis = " [disabled]" if e.get("disabled") else ""
            elem_lines.append(f"[{e['idx']}] {modal_tag}<{e['tag']}{extra}> {label}{dis}")

        return {
            "step": step_no,
            "remaining_steps": max(0, self.max_steps - step_no),
            "actor": self._current_actor,
            "surface": self.surface_code,
            "url": url,
            "title": title,
            "state_hash": state_hash,
            "revisited": revisited,
            "visited_pages_count": len(self.visited_urls),
            "has_active_modal": bool(data.get("has_active_modal")),
            "total_interactive_elements": total_elems,
            "element_offset": offset,
            "element_limit": limit,
            "headings": data.get("headings") or [],
            "toasts_and_alerts": data.get("toasts_and_alerts") or [],
            "form_errors": data.get("form_errors") or [],
            "tables_summary": data.get("tables_summary") or [],
            "console_errors": c_errs[:20],
            "failed_requests": f_reqs[:20],
            "business_errors": b_errs[:20],
            "recent_api_responses": api_resps[-20:],
            "dialogs": dialogs[:10],
            "interactive_elements": elem_lines,
            "body_excerpt": data.get("bodyText", "")[:4500],
            "screenshot": shot_name,
        }

    def goto(self, path_or_url: str, *, record_step: bool = True) -> dict[str, Any]:
        if record_step:
            self._check_budget()
        assert self._page is not None
        if path_or_url.startswith(("http://", "https://")) and not self._host_allowed(path_or_url):
            raise PermissionError(f"出口白名单禁止访问外部地址：{path_or_url}")
        self._page.goto(path_or_url, wait_until="domcontentloaded", timeout=15000)
        return self.snapshot(action="goto", target=path_or_url) if record_step else {}

    def _resolve_locator(self, target: str) -> tuple[Any, str]:
        assert self._page is not None
        raw = target.strip()
        # 支持 "[12]" 或 "12" 按 snapshot 编号点击/填写
        m = re.match(r"^\[?(\d+)\]?$", raw)
        if m:
            idx = int(m.group(1))
            label = ""
            for e in self._last_elements:
                if e.get("idx") == idx:
                    label = e.get("text") or e.get("placeholder") or ""
                    break
            return self._page.locator(f'[data-aqa-idx="{idx}"]').first, label or raw
        if raw.startswith(("css=", "xpath=", "#", ".", "[")):
            loc = self._page.locator(raw.removeprefix("css=")).first
            return loc, raw
        return self._page.get_by_text(raw, exact=False).first, raw

    def click(self, target: str) -> dict[str, Any]:
        self._check_budget()
        loc, label = self._resolve_locator(target)
        # 危险按钮守卫：点击前检查按钮文本
        text_for_guard = label
        with suppress(Exception):
            inner = loc.inner_text(timeout=1500).strip()
            if inner:
                text_for_guard = f"{label} {inner}"
        if not self.allow_destructive and DANGEROUS_CLICK_RE.search(text_for_guard):
            raise PermissionError(f"安全护栏已拦截高危破坏性按钮「{text_for_guard.strip()[:40]}」（如需点击请在探索配置中显式放开）")
        loc.click(timeout=8000)
        return self.snapshot(action="click", target=f"{target} ({text_for_guard.strip()[:30]})")

    def fill(self, target: str, value: str) -> dict[str, Any]:
        self._check_budget()
        loc, label = self._resolve_locator(target)
        loc.fill(value, timeout=8000)
        return self.snapshot(action="fill", target=f"{label}={value[:30]}")

    def select_option(self, target: str, value: str) -> dict[str, Any]:
        """选择下拉框选项：兼容原生 <select> 以及 Element Plus / Ant Design / 通用下拉组件。"""
        self._check_budget()
        assert self._page is not None
        loc, label = self._resolve_locator(target)
        tag = ""
        with suppress(Exception):
            tag = str(loc.evaluate("el => el.tagName.toLowerCase()") or "")
        if tag == "select":
            try:
                loc.select_option(label=value, timeout=5000)
            except Exception:  # noqa: BLE001
                loc.select_option(value=value, timeout=5000)
        else:
            loc.click(timeout=6000)
            self._page.wait_for_timeout(250)
            picked = False
            for opt_sel in (
                ".el-select-dropdown__item",
                ".ant-select-item-option",
                '[role="option"]',
                ".van-picker-column__item",
            ):
                cand = self._page.locator(opt_sel).filter(has_text=value).first
                if cand.count() > 0:
                    cand.click(timeout=5000)
                    picked = True
                    break
            if not picked:
                self._page.get_by_text(value, exact=False).last.click(timeout=5000)
        return self.snapshot(action="select_option", target=f"{label}={value[:40]}")

    def hover(self, target: str) -> dict[str, Any]:
        """悬停指定元素以触发下拉菜单、Tooltip 或隐藏操作按钮。"""
        self._check_budget()
        loc, label = self._resolve_locator(target)
        loc.hover(timeout=8000)
        return self.snapshot(action="hover", target=f"{target} ({label[:30]})")

    def upload_file(self, target: str, file_path: str) -> dict[str, Any]:
        """向文件上传控件注入允许读取的本地测试文件（拦截受保护路径）。"""
        self._check_budget()
        assert self._page is not None
        raw_norm = str(file_path or "").strip().replace("\\", "/")
        if not raw_norm:
            raise ValueError("file_path 不能为空")
        if any(p.search(raw_norm) for p in PROTECTED_PATH_PATTERNS):
            raise PermissionError(f"安全策略禁止上传受保护路径文件：{file_path}")
        resolved = Path(raw_norm).expanduser().resolve()
        if not resolved.exists() or not resolved.is_file():
            raise FileNotFoundError(f"待上传测试文件不存在：{file_path}")

        loc, label = self._resolve_locator(target)
        tag = ""
        itype = ""
        with suppress(Exception):
            tag = str(loc.evaluate("el => el.tagName.toLowerCase()") or "")
            itype = str(loc.evaluate("el => (el.getAttribute('type') || '').toLowerCase()") or "")
        if tag == "input" and itype == "file":
            loc.set_input_files(str(resolved), timeout=8000)
        elif loc.locator('input[type="file"]').count() > 0:
            loc.locator('input[type="file"]').first.set_input_files(str(resolved), timeout=8000)
        else:
            with self._page.expect_file_chooser(timeout=5000) as fc_info:
                loc.click(timeout=5000)
            fc_info.value.set_files(str(resolved))
        return self.snapshot(action="upload_file", target=f"{label} <- {resolved.name}")

    def press(self, key: str) -> dict[str, Any]:
        self._check_budget()
        assert self._page is not None
        self._page.keyboard.press(key)
        return self.snapshot(action="press", target=key)

    def scroll(self, direction: str = "down") -> dict[str, Any]:
        self._check_budget()
        assert self._page is not None
        delta = 650 if direction == "down" else -650
        self._page.mouse.wheel(0, delta)
        return self.snapshot(action="scroll", target=direction)

    def back(self) -> dict[str, Any]:
        self._check_budget()
        assert self._page is not None
        self._page.go_back(timeout=8000)
        return self.snapshot(action="back", target="history.back")

    def switch_actor(self, alias: str, surface_code: str | None = None, path: str = "/") -> dict[str, Any]:
        self._check_budget()
        self._open_context(actor=alias, surface_code=surface_code or self.surface_code)
        if path:
            self.goto(path, record_step=False)
        return self.snapshot(action="switch_actor", target=f"{alias}@{self.surface_code}{path}")

    def close(self) -> None:
        with suppress(Exception):
            if self._context is not None:
                self._context.close()
            if self._browser is not None:
                self._browser.close()
            if self._pw is not None:
                self._pw.stop()
