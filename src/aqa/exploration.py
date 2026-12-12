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
    check_responsive_layout,
    collect_dom_anomalies,
    format_sentinel_block,
    normalize_ui_route,
    render_som_overlay,
)

DANGEROUS_CLICK_RE = re.compile(
    r"(删除|清空|销毁|注销账号|全部删除|彻底删除|批量删除|重置数据库|格式化|下线全部|delete\s+all|truncate|drop\s+table|destroy)",
    re.IGNORECASE,
)

INTERACTIVE_ACTIONS = frozenset({"click", "click_xy", "fill", "select_option", "press", "upload_file"})

_ACTIONABLE_CONTROL_TAGS = frozenset({"input", "select", "textarea", "button"})
_ACTIONABLE_CONTROL_ROLES = frozenset(
    {"button", "combobox", "checkbox", "radio", "switch", "slider", "tab", "spinbutton", "searchbox"}
)

CORE_QA_ORACLES_GUIDE = (
    "General QA Bug-Hunting Oracles (apply continuously during live browser interaction):\n"
    "1. Control State-Delta Oracle: Click `+`/`-`/quantity steppers, sort toggles (ASC vs DESC), price/range sliders, "
    "remove/clear buttons, and pagination — verify rendered DOM order/count AND outgoing XHR query parameters (`browser_network_log`) "
    "actually change in the expected direction (e.g. sort isn't reversed/ignored, max/min slider param isn't dropped, `+` actually increments).\n"
    "2. Write-Readback Field Mapping Oracle: When submitting registration, profile, billing/shipping address, checkout, or settings forms, "
    "use distinct identifiable values for EVERY field (`first_name != last_name`, `city != state != country != postcode`, distinct street/phone), "
    "save, reload/re-open, and verify no fields were swapped, dropped, or rendered as `undefined` / `* not found`.\n"
    "3. Feedback vs Side-Effect Consistency Oracle: Cross-check UI toasts/alerts against XHR responses and DB/reload state — catch error toasts "
    "shown when an item WAS added/saved, HTTP 500 crashes after non-atomic DB writes leaving dirty cart/state, and file upload mismatches "
    "(valid PDF/JPG/TXT wrongly rejected vs 0KB empty file wrongly accepted).\n"
    "4. Compound Filter & Copy/Sentinel Inspection: Combine 2+ filters/tabs/search simultaneously to verify active filters aren't silently dropped; "
    "verify navigation links land on the intended route (e.g. does Home actually go home?); inspect headings, placeholders, `<select>` options, "
    "button labels, and `[DOM/A11y/Layout Sentinel]` alerts for natural-language typos, broken images, empty controls, leaked `undefined`/`NaN`/"
    "`Error NNN`/`* not found` placeholders, WCAG A11y violations (missing `<label>`/`alt`, ungrouped filter checkboxes, contrast < 4.5), and "
    "`390x844` mobile layout collisions/overflows — report EACH distinct confirmed bug separately via `report_finding`!"
)

