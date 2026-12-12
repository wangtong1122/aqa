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
from aqa.runtime.auth import AuthManager, _detect_managed_account_mutation, check_managed_account_mutation
from aqa.runtime.ui_perception import (
    ENHANCED_SNAPSHOT_JS,
    PassivePageObserver,
    attach_passive_observers,
    capture_aria_excerpt,
    collect_dom_anomalies,
    render_som_overlay,
)

DANGEROUS_CLICK_RE = re.compile(
    r"(删除|清空|销毁|注销账号|全部删除|彻底删除|批量删除|重置数据库|格式化|下线全部|delete\s+all|truncate|drop\s+table|destroy)",
    re.IGNORECASE,
)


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


# 向后兼容别名：复用统一增强快照脚本（弹窗优先 + Shadow/iframe + rect + locator_hint）
SNAPSHOT_JS = ENHANCED_SNAPSHOT_JS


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
    som_screenshot: str = ""
    state_hash: str = ""
    revisited: bool = False
    console_errors: list[str] = field(default_factory=list)
    failed_requests: list[dict[str, Any]] = field(default_factory=list)
    business_errors: list[dict[str, Any]] = field(default_factory=list)
    ui_anomalies: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "action": self.action,
            "target": self.target,
            "url": self.url,
            "title": self.title,
            "screenshot": self.screenshot,
            "som_screenshot": self.som_screenshot,
            "state_hash": self.state_hash,
            "revisited": self.revisited,
            "console_errors": self.console_errors,
            "failed_requests": self.failed_requests,
            "business_errors": self.business_errors,
            "ui_anomalies": self.ui_anomalies,
            "note": self.note,
            "ts": self.ts,
        }


