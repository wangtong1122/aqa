"""W4 AI 自主探索浏览器会话引擎（Playwright 同步封装，运行在独立线程中供 MCP 工具调用）。

核心能力：
- 复用 4 种内置认证策略与自定义插件（AuthManager.ui_login）自动登录被测 Web / H5；
- 强制出口域名白名单（allowed_hosts），拦截一切外网跳转；
- 危险按钮守卫：默认拦截包含“删除/清空/注销/重置/销毁”等高危文案的点击，防止探索破坏测试环境；
- 紧凑 DOM 可交互元素快照（带编号 [0], [1]...），文本大模型无需视觉即可精准点选与填表；
- 自动监听 JS pageerror、console.error、HTTP >= 400 接口请求（脱敏），每步落盘真实 PNG 截图；
- 状态指纹去重（URL + 页面主标题 + 交互控件摘要），帮助 Agent 避免在已逛过的页面死循环。
"""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aqa.config import ProjectConfig
from aqa.runtime.auth import AuthManager
from aqa.runtime.context import redact

DANGEROUS_CLICK_RE = re.compile(
    r"(删除|清空|销毁|注销账号|全部删除|彻底删除|批量删除|重置数据库|格式化|下线全部|delete\s+all|truncate|drop\s+table|destroy)",
    re.IGNORECASE,
)

# 在页面中抽取紧凑可交互控件清单与页面文本摘要（纯只读 JS）
SNAPSHOT_JS = """
() => {
  const isVisible = (el) => {
    const style = window.getComputedStyle(el);
    if (!style || style.visibility === 'hidden' || style.display === 'none' || style.opacity === '0') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1;
  };
  const nodes = Array.from(document.querySelectorAll(
    'a[href], button, input:not([type="hidden"]), textarea, select, [role="button"], [role="tab"], [role="menuitem"], .el-menu-item, .el-sub-menu__title, .van-tab, .van-tabbar-item'
  ));
  const elements = [];
  let idx = 0;
  for (const el of nodes) {
    if (!isVisible(el)) continue;
    el.setAttribute('data-aqa-idx', String(idx));
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const text = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
    const placeholder = (el.getAttribute('placeholder') || '').trim().slice(0, 40);
    const inputType = el.getAttribute('type') || '';
    const href = el.getAttribute('href') || '';
    const disabled = el.disabled || el.getAttribute('aria-disabled') === 'true';
    elements.push({ idx, tag, role, type: inputType, text, placeholder, href: href.slice(0, 80), disabled });
    idx += 1;
    if (idx >= 80) break;
  }
  const headings = Array.from(document.querySelectorAll('h1, h2, h3, .el-page-header__content, .van-nav-bar__title'))
    .filter(isVisible)
    .map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim())
    .filter(Boolean)
    .slice(0, 8);
  const bodyText = (document.body ? document.body.innerText : '').replace(/[ \\t]+/g, ' ').replace(/\\n{3,}/g, '\\n\\n').trim().slice(0, 2200);
  return { title: document.title || '', url: location.href, headings, elements, bodyText };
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
    note: str = ""
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step, "action": self.action, "target": self.target, "url": self.url,
            "title": self.title, "screenshot": self.screenshot, "state_hash": self.state_hash,
            "revisited": self.revisited, "console_errors": self.console_errors,
            "failed_requests": self.failed_requests, "note": self.note, "ts": self.ts,
        }


class BrowserExplorerSession:
    """管理一次 W4 自主探索的 Playwright 生命周期、安全守卫与状态追踪。"""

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
        self._pending_console_errors: list[str] = []
        self._pending_failed_requests: list[dict[str, Any]] = []
        self._last_elements: list[dict[str, Any]] = []

    def _host_allowed(self, url: str) -> bool:
        if url.startswith(("data:", "blob:", "about:")):
            return True
        host = urlparse(url).hostname or ""
        allowed = self.project.environment.allowed_hosts
        return host in allowed or any(host.endswith("." + h) for h in allowed)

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

        def _on_resp(resp: Any) -> None:
            if resp.status >= 400:
                body_preview = ""
                with suppress(Exception):
                    ct = resp.headers.get("content-type", "")
                    if "json" in ct or "text" in ct:
                        body_preview = resp.text()[:400]
                self._pending_failed_requests.append(
                    redact({"status": resp.status, "method": resp.request.method, "url": resp.url, "body": body_preview})
                )

        self._page.on("response", _on_resp)
        if actor:
            self._auth.ui_login(self._page, actor, base=surface_code)

    def _check_budget(self) -> None:
        if len(self.steps) >= self.max_steps:
            raise RuntimeError(f"已达到本次探索最大步数上限（{self.max_steps} 步），请汇总发现并结束探索")

    def snapshot(self, *, action: str = "snapshot", target: str = "", note: str = "") -> dict[str, Any]:
        assert self._page is not None
        if action in ("click", "press", "fill"):
            self._page.wait_for_timeout(250)
        with suppress(Exception):
            self._page.wait_for_load_state("networkidle", timeout=3500)
        data = self._page.evaluate(SNAPSHOT_JS)
        self._last_elements = data.get("elements") or []
        url = str(data.get("url") or self._page.url)
        title = str(data.get("title") or "")

        sig_src = f"{url}|{'|'.join(data.get('headings') or [])}|{len(self._last_elements)}"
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
        self._pending_console_errors.clear()
        self._pending_failed_requests.clear()

        ev = StepEvent(
            step=step_no, action=action, target=target, url=url, title=title, screenshot=shot_name,
            state_hash=state_hash, revisited=revisited, console_errors=c_errs[:20],
            failed_requests=f_reqs[:20], note=note,
        )
        self.steps.append(ev)

        elem_lines = []
        for e in self._last_elements[:60]:
            label = e.get("text") or e.get("placeholder") or e.get("href") or ""
            extra = f" type={e['type']}" if e.get("type") else ""
            dis = " [disabled]" if e.get("disabled") else ""
            elem_lines.append(f"[{e['idx']}] <{e['tag']}{extra}> {label}{dis}")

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
            "headings": data.get("headings") or [],
            "console_errors": c_errs[:15],
            "failed_requests": f_reqs[:15],
            "interactive_elements": elem_lines,
            "body_excerpt": data.get("bodyText", "")[:1600],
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