PERSONA_PROMPTS: dict[str, str] = {
    "flow_walker": (
        "角色人设【核心业务流程与状态闭环巡检员（Flow Walker）】：\n"
        "- 执行纪律：严禁把轮次消耗在后台源码大规模 Grep/Read 扫描上！将 90%+ 的轮次用于真实浏览器交互（`click`/`fill`/`select_option`/`press`）+ "
        "`browser_network_log` 与 `query_readonly_db` 状态闭环核验，杜绝只调 `browser_goto` 不点控件的走马观花式巡游。\n"
        "- Control State-Delta Oracle（控件状态增量预言机）：逐一操作数量 `+`/`-` 步进器、列表排序切换（ASC vs DESC）、价格/范围滑块（slider）、"
        "删除/移除按钮与分页控件，核对 DOM 列表顺序/数量/总价及发出的 XHR 查询参数是否按正确方向变化（排查排序方向反置、滑块极值参数丢失、`+` 点击无效或总额计算错误）。\n"
        "- Write-Readback Field Mapping Oracle（写入-回读字段映射预言机）：提交注册、个人资料、账单/收货地址或设置表单时，每个字段必须填写彼此不同且可辨识的值"
        "（`first_name != last_name`、`city != state != country != postcode`，必要时带 `[AQA-TEST]` 前缀），保存后刷新或重进页面逐字段回读，"
        "严查字段张冠李戴（互换）、静默丢失或回显为 `undefined` / `* not found`。\n"
        "- Feedback vs Side-Effect Consistency Oracle（反馈与副作用一致性预言机）：交叉核对页面 Toast/提示与 XHR/数据库真实副作用，"
        "捕获「弹出报错 Toast 但商品/数据实际已写入」「返回 HTTP 500 却已脏写购物车/业务表」等非原子状态不一致缺陷。\n"
        "- Compound Filter & Copy/Sentinel Inspection（复合筛选与文案/哨兵巡检）：叠加 2 个以上筛选条件/状态标签/搜索词验证已选筛选不会被静默丢弃；"
        "核查导航链接跳转目标是否正确（如 Home/导航项是否跳错页面），关注标题/按钮/占位符拼写错误及 `[DOM/A11y/Layout Sentinel]` 告警，每个独立真实缺陷分别调用 `report_finding` 上报。"
    ),
    "boundary_breaker": (
        "角色人设【边界输入与异常状态破坏者（Boundary Breaker）】：\n"
        "- 执行纪律：严禁在后台源码做宽泛 Grep/Read 扫盘！保持 90%+ 轮次在真实浏览器表单、上传框、筛选器与多步向导上做交互式边界爆破（写入数据带 `[AQA-TEST]` 前缀）。\n"
        "- Write-Readback Field Mapping Oracle（多字段独立标识回读）：对所有多字段表单填入互异的边界值/特殊字符/变音符号（`first_name != last_name`、"
        "`city != state != country != postcode`）、日期/年龄临界值（off-by-one 校验）、零/负数/极大值与超长文本，提交并刷新验证后端校验、转义与字段映射无互换或 `undefined` 泄漏。\n"
        "- Feedback vs Side-Effect Consistency Oracle（上传与异常事务一致性）：在文件上传控件对比测试合规文档/图片（有效 PDF/JPG/TXT 是否被误拒）与 0KB 空文件/非法后缀（是否被放行）；"
        "观察表单报错或 HTTP 4xx/5xx 时是否产生半截入库、重复扣减或错误 Toast 与实际落库结果相悖。\n"
        "- Control State-Delta & Select Option Oracle（控件极值与下拉异常）：测试数量步进器下限（0/1/`-`）、滑块两端极值、空搜索与复合筛选组合；"
        "展开所有 `<select>` 下拉框排查泄漏的 `Error NNN` 异常选项或非提示文案却绑定空 `value=\"\"` 的坏选项。\n"
        "- Copy/Sentinel Inspection：结合 `[DOM/A11y/Layout Sentinel]` 报告的运行时占位符泄漏（`undefined`/`NaN`/`[object Object]`/`* not found`）、"
        "破图、空按钮与移动端溢出，逐一确认并独立调用 `report_finding`。"
    ),
    "ux_inspector": (
        "角色人设【交互体验、无障碍与响应式视觉巡检员（UX / A11y / Responsive Inspector）】：\n"
        "- 执行纪律：严禁把轮次浪费在读取后端仓库代码上！将 90%+ 轮次投入真实页面交互、导航走查、无障碍审计与 `390x844` 移动端响应式布局检测。\n"
        "- Zero-Token Sentinel & Copy Audit（哨兵告警与自然语言文案深查）：逐页核查 `[DOM/A11y/Layout Sentinel]` 自动检出的破图（`naturalWidth === 0`）、"
        "无文本且无 `aria-label`/`title` 的空按钮或空链接、泄漏的运行时占位符（`undefined`/`NaN`/`[object Object]`/`Error NNN`/`Missing value`/`* not found`），"
        "同时仔细审视顶部导航、按钮文案、表单标签、表头与占位符中的自然语言拼写错误（typos）、重复粘贴表头及跳错目标的导航链接（如点击首页/栏目却跳往错误路由）。\n"
        "- WCAG A11y & Contrast Audit（无障碍与对比度预言机）：核实可见 `<input>`/`<select>`/`<textarea>` 是否缺失关联 `<label>`/`aria-label`/`aria-labelledby`、"
        "`<img>` 是否缺失 `alt`、筛选复选框/单选组是否缺失 `<fieldset>`/`role=\"group\"`、链接与表单标签前景色/背景色对比度是否低于 WCAG AA `4.5:1`。\n"
        "- Responsive `390x844` Collision & Overflow Check（移动端视口碰撞与截断）：在关键路由检查 `390x844` 视口下的横向溢出（`scrollWidth > innerWidth + 4`）"
        "以及同行按钮/徽标/图标的矩形重叠（overlap > 20%）或文本溢出遮挡相邻控件。\n"
        "- Control State-Delta & Compound Filter Check：点击排序切换、筛选复选框组合、分页与弹窗，验证 UI 渲染与 API 返回数据一致（排查 API 返回非空数据但页面/图表空白），"
        "对每个独立 UI / 文案 / A11y / 响应式缺陷分别调用 `report_finding`（一洞一单，切勿把不同缺陷混为一谈）。"
    ),
    "security_auditor": (
        "角色人设【权限隔离、越权与跨账号状态审计员（Security Auditor）】：\n"
        "- 先快速查阅 `.aqa-context/code_map/` 权限风险提示与 `account_data_map.md`，随后在真实浏览器与 API 上执行跨角色操作、受限路由直访与网络响应审查。\n"
        "- Public-Read vs Private BOLA/Unauth Oracle（公开只读与私有越权甄别）：审查跨账号读取（BOLA/IDOR）前，务必区分故意公开的目录/搜索/公开仓库只读接口"
        "（匿名无 Cookie/Token 访问同样返回 200 且不含任何私有账户/订单/账单/管理字段）与真正的私有资源（账单/订单/用户资料/收藏夹/私信/管理后台），杜绝公开目录误报。\n"
        "- Write-Readback & BOPLA Field Audit：通过 `browser_network_log` 检查 HTTP 200 JSON 是否过度暴露密码哈希、密钥、他人邮箱/手机/财务薪资字段；"
        "编辑个人/地址表单时使用互异字段值验证不会跨字段污染或越权覆盖他人记录（严禁修改托管测试账号密码/邮箱/用户名，改密测试请自注册 `[AQA-TEST]` 临时账号）。\n"
        "- Stale-State & Feedback Consistency Oracle（跨账号陈旧状态与副作用一致性）：测试账号 A 打开详情/表单后账号 B 锁定/归档/删除目标对象，验证账号 A 提交时优雅报错而非爆出 HTTP 500 或原始 JSON 异常；"
        "同时留意 `[DOM/A11y/Layout Sentinel]` 暴露的敏感错误码或异常占位符，确认后逐一 `report_finding`。"
    ),
    "cross_surface": (
        "角色人设【多端协同与跨视角一致性巡检员（Cross-Surface Inspector）】：\n"
        "- 按 `.aqa-context/contracts/` 与业务流在发起端真实操作表单/状态变更（遵循 Write-Readback 各字段互异原则与 Control State-Delta 校验），"
        "再用 `browser_switch_actor` 切换到接收端或移动端视角验证数据、筛选计数、状态流转与 `390x844` 响应式渲染完全同步，不一致处逐一 `report_finding`。"
    ),
}