class BrowserExplorerSession:
    """管理一次 AI 自主探索的 Playwright 生命周期、安全守卫与状态追踪。"""

    def __init__(
        self,
        project: ProjectConfig,
        surface_code: str,
        screenshot_dir: Path,
        *,
        max_steps: int = 50,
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
        self._passive_observer: PassivePageObserver | None = None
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
        if len(self.network_logs) > 2000:
            self.network_logs = self.network_logs[-2000:]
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
        self._uses_hash_routing = "/#/" in base_url
        clean_base = base_url.split("#", 1)[0].rstrip("/") or base_url
        is_h5 = "h5" in surface_code.lower()
        viewport = {"width": 390, "height": 844} if is_h5 else {"width": 1440, "height": 900}
        self._context = self._browser.new_context(
            base_url=clean_base, viewport=viewport, is_mobile=is_h5, locale="zh-CN", ignore_https_errors=True
        )
        def _on_route(route: Any) -> None:
            req = route.request
            if not self._host_allowed(req.url):
                route.abort()
                return
            allow_managed_mut = (
                self.allow_destructive and os.environ.get("AQA_ALLOW_MANAGED_CRED_MUTATION") == "1"
            )
            if not allow_managed_mut:
                post_data: Any = None
                with suppress(Exception):
                    post_data = req.post_data
                reason = check_managed_account_mutation(
                    self.project, self._current_actor, req.method, req.url, post_data
                )
                if not reason and os.environ.get("AQA_ALLOW_MANAGED_CRED_MUTATION") == "1":
                    reason = _detect_managed_account_mutation(
                        self.project, self._current_actor, req.method, req.url, post_data
                    )
                if reason:
                    route.fulfill(
                        status=403,
                        content_type="application/json",
                        body=json.dumps({"error": reason}, ensure_ascii=False),
                    )
                    return
            route.continue_()

        self._context.route("**/*", _on_route)
        self._page = self._context.new_page()
        self._page.set_default_timeout(12000)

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

        def _on_http_entry(entry: dict[str, Any]) -> None:
            enriched = {
                **entry,
                "actor": self._current_actor,
                "surface": self.surface_code,
                "step": len(self.steps) + 1,
            }
            self._append_http_log(enriched)
            res_type = str(enriched.get("resource_type") or "").lower()
            ct = str(enriched.get("content_type") or "").lower()
            if res_type in ("xhr", "fetch") or "json" in ct:
                body_redacted = enriched.get("response_body")
                preview = (
                    json.dumps(body_redacted, ensure_ascii=False)[:300]
                    if isinstance(body_redacted, (dict, list))
                    else str(body_redacted or "")[:300]
                )
                self._pending_api_responses.append(
                    {
                        "method": enriched.get("method"),
                        "url": enriched.get("url"),
                        "status": enriched.get("status"),
                        "business_error": enriched.get("business_error"),
                        "body_preview": preview,
                    }
                )

        self._passive_observer = attach_passive_observers(
            self._page,
            host_allowed=self._host_allowed,
            actor=actor,
            surface=surface_code,
            on_http_entry=_on_http_entry,
        )
        if actor:
            with _acquire_actor_lock(self.project.id, actor):
                self._auth.ui_login(self._page, actor, base=surface_code)

    def _check_budget(self) -> None:
        if len(self.steps) >= self.max_steps:
            raise RuntimeError(f"已达到本次探索最大步数上限（{self.max_steps} 步），请汇总发现并结束探索")

    def get_network_logs(self, url_filter: str = "", include_body: bool = True, limit: int = 60) -> list[dict[str, Any]]:
        """检索本次探索期间记录的脱敏 XHR/Fetch/JSON 网络日志。"""
        flt = (url_filter or "").strip().lower()
        cap = max(1, min(int(limit or 60), 500))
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
        element_limit: int = 400,
    ) -> dict[str, Any]:
        assert self._page is not None
        if action in ("click", "click_xy", "press", "fill", "select_option", "hover", "upload_file"):
            self._page.wait_for_timeout(250)
        with suppress(Exception):
            self._page.wait_for_load_state("networkidle", timeout=3500)
        data = self._page.evaluate(ENHANCED_SNAPSHOT_JS, scope_selector or "")
        self._last_elements = data.get("elements") or []
        url = str(data.get("url") or self._page.url)
        title = str(data.get("title") or "")
        total_elems = int(data.get("total_interactive_elements") or len(self._last_elements))
        aria_excerpt = capture_aria_excerpt(self._page, scope_selector or "")

        aria_digest = hashlib.sha256(aria_excerpt.encode("utf-8")).hexdigest()[:8] if aria_excerpt else ""
        sig_src = f"{url}|{'|'.join(data.get('headings') or [])}|{total_elems}|{bool(data.get('has_active_modal'))}|{aria_digest}"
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

        som_name = ""
        if shot_name:
            som_candidate = f"step-{step_no:03d}-som.jpg"
            if render_som_overlay(
                self.screenshot_dir / shot_name,
                self._last_elements,
                self.screenshot_dir / som_candidate,
            ):
                som_name = som_candidate

        ui_anomalies = collect_dom_anomalies(self._page, is_h5=("h5" in self.surface_code.lower()))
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

        if self._passive_observer is not None:
            drained = self._passive_observer.drain_events()
            for pe in drained.get("page_errors") or []:
                c_errs.append(f"pageerror: {str(pe.get('message') or '')[:300]}")
            for ce in drained.get("console_errors") or []:
                c_errs.append(f"console.error: {str(ce.get('text') or '')[:300]}")
            for cw in drained.get("console_warnings") or []:
                w_text = str(cw.get("text") or "")[:300]
                c_errs.append(f"console.warn: {w_text}")
                ui_anomalies.append(
                    {
                        "kind": "console_warning",
                        "text": w_text,
                        "url": str(cw.get("url") or ""),
                        "detail": f"前端框架告警: {w_text}",
                    }
                )
            for fr in drained.get("failed_requests") or []:
                if fr.get("kind") == "requestfailed":
                    ui_anomalies.append(
                        {
                            "kind": "requestfailed",
                            "method": fr.get("method", "GET"),
                            "url": fr.get("url", ""),
                            "failure": fr.get("failure", ""),
                            "detail": f"网络请求失败({fr.get('method', 'GET')} {fr.get('url', '')}): {fr.get('failure', '')}",
                        }
                    )
                else:
                    f_reqs.append(fr)
            for be in drained.get("business_errors") or []:
                b_errs.append(be)

        ev = StepEvent(
            step=step_no,
            action=action,
            target=target,
            url=url,
            title=title,
            screenshot=shot_name,
            som_screenshot=som_name,
            state_hash=state_hash,
            revisited=revisited,
            console_errors=c_errs[:20],
            failed_requests=f_reqs[:20],
            business_errors=b_errs[:20],
            ui_anomalies=ui_anomalies[:30],
            note=note,
        )
        self.steps.append(ev)

        offset = max(0, int(element_offset or 0))
        limit = max(1, min(int(element_limit or 400), 600))
        elem_lines = []
        for e in self._last_elements[offset : offset + limit]:
            label = e.get("text") or e.get("placeholder") or e.get("aria_label") or e.get("href") or ""
            if not label and e.get("tag") in ("canvas", "svg") and isinstance(e.get("rect"), dict):
                rect = e["rect"]
                cx = int(rect.get("x", 0)) + int(rect.get("w", 0)) // 2
                cy = int(rect.get("y", 0)) + int(rect.get("h", 0)) // 2
                label = f"center=({cx},{cy})"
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
            "ui_anomalies": ui_anomalies[:30],
            "recent_api_responses": api_resps[-20:],
            "dialogs": dialogs[:10],
            "interactive_elements": elem_lines,
            "aria_snapshot": aria_excerpt,
            "body_excerpt": data.get("bodyText", "")[:4500],
            "screenshot": shot_name,
            "som_screenshot": som_name,
        }

    def _normalize_goto_target(self, path_or_url: str) -> str:
        target = (path_or_url or "").strip()
        if not target or target.startswith(("http://", "https://")):
            return target
        cur_url = (self._page.url or "") if self._page is not None else ""
        uses_hash = getattr(self, "_uses_hash_routing", False) or ("/#/" in cur_url)
        if (
            uses_hash
            and target.startswith("/")
            and "#" not in target
            and not target.startswith(("/api/", "/rest/", "/ftp", "/metrics", "/assets/", "/public/", "/socket.io", "/v1/", "/v2/"))
            and not re.search(r"\.[A-Za-z0-9]{2,5}$", target.split("?", 1)[0])
        ):
            return "/#" + target
        return target

    def goto(self, path_or_url: str, *, record_step: bool = True) -> dict[str, Any]:
        if record_step:
            self._check_budget()
        assert self._page is not None
        resolved = self._normalize_goto_target(path_or_url)
        if resolved.startswith(("http://", "https://")) and not self._host_allowed(resolved):
            raise PermissionError(f"出口白名单禁止访问外部地址：{resolved}")
        self._page.goto(resolved, wait_until="domcontentloaded", timeout=15000)
        return self.snapshot(action="goto", target=resolved) if record_step else {}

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

    def click_xy(self, x: int, y: int) -> dict[str, Any]:
        """坐标点击兜底：适用于 Canvas/SVG/图标/无文本元素，仍受危险按钮守卫保护。"""
        self._check_budget()
        assert self._page is not None
        xi, yi = int(x), int(y)
        if not self.allow_destructive:
            hit_text = ""
            with suppress(Exception):
                hit_text = str(
                    self._page.evaluate(
                        """([px, py]) => {
                            const el = document.elementFromPoint(px, py);
                            if (!el) return '';
                            const target = (el.closest && el.closest('button, a, [role="button"], [role="menuitem"]')) || el;
                            const parts = [
                                target.innerText || target.textContent || '',
                                target.getAttribute ? (target.getAttribute('aria-label') || '') : '',
                                target.getAttribute ? (target.getAttribute('title') || '') : '',
                                el.getAttribute ? (el.getAttribute('aria-label') || '') : '',
                                el.getAttribute ? (el.getAttribute('title') || '') : '',
                            ];
                            return parts.join(' ').replace(/\\s+/g, ' ').trim().slice(0, 200);
                        }""",
                        [xi, yi],
                    )
                    or ""
                )
            if hit_text and DANGEROUS_CLICK_RE.search(hit_text):
                raise PermissionError(
                    f"安全护栏已拦截高危破坏性坐标点击 ({xi},{yi})「{hit_text.strip()[:40]}」（如需点击请在探索配置中显式放开）"
                )
        self._page.mouse.click(float(xi), float(yi))
        return self.snapshot(action="click_xy", target=f"({xi},{yi})")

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