def get_persona_prompt(persona: str) -> str:
    """获取指定探索人设的深度交互与预言机提示词（未知人设回退至 `flow_walker`）。"""
    return PERSONA_PROMPTS.get((persona or "").strip(), PERSONA_PROMPTS["flow_walker"])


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
        persona: str | None = None,
        auto_responsive_probe: bool = True,
    ) -> None:
        self.project = project
        self.surface_code = surface_code
        self.screenshot_dir = screenshot_dir
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        self.max_steps = max_steps
        self.allow_destructive = allow_destructive
        self.persona = persona
        self.auto_responsive_probe = auto_responsive_probe

        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._passive_observer: PassivePageObserver = PassivePageObserver(surface=surface_code)
        self._auth = AuthManager(project)
        self._current_actor: str | None = None
        self._default_viewport: dict[str, int] = (
            {"width": 390, "height": 844} if "h5" in surface_code.lower() else {"width": 1440, "height": 900}
        )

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

        # Sentinel & Interaction Coach state tracking
        self._responsive_probed_routes: set[str] = set()
        self.consecutive_gotos: int = 0
        self.goto_action_count: int = 0
        self.interactive_action_count: int = 0
        self.interacted_routes: set[str] = set()
        self.route_interaction_counts: dict[str, int] = {}
        self.discovered_control_routes: dict[str, int] = {}
        self._last_norm_route: str = "/"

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
        self._default_viewport = dict(viewport)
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

        prev_seen_keys = set(self._passive_observer.seen_anomaly_keys) if self._passive_observer is not None else set()
        prev_history = list(self._passive_observer.anomaly_history) if self._passive_observer is not None else []
        self._passive_observer = attach_passive_observers(
            self._page,
            host_allowed=self._host_allowed,
            actor=actor,
            surface=surface_code,
            on_http_entry=_on_http_entry,
        )
        self._passive_observer.seen_anomaly_keys.update(prev_seen_keys)
        self._passive_observer.anomaly_history.extend(prev_history)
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

    @staticmethod
    def _count_actionable_page_controls(elements: list[dict[str, Any]]) -> int:
        count = 0
        for el in elements or []:
            if not isinstance(el, dict) or el.get("disabled"):
                continue
            tag = str(el.get("tag") or "").lower()
            role = str(el.get("role") or "").lower()
            if tag in _ACTIONABLE_CONTROL_TAGS or role in _ACTIONABLE_CONTROL_ROLES:
                count += 1
        return count

    def _update_action_coaching(self, *, action: str, norm_route: str, step_no: int, control_count: int) -> str:
        if action in INTERACTIVE_ACTIONS:
            self.consecutive_gotos = 0
            self.interactive_action_count += 1
            self.interacted_routes.add(self._last_norm_route)
            self.interacted_routes.add(norm_route)
            self.route_interaction_counts[self._last_norm_route] = (
                self.route_interaction_counts.get(self._last_norm_route, 0) + 1
            )
            if norm_route != self._last_norm_route:
                self.route_interaction_counts[norm_route] = self.route_interaction_counts.get(norm_route, 0) + 1
        elif action == "goto":
            self.consecutive_gotos += 1
            self.goto_action_count += 1

        self._last_norm_route = norm_route
        if control_count > 0:
            self.discovered_control_routes[norm_route] = max(
                self.discovered_control_routes.get(norm_route, 0), control_count
            )

        nudges: list[str] = []
        if self.consecutive_gotos >= 3 and control_count > 0:
            nudges.append(
                f"Stop passive `goto` tourism: you executed {self.consecutive_gotos} consecutive `goto` navigations "
                f"without interacting with any page controls, and `{norm_route}` has {control_count} actionable "
                "controls (forms/buttons/inputs/filters). Test the controls on THIS page right now (`click`, `fill` "
                "with distinct field values, `select_option`, `press`) and verify DOM + XHR state deltas before jumping away!"
            )

        remaining_steps = max(0, self.max_steps - step_no)
        remaining_ratio = remaining_steps / max(1, self.max_steps)
        unexplored_routes = [
            r for r, cnt in self.discovered_control_routes.items() if cnt > 0 and r not in self.interacted_routes
        ]
        under_explored_current = control_count > 0 and self.route_interaction_counts.get(norm_route, 0) == 0
        if (
            step_no >= 2
            and remaining_ratio > 0.35
            and (unexplored_routes or under_explored_current)
            and (
                self.consecutive_gotos >= 2
                or action in ("snapshot", "back", "goto")
                or len(unexplored_routes) >= 2
            )
        ):
            pending_list = ", ".join(unexplored_routes[:5]) if unexplored_routes else norm_route
            nudges.append(
                f"Do NOT wrap up prematurely: {remaining_steps}/{self.max_steps} steps ({round(remaining_ratio * 100)}%) "
                f"remain (>35% budget left) while interactive controls/routes remain unexplored ({pending_list}). "
                "Continue exercising forms, filters, sort/stepper controls, and verifying sentinel findings!"
            )

        if not nudges:
            return ""
        return "[Interaction Coach]\n" + "\n".join(f"- {msg}" for msg in nudges)

    def check_responsive_layout(
        self,
        width: int = 390,
        height: int = 844,
        *,
        record_step: bool = True,
    ) -> dict[str, Any]:
        """临时切换至 `390x844` 移动视口检测横向溢出与同排控件碰撞重叠，在 `try/finally` 中无条件恢复原桌面视口。"""
        if record_step:
            self._check_budget()
        assert self._page is not None
        res = check_responsive_layout(
            self._page,
            width=width,
            height=height,
            default_desktop_viewport=self._default_viewport,
        )
        cur_url = str(getattr(self._page, "url", "") or "")
        norm_route = normalize_ui_route(cur_url)
        self._responsive_probed_routes.add(norm_route)
        anomalies = list(res.get("anomalies") or [])
        if self._passive_observer is not None:
            self._passive_observer.record_dom_anomalies(cur_url, anomalies)
        sentinel_text = format_sentinel_block(cur_url, anomalies)
        if not record_step:
            return {**res, "route": norm_route, "sentinel_alerts": sentinel_text}
        snap = self.snapshot(
            action="check_responsive_layout",
            target=f"{width}x{height}",
            extra_sentinel_anomalies=anomalies,
            force_surface_anomalies=True,
        )
        snap["responsive_layout"] = {
            "viewport_tested": res["viewport_tested"],
            "restored_viewport": res["restored_viewport"],
            "anomalies_count": len(anomalies),
            "anomalies": anomalies,
        }
        return snap

    def browser_check_responsive_layout(
        self,
        width: int = 390,
        height: int = 844,
        *,
        record_step: bool = True,
    ) -> dict[str, Any]:
        """`check_responsive_layout` 的工具同名入口。"""
        return self.check_responsive_layout(width=width, height=height, record_step=record_step)

    def snapshot(
        self,
        *,
        action: str = "snapshot",
        target: str = "",
        note: str = "",
        scope_selector: str = "",
        element_offset: int = 0,
        element_limit: int = 400,
        extra_sentinel_anomalies: list[dict[str, Any]] | None = None,
        force_surface_anomalies: bool = False,
    ) -> dict[str, Any]:
        assert self._page is not None
        if action in ("click", "click_xy", "press", "fill", "select_option", "hover", "upload_file"):
            self._page.wait_for_timeout(250)
        with suppress(Exception):
            self._page.wait_for_load_state("networkidle", timeout=3500)

        is_h5 = "h5" in self.surface_code.lower()
        pre_url = str(getattr(self._page, "url", "") or "")
        pre_norm_route = normalize_ui_route(pre_url)
        auto_resp_anomalies: list[dict[str, Any]] = []
        if (
            self.auto_responsive_probe
            and not is_h5
            and action != "check_responsive_layout"
            and pre_url.startswith(("http://", "https://"))
            and pre_norm_route not in self._responsive_probed_routes
        ):
            self._responsive_probed_routes.add(pre_norm_route)
            with suppress(Exception):
                resp_probe = check_responsive_layout(
                    self._page,
                    width=390,
                    height=844,
                    default_desktop_viewport=self._default_viewport,
                )
                auto_resp_anomalies = list(resp_probe.get("anomalies") or [])

        data = self._page.evaluate(ENHANCED_SNAPSHOT_JS, scope_selector or "")
        self._last_elements = data.get("elements") or []
        url = str(data.get("url") or self._page.url)
        norm_route = normalize_ui_route(url)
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

        raw_dom_anomalies = collect_dom_anomalies(self._page, is_h5=is_h5)
        combined_sentinel = [*raw_dom_anomalies, *auto_resp_anomalies, *(extra_sentinel_anomalies or [])]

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

        if self._passive_observer is None:
            self._passive_observer = PassivePageObserver(actor=self._current_actor, surface=self.surface_code)

        drained = self._passive_observer.drain_events()
        fresh_sentinel = self._passive_observer.record_dom_anomalies(url, combined_sentinel)
        surfaced_sentinel = combined_sentinel if force_surface_anomalies else fresh_sentinel
        ui_anomalies: list[dict[str, Any]] = list(surfaced_sentinel)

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

        sentinel_block = format_sentinel_block(url, surfaced_sentinel)
        control_count = self._count_actionable_page_controls(self._last_elements)
        coach_block = self._update_action_coaching(
            action=action,
            norm_route=norm_route,
            step_no=step_no,
            control_count=control_count,
        )
        effective_note = "\n".join(part for part in (note, sentinel_block, coach_block) if part)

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
            note=effective_note,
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

        out: dict[str, Any] = {
            "step": step_no,
            "remaining_steps": max(0, self.max_steps - step_no),
            "actor": self._current_actor,
            "surface": self.surface_code,
            "url": url,
            "normalized_route": norm_route,
            "title": title,
            "state_hash": state_hash,
            "revisited": revisited,
            "visited_pages_count": len(self.visited_urls),
            "action_stats": {
                "interactive_actions": self.interactive_action_count,
                "goto_actions": self.goto_action_count,
                "consecutive_gotos": self.consecutive_gotos,
            },
        }
        if sentinel_block:
            out["sentinel_alerts"] = sentinel_block
        if coach_block:
            out["interaction_coach"] = coach_block
        if action == "start":
            out["qa_oracles_guide"] = (
                get_persona_prompt(self.persona) if self.persona else CORE_QA_ORACLES_GUIDE
            )
        out.update(
            {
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
        )
        return out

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


def browser_check_responsive_layout(
    session: BrowserExplorerSession,
    width: int = 390,
    height: int = 844,
    *,
    record_step: bool = True,
) -> dict[str, Any]:
    """模块级快捷入口：对当前探索浏览器会话执行 `390x844` 响应式布局碰撞与溢出探测并恢复桌面视口。"""
    return session.check_responsive_layout(width=width, height=height, record_step=record_step)
