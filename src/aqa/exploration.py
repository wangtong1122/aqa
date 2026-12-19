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
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aqa.common import extract_business_error
from aqa.config import ProjectConfig
from aqa.guard.hooks import PROTECTED_PATH_PATTERNS
from aqa.runtime.auth import AuthManager, _detect_managed_account_mutation, check_managed_account_mutation
from aqa.runtime.ui_perception import (
    ENHANCED_SNAPSHOT_JS,
    PassivePageObserver,
    attach_passive_observers,
    capture_aria_excerpt,
    check_responsive_layout,
    classify_anomaly_tier,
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
    "save, reload/re-open, and verify no fields were swapped, dropped, silently truncated (e.g. 300 chars cut to 255), or rendered as `undefined` / `* not found`.\n"
    "3. Feedback vs Side-Effect Consistency & Stale-Tab Concurrency Oracle: Cross-check UI toasts/alerts against XHR responses and DB/reload state; "
    "use `browser_open_second_tab` + `browser_switch_tab` to mutate/delete/lock/close/disable an entity in Tab 1 while leaving an unsaved form/dialog/timer "
    "open in Tab 0, then submit on stale Tab 0 to catch raw JSON SyntaxErrors, HTTP 500s, blank 405 pages, or misleading success states.\n"
    "4. Compound Filter, Count Pluralization & Copy/Sentinel Inspection: Combine 2+ filters/tabs/search (including `%`/`_` wildcard probes) to verify "
    "active filters aren't silently dropped and status labels don't contradict; check singular vs plural count copy when count == 1 (`1 Followers`, `1 Commits`); "
    "verify navigation links land on the intended route; inspect headings, placeholders, `<select>` options, button labels, and `[DOM/A11y/Layout Sentinel]` "
    "alerts for typos, broken/hidden card images, empty controls, leaked `undefined`/`NaN`/`Error NNN`/`* not found`/raw i18n keys, and `390x844` mobile collisions "
    "— report EACH distinct confirmed bug separately via `report_finding`!"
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
        "严查字段张冠李戴（互换）、超长输入静默截断、静默丢失或回显为 `undefined` / `* not found`。\n"
        "- Feedback vs Side-Effect Consistency Oracle（反馈与副作用一致性预言机）：交叉核对页面 Toast/提示与 XHR/数据库真实副作用，"
        "捕获「弹出报错 Toast 但商品/数据实际已写入」「返回 HTTP 500 却已脏写购物车/业务表」等非原子状态不一致缺陷；若上游步骤 UI Bug 阻塞后续漏斗（如附件上传），先报阻塞缺陷再用 API 搭桥继续深测后续步骤。\n"
        "- Stale-Tab Concurrency Attack（双标签页陈旧状态并发攻击）：在 Tab 0 打开表单/弹窗/评论框/合并框或启动计时器保持未提交，调用 `browser_open_second_tab`（同账号或高权限账号）"
        "在 Tab 1 关闭/锁定/删除目标对象或在设置中禁用该功能模块，再调用 `browser_switch_tab(tab_index=0)` 回到未刷新的陈旧 Tab 0 点击保存/合并/取消/停止，"
        "捕获原始 `JSON SyntaxError`、HTTP `500`、空白 `405`/`Not Found` 页或假成功提示（测完可用 `browser_close_tab` 清理副标签页）。\n"
        "- Compound Filter, Pluralization & Copy/Sentinel Inspection（复合筛选保持、单复数计数与哨兵巡检）：叠加筛选条件 A（负责人/标签/分类）+ 关键词搜索（含 `%`/`_` 通配符）或状态 Tab 切换（Open/Closed/All），"
        "验证已选筛选条件不会被静默丢弃、列表状态文案不自相矛盾、汇总计数与实际行数一致；重点核查计数等于 `1` 时的单复数语法错误（如 `1 Followers`、`1 Commits`、`1 Participants`），"
        "核查导航链接跳转目标及 `[DOM/A11y/Layout Sentinel]` 告警，每个独立真实缺陷分别调用 `report_finding` 上报。"
    ),
    "boundary_breaker": (
        "角色人设【边界输入与异常状态破坏者（Boundary Breaker）】：\n"
        "- 执行纪律：严禁在后台源码做宽泛 Grep/Read 扫盘！保持 90%+ 轮次在真实浏览器表单、上传框、筛选器与多步向导上做交互式边界爆破（写入数据带 `[AQA-TEST]` 前缀）。\n"
        "- Write-Readback Field Mapping Oracle（多字段独立标识回读）：对所有多字段表单填入互异的边界值/特殊字符/变音符号/带斜杠作用域名称（`first_name != last_name`、"
        "`city != state != country != postcode`）、日期/年龄临界值（off-by-one 校验）、零/负数/极大值与 50~300+ 字符超长文本，提交并刷新验证后端校验、转义、是否静默截断（如 300 字符被静默截为 255 却弹成功提示）及字段映射无互换。\n"
        "- Stale-Tab Concurrency Attack（`browser_open_second_tab` + `browser_switch_tab` 双标签页陈旧状态爆破）：在 Tab 0 打开编辑框/弹窗/合并表单/进行中计时器不刷新，"
        "用 `browser_open_second_tab(path=..., actor=...)` 在 Tab 1 删除/锁定/归档该记录、撤销权限或关闭对应功能开关，随后 `browser_switch_tab(tab_index=0)` 在陈旧 DOM 上提交/取消，"
        "专门引爆 HTTP 500、未捕获 `JSON SyntaxError`、空白 405 页、卡死 loading 或幽灵写入！\n"
        "- Feedback vs Side-Effect Consistency Oracle（上传与异常事务一致性）：在文件上传控件对比测试合规文档/图片（有效 PDF/JPG/TXT 是否被误拒）与 0KB 空文件/超大文件/非法后缀（是否被放行）；"
        "观察表单报错或 HTTP 4xx/5xx 时是否产生半截入库、重复扣减或错误 Toast 与实际落库结果相悖。\n"
        "- Compound Filter, Pluralization & Select Option Oracle（复合筛选保持、单复数与下拉异常）：测试数量步进器下限（0/1/`-`）、滑块两端极值、含 `%`/`_` 通配符的复合筛选组合（验证切换 Tab 或搜索后原筛选条件不丢失）"
        "以及计数为 `1` 时的单复数文案（如 `1 Followers`、`1 Commits`）；展开所有 `<select>` 下拉框排查泄漏的 `Error NNN` 异常选项或非提示文案却绑定空 `value=\"\"` 的坏选项。\n"
        "- Copy/Sentinel Inspection：结合 `[DOM/A11y/Layout Sentinel]` 报告的运行时占位符/未翻译 i18n 键泄漏（`undefined`/`NaN`/`[object Object]`/`* not found`/`form.*`）、"
        "破图/卡片隐藏图片、含 `&nbsp;` 空按钮与移动端溢出，逐一确认并独立调用 `report_finding`。"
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


from aqa.common import is_host_allowed
from aqa.runtime.db import actor_session_lock as _acquire_actor_lock


def _find_chromium_executable(pw: Any | None = None) -> str | None:
    """优先使用当前 Playwright 版本内置浏览器；若本地仅缓存了其他 revision 则自动复用。"""
    if pw is not None:
        with suppress(Exception):
            default_exe = pw.chromium.executable_path
            if default_exe and Path(default_exe).exists():
                return None
    else:
        from playwright.sync_api import sync_playwright

        with suppress(Exception), sync_playwright() as tmp_pw:
            default_exe = tmp_pw.chromium.executable_path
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


class AmbiguousLocatorError(LookupError):
    """定位器命中多个元素时抛出，携带精简候选列表（禁止静默 `.first` 误点）。"""

    def __init__(self, message: str, candidates: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.candidates: list[dict[str, Any]] = list(candidates or [])


class StaleSnapshotRefError(RuntimeError):
    """引用了过期 `snapshot_version` 或已切换标签/身份/页面前的编号时抛出。"""


def verify_business_effect(
    *,
    toast_seen: bool = False,
    api_status: int | None = None,
    api_biz_ok: bool | None = None,
    reload_verified: bool | None = None,
    db_verified: bool | None = None,
) -> tuple[str, str]:
    """区分操作后真实业务效果：`passed` / `failed` / `unverified`（仅提示或 HTTP 200 无回读不计通过）。"""
    if reload_verified is False:
        return "failed", "刷新回读未确认预期业务变更（可能提示成功但刷新丢失）"
    if db_verified is False:
        return "failed", "数据库回读校验失败，实际落库状态与预期不符"
    if api_biz_ok is False:
        return "failed", "接口响应携带业务错误码（业务拒绝）"
    if api_status is not None and api_status >= 400:
        return "failed", f"接口返回异常 HTTP 状态码 {api_status}"
    if reload_verified is True:
        return "passed", "刷新页面后已回读确认预期变更持久化"
    if db_verified is True:
        return "passed", "数据库回读已确认预期变更生效"
    if api_status is not None and 200 <= api_status < 300 and api_biz_ok is True:
        return "passed", f"接口返回 HTTP {api_status} 且响应体业务校验通过"
    if toast_seen or (api_status is not None and 200 <= api_status < 300):
        return "unverified", "仅观察到前端提示或 HTTP 200 状态码，尚未完成响应体业务校验或刷新/库表回读"
    return "unverified", "缺少接口响应或回读证据，无法确认业务效果"


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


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
    timings_ms: dict[str, float] = field(default_factory=dict)
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    video_clip: int | None = None
    video_offset_s: float | None = None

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
            "timings_ms": self.timings_ms,
            "ts": self.ts,
            "video_clip": self.video_clip,
            "video_offset_s": self.video_offset_s,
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
        include_a11y: bool = False,
        snapshot_mode: str = "delta",
        record_video: bool = False,
        record_trace: bool = True,
    ) -> None:
        self.project = project
        self.surface_code = surface_code
        self.screenshot_dir = screenshot_dir
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        self.max_steps = max_steps
        self.allow_destructive = allow_destructive
        self.persona = persona
        self.auto_responsive_probe = auto_responsive_probe
        self.include_a11y = bool(include_a11y)
        self.snapshot_mode = "full" if snapshot_mode == "full" else "delta"
        self.record_video = bool(record_video) and os.environ.get("AQA_DISABLE_VIDEO", "0") != "1"
        self.record_trace = bool(record_trace)
        self.artifacts_meta: dict[str, Any] = {
            "video_enabled": self.record_video,
            "video_disabled_by_env": os.environ.get("AQA_DISABLE_VIDEO", "0") == "1",
            "trace_enabled": self.record_trace,
            "videos": [],
            "traces": [],
            "save_errors": [],
            "expired": False,
        }
        self._traced_contexts: dict[int, tuple[str, int]] = {}
        self._trace_seq: int = 0
        # 标签索引在关闭后会复用。按 Playwright 录像对象分配会话内唯一编号。
        self._video_starts: dict[Any, tuple[int, float]] = {}
        self._recorded_video_paths: dict[Path, int] = {}
        self._snapshot_version: int = 0
        self._snapshot_meta: dict[str, Any] = {}
        self._prev_snapshot_state: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._inflight_short_reqs: set[int] = set()

        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._tabs: list[dict[str, Any]] = []
        self._active_tab_index: int = 0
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
        return is_host_allowed(url, self.project.environment.allowed_hosts, allow_inline_schemes=True)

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

        launch_args = ["--no-sandbox", "--disable-dev-shm-usage"] if (os.path.exists("/.dockerenv") or os.environ.get("AQA_SANDBOX") == "1") else []
        self._pw = sync_playwright().start()
        exe = _find_chromium_executable(self._pw)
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

    def _finalize_context_trace(self, ctx: Any) -> None:
        info = self._traced_contexts.pop(id(ctx), None)
        if info is None or not self.record_trace:
            return
        actor_label, seq = info
        safe_actor = re.sub(r"[^A-Za-z0-9_-]+", "_", actor_label or "anon").strip("_") or "anon"
        traces_dir = self.screenshot_dir / "traces"
        traces_dir.mkdir(parents=True, exist_ok=True)
        out_path = traces_dir / f"trace-{safe_actor}-{seq}.zip"
        try:
            ctx.tracing.stop(path=str(out_path))
            if out_path.is_file():
                rel = str(out_path.relative_to(self.screenshot_dir))
                self.artifacts_meta["traces"].append(
                    {
                        "name": out_path.name,
                        "rel_path": rel,
                        "actor": actor_label or "",
                        "status": "available",
                        "size_bytes": out_path.stat().st_size,
                        "sha256": _file_sha256(out_path),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            self.artifacts_meta["save_errors"].append(f"trace({out_path.name}): {type(exc).__name__}: {exc}")

    def _close_all_tabs_and_contexts(self) -> None:
        seen_ctxs: list[Any] = []
        videos: list[Any] = []
        for entry in list(self._tabs):
            pg = entry.get("page")
            if pg is not None:
                with suppress(Exception):
                    vid = getattr(pg, "video", None)
                    if vid is not None:
                        videos.append(vid)
                with suppress(Exception):
                    pg.close()
            ctx = entry.get("context")
            if ctx is not None and ctx not in seen_ctxs:
                seen_ctxs.append(ctx)
        if self._context is not None and self._context not in seen_ctxs:
            seen_ctxs.append(self._context)
        for ctx in seen_ctxs:
            self._finalize_context_trace(ctx)
        for ctx in seen_ctxs:
            with suppress(Exception):
                ctx.close()
        for vid in videos:
            self._register_video_path(vid)
        self._tabs.clear()
        self._active_tab_index = 0
        self._context = None
        self._page = None
        self._inflight_short_reqs.clear()

    def _create_browser_context(self, *, actor: str | None, surface_code: str) -> Any:
        base_url = self.project.environment.base_urls.get(surface_code) or next(
            iter(self.project.environment.base_urls.values())
        )
        self._uses_hash_routing = "/#/" in base_url
        clean_base = base_url.split("#", 1)[0].rstrip("/") or base_url
        is_h5 = "h5" in surface_code.lower()
        viewport = {"width": 390, "height": 844} if is_h5 else {"width": 1440, "height": 900}
        self._default_viewport = dict(viewport)
        ctx_kwargs: dict[str, Any] = {
            "base_url": clean_base,
            "viewport": viewport,
            "is_mobile": is_h5,
            "locale": "zh-CN",
            "ignore_https_errors": True,
        }
        if self.record_video:
            vid_dir = self.screenshot_dir / "videos"
            vid_dir.mkdir(parents=True, exist_ok=True)
            ctx_kwargs["record_video_dir"] = str(vid_dir)
            ctx_kwargs["record_video_size"] = dict(viewport)
        ctx = self._browser.new_context(**ctx_kwargs)
        if self.record_trace:
            try:
                tracing = getattr(ctx, "tracing", None)
                if tracing is not None:
                    tracing.start(screenshots=True, snapshots=True, sources=False)
                    self._trace_seq += 1
                    self._traced_contexts[id(ctx)] = (actor or "", self._trace_seq)
            except Exception as exc:  # noqa: BLE001
                self.artifacts_meta["save_errors"].append(f"trace_start: {type(exc).__name__}: {exc}")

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
                    self.project, actor, req.method, req.url, post_data
                )
                if not reason and os.environ.get("AQA_ALLOW_MANAGED_CRED_MUTATION") == "1":
                    reason = _detect_managed_account_mutation(
                        self.project, actor, req.method, req.url, post_data
                    )
                if reason:
                    route.fulfill(
                        status=403,
                        content_type="application/json",
                        body=json.dumps({"error": reason}, ensure_ascii=False),
                    )
                    return
            route.continue_()

        ctx.route("**/*", _on_route)
        return ctx

    def _register_video_path(self, video: Any) -> None:
        try:
            path = Path(video.path())
            self._recorded_video_paths[path] = self._video_starts[video][0]
        except Exception as exc:  # noqa: BLE001 - 录像缺失不能中断其他页面收尾。
            self.artifacts_meta["save_errors"].append(f"video_path: {exc}")

    def _attach_page_listeners(self, page: Any, *, tab_actor: str | None) -> None:
        if self.record_video and page.video is not None:
            self._video_starts[page.video] = (len(self._video_starts) + 1, time.monotonic())
        page.set_default_timeout(12000)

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

        page.on("dialog", _on_dialog)

        def _on_req(req: Any) -> None:
            with suppress(Exception):
                if getattr(req, "resource_type", "") in ("xhr", "fetch"):
                    hdrs = getattr(req, "headers", None) or {}
                    accept_hdr = str(hdrs.get("accept") or "").lower()
                    if "text/event-stream" not in accept_hdr:
                        self._inflight_short_reqs.add(id(req))

        def _on_req_done(req: Any) -> None:
            self._inflight_short_reqs.discard(id(req))

        with suppress(Exception):
            page.on("request", _on_req)
            page.on("requestfinished", _on_req_done)
            page.on("requestfailed", _on_req_done)

        def _on_http_entry(entry: dict[str, Any]) -> None:
            enriched = {
                **entry,
                "actor": tab_actor,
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

        if self._passive_observer is None:
            self._passive_observer = PassivePageObserver(actor=tab_actor, surface=self.surface_code)
        attach_passive_observers(
            page,
            host_allowed=self._host_allowed,
            actor=tab_actor,
            surface=self.surface_code,
            on_http_entry=_on_http_entry,
            observer=self._passive_observer,
        )

    def _open_context(self, *, actor: str | None, surface_code: str) -> None:
        self._close_all_tabs_and_contexts()
        self.surface_code = surface_code
        self._current_actor = actor

        prev_seen_keys = set(self._passive_observer.seen_anomaly_keys) if self._passive_observer is not None else set()
        prev_history = list(self._passive_observer.anomaly_history) if self._passive_observer is not None else []
        self._passive_observer = PassivePageObserver(actor=actor, surface=surface_code)
        self._passive_observer.seen_anomaly_keys.update(prev_seen_keys)
        self._passive_observer.anomaly_history.extend(prev_history)

        self._context = self._create_browser_context(actor=actor, surface_code=surface_code)
        self._page = self._context.new_page()
        self._attach_page_listeners(self._page, tab_actor=actor)
        self._tabs = [
            {
                "page": self._page,
                "context": self._context,
                "owns_context": False,
                "actor": actor,
            }
        ]
        self._active_tab_index = 0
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
        sentinel_text = format_sentinel_block(cur_url, anomalies, include_a11y=self.include_a11y)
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

    def wait_for_condition(
        self,
        *,
        selector: str | None = None,
        text: str | None = None,
        url_contains: str | None = None,
        timeout_ms: int = 8000,
        poll_ms: int = 120,
    ) -> dict[str, Any]:
        """按显式条件轮询等待，超时返回结构化判断依据（而非静默忽略）。"""
        assert self._page is not None
        t0 = time.monotonic()
        cap_s = max(0.05, float(timeout_ms) / 1000.0)
        step_ms = max(20, min(int(poll_ms or 120), 500))
        while True:
            ok = True
            unmet: list[str] = []
            cur_url = str(getattr(self._page, "url", "") or "")
            if url_contains and url_contains not in cur_url:
                ok = False
                unmet.append(f"url 不包含 {url_contains!r}")
            if selector:
                try:
                    if not self._page.locator(selector).first.is_visible(timeout=80):
                        ok = False
                        unmet.append(f"选择器不可见 {selector!r}")
                except Exception:  # noqa: BLE001
                    ok = False
                    unmet.append(f"选择器未出现 {selector!r}")
            if text:
                try:
                    if self._page.get_by_text(text, exact=False).count() == 0:
                        ok = False
                        unmet.append(f"页面未出现文本 {text!r}")
                except Exception:  # noqa: BLE001
                    ok = False
                    unmet.append(f"文本查询失败 {text!r}")
            elapsed = round((time.monotonic() - t0) * 1000.0, 1)
            if ok:
                return {"ok": True, "timed_out": False, "elapsed_ms": elapsed, "url": cur_url}
            if (time.monotonic() - t0) >= cap_s:
                return {
                    "ok": False,
                    "timed_out": True,
                    "elapsed_ms": elapsed,
                    "reason": "；".join(unmet) or "等待条件超时",
                    "last_url": cur_url,
                    "pending_requests": len(self._inflight_short_reqs),
                }
            self._page.wait_for_timeout(step_ms)

    def _wait_after_action(
        self,
        action: str,
        *,
        wait_url: str | None = None,
        wait_selector: str | None = None,
        wait_text: str | None = None,
        wait_timeout_ms: int = 8000,
    ) -> dict[str, Any]:
        """按动作类型执行确定性短等待，彻底移除无条件的 3.5s networkidle 阻塞。"""
        assert self._page is not None
        t0 = time.monotonic()
        if wait_url or wait_selector or wait_text:
            cond = self.wait_for_condition(
                selector=wait_selector,
                text=wait_text,
                url_contains=wait_url,
                timeout_ms=wait_timeout_ms,
            )
            return cond

        if action in ("fill", "hover", "press", "scroll"):
            with suppress(Exception):
                self._page.wait_for_timeout(30)
        elif action in ("click", "click_xy", "select_option", "upload_file"):
            with suppress(Exception):
                self._page.wait_for_load_state("domcontentloaded", timeout=3000)
            with suppress(Exception):
                self._page.wait_for_timeout(60)
            # 仅在存在非 SSE 短 XHR/Fetch 时做有界短等（最多 300ms），绝不因长连接卡死
            deadline = time.monotonic() + 0.30
            while self._inflight_short_reqs and time.monotonic() < deadline:
                with suppress(Exception):
                    self._page.wait_for_timeout(30)
        elif action in ("goto", "reload", "back"):
            with suppress(Exception):
                self._page.wait_for_load_state("domcontentloaded", timeout=5000)
            with suppress(Exception):
                self._page.wait_for_timeout(40)
        else:
            with suppress(Exception):
                self._page.wait_for_load_state("domcontentloaded", timeout=3000)
        return {"ok": True, "timed_out": False, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)}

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
        force_full: bool = False,
        skip_wait: bool = False,
        wait_url: str | None = None,
        wait_selector: str | None = None,
        wait_text: str | None = None,
        action_timings_ms: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        assert self._page is not None
        snap_t0 = time.monotonic()
        wait_t0 = time.monotonic()
        if not skip_wait:
            self._wait_after_action(
                action,
                wait_url=wait_url,
                wait_selector=wait_selector,
                wait_text=wait_text,
            )
        wait_ms = round((time.monotonic() - wait_t0) * 1000.0, 1)

        is_h5 = "h5" in self.surface_code.lower()
        pre_url = str(getattr(self._page, "url", "") or "")
        pre_norm_route = normalize_ui_route(pre_url)
        auto_resp_anomalies: list[dict[str, Any]] = []
        if (
            self.auto_responsive_probe
            and not is_h5
            and action not in ("check_responsive_layout", "switch_tab", "close_tab")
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

        raw_dom_anomalies = collect_dom_anomalies(self._page, is_h5=is_h5, include_a11y=True)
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
        surfaced_sentinel = list(combined_sentinel if force_surface_anomalies else fresh_sentinel)
        surfaced_sentinel.sort(key=lambda a: 0 if classify_anomaly_tier(a) == "functional" else 1)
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

        sentinel_block = format_sentinel_block(url, surfaced_sentinel, include_a11y=self.include_a11y)
        control_count = self._count_actionable_page_controls(self._last_elements)
        coach_block = self._update_action_coaching(
            action=action,
            norm_route=norm_route,
            step_no=step_no,
            control_count=control_count,
        )
        effective_note = "\n".join(part for part in (note, sentinel_block, coach_block) if part)

        self._snapshot_version += 1
        snap_ver = self._snapshot_version
        self._snapshot_meta = {
            "version": snap_ver,
            "url": url,
            "norm_route": norm_route,
            "active_tab": self._active_tab_index,
            "actor": self._current_actor,
        }

        timings = dict(action_timings_ms or {})
        timings.setdefault("locate", 0.0)
        timings.setdefault("action", 0.0)
        timings["wait"] = round(float(timings.get("wait", 0.0)) + wait_ms, 1)
        snap_ms = round((time.monotonic() - snap_t0) * 1000.0 - wait_ms, 1)
        timings["snapshot"] = max(0.0, snap_ms)
        timings["total"] = round(
            float(timings["locate"]) + float(timings["action"]) + float(timings["wait"]) + float(timings["snapshot"]),
            1,
        )

        # 从页面创建算起，扣除定位和操作耗时。浏览器实际首帧稍有偏差，回放时预留提前量。
        clip, offset_s = None, None
        if self.record_video and self._page.video in self._video_starts:
            clip, started_at = self._video_starts[self._page.video]
            action_s = (timings["locate"] + timings["action"]) / 1000
            offset_s = round(max(0.0, snap_t0 - started_at - action_s), 2)
        ev = StepEvent(
            video_clip=clip,
            video_offset_s=offset_s,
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
            timings_ms=timings,
        )
        self.steps.append(ev)

        offset = max(0, int(element_offset or 0))
        limit = max(1, min(int(element_limit or 400), 600))

        def _fmt_elem(e: dict[str, Any]) -> str:
            label = e.get("text") or e.get("placeholder") or e.get("aria_label") or e.get("href") or ""
            if not label and e.get("tag") in ("canvas", "svg") and isinstance(e.get("rect"), dict):
                rect = e["rect"]
                cx = int(rect.get("x", 0)) + int(rect.get("w", 0)) // 2
                cy = int(rect.get("y", 0)) + int(rect.get("h", 0)) // 2
                label = f"center=({cx},{cy})"
            extra = f" type={e['type']}" if e.get("type") else ""
            modal_tag = "[modal] " if e.get("in_modal") else ""
            dis = " [disabled]" if e.get("disabled") else ""
            return f"[{e['idx']}] {modal_tag}<{e['tag']}{extra}> {label}{dis}"

        # 把控件身份与可变状态分开比较。输入值或勾选状态变化应显示为更新，避免误判成删除再新增。
        def _elem_key(e: dict[str, Any]) -> tuple[Any, ...]:
            return (
                str(e.get("tag") or ""),
                str(e.get("role") or ""),
                str(e.get("type") or ""),
                str(e.get("text") or "")[:80],
                str(e.get("placeholder") or "")[:80],
                str(e.get("aria_label") or "")[:80],
                str(e.get("name") or "")[:60],
                str(e.get("id") or "")[:60],
                bool(e.get("in_modal")),
            )

        def _elem_val(e: dict[str, Any]) -> tuple[Any, ...]:
            return (bool(e.get("disabled")), str(e.get("value") or "")[:120], bool(e.get("checked")))

        sliced_elems = self._last_elements[offset : offset + limit]
        elem_lines = [_fmt_elem(e) for e in sliced_elems]
        cur_body_excerpt = data.get("bodyText", "")[:4500]
        # 同一路由在不同标签页或账号下可能有不同内容，增量快照只能与各自上一次观测比较。
        state_key = (self._active_tab_index, norm_route, self._current_actor or "")
        prev_state = self._prev_snapshot_state.get(state_key)
        cur_sig_map: dict[tuple[Any, ...], tuple[tuple[Any, ...], str, dict[str, Any]]] = {}
        for e, ln in zip(sliced_elems, elem_lines, strict=False):
            ek = _elem_key(e)
            if ek in cur_sig_map:
                ek = (*ek, int(e.get("idx") or 0))
            cur_sig_map[ek] = (_elem_val(e), ln, e)

        full_trigger_actions = {
            "start",
            "goto",
            "reload",
            "back",
            "switch_tab",
            "switch_actor",
            "open_second_tab",
            "close_tab",
        }
        want_full = (
            bool(force_full)
            or self.snapshot_mode == "full"
            or action in full_trigger_actions
            or prev_state is None
            or bool(scope_selector)
            or offset > 0
        )
        added_lines: list[str] = []
        removed_lines: list[str] = []
        changed_lines: list[str] = []
        modal_lines: list[str] = [ln for e, ln in zip(sliced_elems, elem_lines, strict=False) if e.get("in_modal")]
        base_ver: int | None = None
        if not want_full and prev_state is not None:
            prev_map: dict[tuple[Any, ...], tuple[tuple[Any, ...], str]] = prev_state["elements"]
            base_ver = int(prev_state["version"])
            for ek, (ev_val, ln, _e) in cur_sig_map.items():
                if ek not in prev_map:
                    added_lines.append(ln)
                elif prev_map[ek][0] != ev_val:
                    changed_lines.append(ln)
            for ek, (_ev_val, ln) in prev_map.items():
                if ek not in cur_sig_map:
                    removed_lines.append(ln)
            denom = max(1, len(prev_map), len(cur_sig_map))
            change_ratio = (len(added_lines) + len(removed_lines) + len(changed_lines)) / denom
            if change_ratio > 0.6:
                want_full = True

        self._prev_snapshot_state[state_key] = {
            "version": snap_ver,
            "elements": {ek: (ev_val, ln) for ek, (ev_val, ln, _e) in cur_sig_map.items()},
            "body_excerpt": cur_body_excerpt,
            "aria_snapshot": aria_excerpt,
        }

        out: dict[str, Any] = {
            "step": step_no,
            "snapshot_version": snap_ver,
            "snapshot_mode": "full" if want_full else "delta",
            "timings_ms": timings,
            "remaining_steps": max(0, self.max_steps - step_no),
            "actor": self._current_actor,
            "tab_actor": self._current_actor,
            "active_tab": self._active_tab_index,
            "total_tabs": max(1, len(self._tabs)),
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

        sent_elems = elem_lines
        sent_aria = aria_excerpt
        sent_body = cur_body_excerpt
        if not want_full and prev_state is not None:
            delta_combined = list(dict.fromkeys([*modal_lines, *added_lines, *changed_lines]))
            sent_elems = delta_combined
            aria_unchanged = prev_state.get("aria_snapshot") == aria_excerpt
            body_unchanged = prev_state.get("body_excerpt") == cur_body_excerpt
            sent_aria = "" if aria_unchanged else aria_excerpt
            sent_body = "" if body_unchanged else cur_body_excerpt
            full_chars = len("\n".join(elem_lines)) + len(aria_excerpt) + len(cur_body_excerpt)
            sent_chars = len("\n".join(sent_elems)) + len(sent_aria) + len(sent_body)
            out["base_snapshot_version"] = base_ver
            out["added_elements"] = added_lines
            out["removed_elements"] = removed_lines
            out["changed_elements"] = changed_lines
            out["modal_elements"] = modal_lines
            out["aria_snapshot_unchanged"] = aria_unchanged
            out["body_excerpt_unchanged"] = body_unchanged
            out["delta_stats"] = {
                "full_chars": full_chars,
                "sent_chars": sent_chars,
                "saved_pct": round(((full_chars - sent_chars) / full_chars) * 100.0, 1) if full_chars > 0 else 0.0,
            }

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
                "interactive_elements": sent_elems,
                "aria_snapshot": sent_aria,
                "body_excerpt": sent_body,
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

    def _inspect_locator_candidates(self, loc: Any, *, limit: int = 10) -> list[dict[str, Any]]:
        """提取最多 10 条候选元素的精简信息（所属行、容器、可见性），供歧义消歧。"""
        candidates: list[dict[str, Any]] = []
        cnt = 0
        with suppress(Exception):
            cnt = int(loc.count())
        for i in range(min(cnt, limit)):
            item = loc.nth(i)
            info: dict[str, Any] = {"index": i}
            with suppress(Exception):
                meta = item.evaluate(
                    """el => {
                        const txt = (el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').replace(/\\s+/g, ' ').trim();
                        const row = el.closest ? el.closest('tr, [role="row"], .el-table__row, .ant-table-row, li') : null;
                        const rowTxt = row ? (row.innerText || row.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 120) : '';
                        const inModal = Boolean(el.closest && el.closest('[role="dialog"], .el-dialog, .ant-modal, [aria-modal="true"]'));
                        const st = window.getComputedStyle(el);
                        const r = el.getBoundingClientRect();
                        const visible = Boolean(st && st.display !== 'none' && st.visibility !== 'hidden' && r.width > 0 && r.height > 0);
                        return {
                            tag: (el.tagName || '').toLowerCase(),
                            role: el.getAttribute ? (el.getAttribute('role') || '') : '',
                            text: txt.slice(0, 80),
                            row_text: rowTxt,
                            in_modal: inModal,
                            visible,
                        };
                    }"""
                )
                if isinstance(meta, dict):
                    info.update(meta)
            candidates.append(info)
        return candidates

    def _resolve_locator(
        self,
        target: str = "",
        *,
        scope: str | None = None,
        row_key: str | None = None,
        role: str | None = None,
        name: str | None = None,
        label: str | None = None,
        test_id: str | None = None,
        frame: str | None = None,
        exact: bool = False,
        snapshot_version: int | None = None,
        strict: bool = True,
    ) -> tuple[Any, str]:
        assert self._page is not None
        raw = str(target or "").strip()
        if snapshot_version is not None and int(snapshot_version) != self._snapshot_version:
            raise StaleSnapshotRefError(
                f"快照引用已过期：请求 snapshot_version={snapshot_version}，当前为 {self._snapshot_version}，请先重新获取快照"
            )

        m_idx = re.match(r"^\[?(\d+)\]?$", raw) if raw else None
        if m_idx and self._snapshot_meta:
            cur_url = str(getattr(self._page, "url", "") or "")
            if (
                self._snapshot_meta.get("active_tab") != self._active_tab_index
                or self._snapshot_meta.get("actor") != self._current_actor
                or (self._snapshot_meta.get("url") and cur_url and self._snapshot_meta.get("url") != cur_url)
            ):
                raise StaleSnapshotRefError(
                    f"快照编号 {raw} 已因切换标签/身份或页面跳转失效（当前版本 {self._snapshot_version}），请先重新获取快照"
                )

        root: Any = self._page.frame_locator(frame) if frame else self._page
        if scope:
            s_clean = scope.strip()
            if s_clean.lower() == "modal":
                modal_loc = root.locator('[role="dialog"], .el-dialog, .ant-modal, [aria-modal="true"]')
                if modal_loc.count() == 0:
                    raise LookupError("当前页面未找到可见弹窗容器（scope='modal'）")
                root = modal_loc.last
            else:
                root = root.locator(s_clean)

        if row_key:
            rk = str(row_key).strip()
            row_loc = root.locator('tr, [role="row"], .el-table__row, .ant-table-row, li').filter(has_text=rk)
            rc = int(row_loc.count())
            if rc == 0:
                raise LookupError(f"未找到包含 row_key={rk!r} 的表格行/列表项，请刷新快照确认")
            if rc > 1 and strict:
                cands = self._inspect_locator_candidates(row_loc, limit=10)
                raise AmbiguousLocatorError(
                    f"row_key={rk!r} 命中 {rc} 行，请提供更精确的 row_key 或 scope",
                    candidates=cands,
                )
            root = row_loc.first

        desc = raw or name or label or test_id or role or ""
        if test_id:
            loc = root.get_by_test_id(test_id)
            desc = f"test_id={test_id}"
        elif role:
            loc = root.get_by_role(role, name=name, exact=exact) if name is not None else root.get_by_role(role)
            desc = f"role={role}" + (f" name={name}" if name else "")
        elif label:
            loc = root.get_by_label(label, exact=exact)
            desc = f"label={label}"
        elif m_idx:
            idx = int(m_idx.group(1))
            found_label = ""
            for e in self._last_elements:
                if e.get("idx") == idx:
                    found_label = e.get("text") or e.get("placeholder") or ""
                    break
            loc = root.locator(f'[data-aqa-idx="{idx}"]')
            desc = found_label or raw
        elif raw.startswith(("css=", "xpath=", "#", ".", "[")):
            loc = root.locator(raw.removeprefix("css="))
        elif raw:
            loc = root.get_by_text(raw, exact=exact)
        else:
            raise ValueError("必须提供 target、role、label 或 test_id 中的至少一项定位条件")

        if not strict:
            return loc.first, desc

        cnt = int(loc.count())
        if cnt == 0:
            raise LookupError(f"未找到目标元素（{desc}），请刷新快照后重试或补充 scope/row_key")
        if cnt > 1:
            cands = self._inspect_locator_candidates(loc, limit=10)
            raise AmbiguousLocatorError(
                f"定位目标（{desc}）命中 {cnt} 个候选元素，已禁止静默点击首个元素；请补充 row_key/scope/role/name/test_id 或快照编号消歧",
                candidates=cands,
            )
        return loc.first, desc

    def _check_dangerous_click(self, loc: Any, label: str) -> str:
        text_for_guard = label
        with suppress(Exception):
            inner = loc.inner_text(timeout=1500).strip()
            if inner:
                text_for_guard = f"{label} {inner}"
        if not self.allow_destructive and DANGEROUS_CLICK_RE.search(text_for_guard):
            raise PermissionError(
                f"安全护栏已拦截高危破坏性按钮「{text_for_guard.strip()[:40]}」（如需点击请在探索配置中显式放开）"
            )
        return text_for_guard

    def click(
        self,
        target: str = "",
        *,
        scope: str | None = None,
        row_key: str | None = None,
        role: str | None = None,
        name: str | None = None,
        label: str | None = None,
        test_id: str | None = None,
        exact: bool = False,
        snapshot_version: int | None = None,
        wait_response_url: str | None = None,
        wait_selector: str | None = None,
        wait_url: str | None = None,
        wait_text: str | None = None,
    ) -> dict[str, Any]:
        self._check_budget()
        assert self._page is not None
        t_loc = time.monotonic()
        loc, desc = self._resolve_locator(
            target,
            scope=scope,
            row_key=row_key,
            role=role,
            name=name,
            label=label,
            test_id=test_id,
            exact=exact,
            snapshot_version=snapshot_version,
        )
        locate_ms = round((time.monotonic() - t_loc) * 1000.0, 1)
        text_for_guard = self._check_dangerous_click(loc, desc)
        t_act = time.monotonic()
        if wait_response_url:
            with self._page.expect_response(lambda r: wait_response_url in r.url, timeout=10000):
                loc.click(timeout=8000)
        else:
            loc.click(timeout=8000)
        action_ms = round((time.monotonic() - t_act) * 1000.0, 1)
        return self.snapshot(
            action="click",
            target=f"{target or desc} ({text_for_guard.strip()[:30]})",
            wait_selector=wait_selector,
            wait_url=wait_url,
            wait_text=wait_text,
            action_timings_ms={"locate": locate_ms, "action": action_ms},
        )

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

    def fill(
        self,
        target: str = "",
        value: str = "",
        *,
        scope: str | None = None,
        row_key: str | None = None,
        role: str | None = None,
        name: str | None = None,
        label: str | None = None,
        test_id: str | None = None,
        exact: bool = False,
        snapshot_version: int | None = None,
    ) -> dict[str, Any]:
        self._check_budget()
        t_loc = time.monotonic()
        loc, desc = self._resolve_locator(
            target,
            scope=scope,
            row_key=row_key,
            role=role,
            name=name,
            label=label,
            test_id=test_id,
            exact=exact,
            snapshot_version=snapshot_version,
        )
        locate_ms = round((time.monotonic() - t_loc) * 1000.0, 1)
        t_act = time.monotonic()
        loc.fill(value, timeout=8000)
        action_ms = round((time.monotonic() - t_act) * 1000.0, 1)
        return self.snapshot(
            action="fill",
            target=f"{desc}={value[:30]}",
            action_timings_ms={"locate": locate_ms, "action": action_ms},
        )

    def select_option(
        self,
        target: str = "",
        value: str = "",
        *,
        scope: str | None = None,
        row_key: str | None = None,
        role: str | None = None,
        name: str | None = None,
        label: str | None = None,
        test_id: str | None = None,
        exact: bool = False,
        snapshot_version: int | None = None,
    ) -> dict[str, Any]:
        """选择下拉框选项：兼容原生 <select> 以及 Element Plus / Ant Design / 通用下拉组件。"""
        self._check_budget()
        assert self._page is not None
        t_loc = time.monotonic()
        loc, desc = self._resolve_locator(
            target,
            scope=scope,
            row_key=row_key,
            role=role,
            name=name,
            label=label,
            test_id=test_id,
            exact=exact,
            snapshot_version=snapshot_version,
        )
        locate_ms = round((time.monotonic() - t_loc) * 1000.0, 1)
        t_act = time.monotonic()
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
            self._page.wait_for_timeout(150)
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
        action_ms = round((time.monotonic() - t_act) * 1000.0, 1)
        return self.snapshot(
            action="select_option",
            target=f"{desc}={value[:40]}",
            action_timings_ms={"locate": locate_ms, "action": action_ms},
        )

    def hover(
        self,
        target: str = "",
        *,
        scope: str | None = None,
        row_key: str | None = None,
        role: str | None = None,
        name: str | None = None,
        label: str | None = None,
        test_id: str | None = None,
        exact: bool = False,
        snapshot_version: int | None = None,
    ) -> dict[str, Any]:
        """悬停指定元素以触发下拉菜单、Tooltip 或隐藏操作按钮。"""
        self._check_budget()
        t_loc = time.monotonic()
        loc, desc = self._resolve_locator(
            target,
            scope=scope,
            row_key=row_key,
            role=role,
            name=name,
            label=label,
            test_id=test_id,
            exact=exact,
            snapshot_version=snapshot_version,
        )
        locate_ms = round((time.monotonic() - t_loc) * 1000.0, 1)
        t_act = time.monotonic()
        loc.hover(timeout=8000)
        action_ms = round((time.monotonic() - t_act) * 1000.0, 1)
        return self.snapshot(
            action="hover",
            target=f"{target or desc} ({desc[:30]})",
            action_timings_ms={"locate": locate_ms, "action": action_ms},
        )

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

    def open_second_tab(self, path: str = "", actor: str = "") -> dict[str, Any]:
        """打开第二个（或第三个，上限 3 个）浏览器标签页用于陈旧状态并发测试：
        - 若未指定 `actor` 或与当前/主标签页相同：在当前 `BrowserContext` 新建 `Page`（共享 Cookie 与登录态）；
        - 若指定了不同于主标签页的 `actor`：创建独立隔离 `BrowserContext` 并以该 `actor` 登录。
        """
        self._check_budget()
        assert self._browser is not None and self._context is not None and self._page is not None
        if not self._tabs:
            self._tabs = [
                {
                    "page": self._page,
                    "context": self._context,
                    "owns_context": False,
                    "actor": self._current_actor,
                }
            ]
            self._active_tab_index = 0
        if len(self._tabs) >= 3:
            raise RuntimeError("最多同时支持打开 3 个标签页（Tab 0..2），请先调用 close_tab 关闭辅助标签页或使用 switch_tab 切换")

        req_actor = (actor or "").strip() or None
        primary_actor = self._tabs[0].get("actor")
        cur_actor = self._current_actor
        base_url = self.project.environment.base_urls.get(self.surface_code) or next(
            iter(self.project.environment.base_urls.values()), "/"
        )

        # 未指定账号时跟随当前页，即使当前页是辅助标签。显式指定主账号时才切回主上下文复用登录态。
        if req_actor is None or req_actor == cur_actor:
            target_ctx = self._tabs[self._active_tab_index]["context"]
            effective_actor = cur_actor
            owns_context = False
            new_page = target_ctx.new_page()
            self._attach_page_listeners(new_page, tab_actor=effective_actor)
        elif req_actor == primary_actor:
            target_ctx = self._tabs[0]["context"]
            effective_actor = primary_actor
            owns_context = False
            new_page = target_ctx.new_page()
            self._attach_page_listeners(new_page, tab_actor=effective_actor)
        else:
            target_ctx = self._create_browser_context(actor=req_actor, surface_code=self.surface_code)
            effective_actor = req_actor
            owns_context = True
            try:
                new_page = target_ctx.new_page()
                self._attach_page_listeners(new_page, tab_actor=effective_actor)
                with _acquire_actor_lock(self.project.id, req_actor):
                    self._auth.ui_login(new_page, req_actor, base=self.surface_code)
            except Exception:
                with suppress(Exception):
                    target_ctx.close()
                raise

        idx = len(self._tabs)
        self._tabs.append(
            {
                "page": new_page,
                "context": target_ctx,
                "owns_context": owns_context,
                "actor": effective_actor,
            }
        )
        self._active_tab_index = idx
        self._page = new_page
        self._current_actor = effective_actor

        clean_path = (path or "").strip()
        if clean_path:
            self.goto(clean_path, record_step=False)
        else:
            cur_new_url = str(getattr(new_page, "url", "") or "")
            if not cur_new_url.startswith(("http://", "https://")):
                self.goto(base_url, record_step=False)

        snap = self.snapshot(
            action="open_second_tab",
            target=f"tab:{idx}:{effective_actor or 'anonymous'}:{clean_path or '/'}",
        )
        snap["active_tab"] = idx
        snap["total_tabs"] = len(self._tabs)
        snap["tab_actor"] = effective_actor
        return snap

    def switch_tab(self, tab_index: int) -> dict[str, Any]:
        """切换到指定索引的标签页（绝不自动刷新页面，完整保留 Tab 0 上的未保存表单草稿、打开弹窗与陈旧 DOM 状态）。"""
        self._check_budget()
        if not self._tabs and self._page is not None:
            self._tabs = [
                {
                    "page": self._page,
                    "context": self._context,
                    "owns_context": False,
                    "actor": self._current_actor,
                }
            ]
        idx = int(tab_index)
        if idx < 0 or idx >= len(self._tabs):
            raise IndexError(f"无效的 tab_index={idx}，当前共有 {len(self._tabs)} 个标签页（有效索引 0..{len(self._tabs) - 1}）")
        entry = self._tabs[idx]
        self._active_tab_index = idx
        self._page = entry["page"]
        self._current_actor = entry.get("actor")
        with suppress(Exception):
            self._page.bring_to_front()
        snap = self.snapshot(action="switch_tab", target=f"tab:{idx}")
        snap["active_tab"] = idx
        snap["total_tabs"] = len(self._tabs)
        snap["tab_actor"] = self._current_actor
        return snap

    def close_tab(self, tab_index: int = -1) -> dict[str, Any]:
        """关闭非零辅助标签页（绝不关闭主标签页 Tab 0），并自动切回主标签页 Tab 0。"""
        self._check_budget()
        if not self._tabs and self._page is not None:
            self._tabs = [
                {
                    "page": self._page,
                    "context": self._context,
                    "owns_context": False,
                    "actor": self._current_actor,
                }
            ]
        raw_idx = int(tab_index)
        if raw_idx == 0 or len(self._tabs) <= 1:
            # Never close primary tab 0; switch back to tab 0 cleanly
            self._active_tab_index = 0
            if self._tabs:
                self._page = self._tabs[0]["page"]
                self._current_actor = self._tabs[0].get("actor")
                with suppress(Exception):
                    self._page.bring_to_front()
            snap = self.snapshot(action="close_tab", target="tab:0 (primary_tab_protected)")
            snap["active_tab"] = 0
            snap["total_tabs"] = max(1, len(self._tabs))
            snap["tab_actor"] = self._current_actor
            return snap

        if raw_idx < 0:
            target_idx = self._active_tab_index if self._active_tab_index > 0 else (len(self._tabs) - 1)
        else:
            if raw_idx >= len(self._tabs):
                raise IndexError(
                    f"无效的 tab_index={raw_idx}，当前共有 {len(self._tabs)} 个标签页（可关闭副标签索引 1..{len(self._tabs) - 1}）"
                )
            target_idx = raw_idx

        removed = self._tabs.pop(target_idx)
        # 提前关闭的副标签不会出现在最终的 _tabs 中，单独登记它的录像。
        page = removed["page"]
        video = getattr(page, "video", None)
        with suppress(Exception):
            page.close()
        removed_ctx = removed.get("context")
        if removed.get("owns_context") and removed_ctx is not None:
            still_used = any(t.get("context") is removed_ctx for t in self._tabs)
            if not still_used:
                self._finalize_context_trace(removed_ctx)
                with suppress(Exception):
                    removed_ctx.close()
        if video is not None:
            self._register_video_path(video)

        self._active_tab_index = 0
        self._page = self._tabs[0]["page"]
        self._current_actor = self._tabs[0].get("actor")
        with suppress(Exception):
            self._page.bring_to_front()
        snap = self.snapshot(action="close_tab", target=f"closed_tab:{target_idx}->tab:0")
        snap["active_tab"] = 0
        snap["total_tabs"] = len(self._tabs)
        snap["tab_actor"] = self._current_actor
        return snap

    def run_steps(
        self,
        steps: list[dict[str, Any]],
        *,
        stop_on_error: bool = True,
        flow_id: str = "",
        snapshot_version: int | None = None,
        fixtures: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """按白名单批量执行浏览器步骤（上限 25 步），遇异常/歧义/业务错误/断言失败立即停止且绝不重试写操作。"""
        assert self._page is not None
        if not isinstance(steps, list) or not steps:
            raise ValueError("steps 必须是非空列表")
        if len(steps) > 25:
            raise ValueError(f"单次批量执行最多支持 25 步，当前传入 {len(steps)} 步")

        allowed_actions = {
            "click",
            "fill",
            "select_option",
            "hover",
            "press",
            "goto",
            "wait_for",
            "assert_visible",
            "assert_text",
            "assert_api",
            "reload_and_check",
        }
        if snapshot_version is not None and int(snapshot_version) != self._snapshot_version:
            raise StaleSnapshotRefError(
                f"批量执行快照引用已过期：请求 snapshot_version={snapshot_version}，当前为 {self._snapshot_version}"
            )

        def _resolve_value(step: dict[str, Any]) -> str:
            vref = str(step.get("value_ref") or "").strip()
            if vref:
                if not isinstance(fixtures, dict):
                    raise KeyError(f"未提供 fixtures，无法解析 value_ref={vref!r}")
                cur: Any = fixtures
                for part in vref.split("."):
                    if isinstance(cur, dict) and part in cur:
                        cur = cur[part]
                    else:
                        raise KeyError(f"fixtures 中缺少路径 {vref!r}")
                return str(cur)
            return str(step.get("value") if step.get("value") is not None else "")

        def _get_json_path(obj: Any, path: str) -> Any:
            cur = obj
            for part in path.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                    cur = cur[int(part)]
                else:
                    return None
            return cur

        def _loc_kwargs(step: dict[str, Any]) -> dict[str, Any]:
            return {
                "scope": step.get("scope"),
                "row_key": step.get("row_key"),
                "role": step.get("role"),
                "name": step.get("name"),
                "label": step.get("label"),
                "test_id": step.get("test_id"),
                "frame": step.get("frame"),
                "exact": bool(step.get("exact", False)),
            }

        results: list[dict[str, Any]] = []
        captured_responses: list[dict[str, Any]] = []
        last_confirmed: dict[str, Any] = {"url": str(self._page.url or ""), "snapshot_version": self._snapshot_version}
        stopped_at: int | None = None
        stop_reason = ""
        error_code = ""
        stop_candidates: list[dict[str, Any]] = []
        net_cursor = len(self.network_logs)

        for idx, raw_step in enumerate(steps):
            self._check_budget()
            if not isinstance(raw_step, dict):
                stopped_at, stop_reason, error_code = idx, "步骤必须是对象", "INVALID_STEP"
                break
            act = str(raw_step.get("action") or "").strip()
            if act not in allowed_actions:
                stopped_at, stop_reason, error_code = idx, f"不支持的批量动作：{act}", "DISALLOWED_ACTION"
                break
            step_t0 = time.monotonic()
            dlg_before = len(self._pending_dialogs)
            net_before = len(self.network_logs)
            step_res: dict[str, Any] = {"index": idx, "action": act, "status": "passed"}
            try:
                target = str(raw_step.get("target") or raw_step.get("selector") or "")
                lk = _loc_kwargs(raw_step)
                if act == "goto":
                    resolved = self._normalize_goto_target(str(raw_step.get("path") or raw_step.get("url") or target))
                    if resolved.startswith(("http://", "https://")) and not self._host_allowed(resolved):
                        raise PermissionError(f"出口白名单禁止访问外部地址：{resolved}")
                    self._page.goto(resolved, wait_until="domcontentloaded", timeout=15000)
                elif act == "fill":
                    loc, _ = self._resolve_locator(target, **lk)
                    loc.fill(_resolve_value(raw_step), timeout=8000)
                    self._wait_after_action("fill")
                elif act == "hover":
                    loc, _ = self._resolve_locator(target, **lk)
                    loc.hover(timeout=8000)
                    self._wait_after_action("hover")
                elif act == "press":
                    self._page.keyboard.press(str(raw_step.get("key") or raw_step.get("value") or target))
                    self._wait_after_action("press")
                elif act == "select_option":
                    val = _resolve_value(raw_step)
                    loc, _ = self._resolve_locator(target, **lk)
                    tag = str(loc.evaluate("el => el.tagName.toLowerCase()") or "")
                    if tag == "select":
                        try:
                            loc.select_option(label=val, timeout=5000)
                        except Exception:  # noqa: BLE001
                            loc.select_option(value=val, timeout=5000)
                    else:
                        loc.click(timeout=6000)
                        self._page.wait_for_timeout(120)
                        self._page.get_by_text(val, exact=False).last.click(timeout=5000)
                    self._wait_after_action("select_option")
                elif act == "click":
                    loc, desc = self._resolve_locator(target, **lk)
                    self._check_dangerous_click(loc, desc)
                    w_url = str(raw_step.get("wait_response_url") or "").strip()
                    if w_url:
                        with self._page.expect_response(lambda r, pat=w_url: pat in r.url, timeout=int(raw_step.get("timeout_ms") or 10000)) as ri:
                            loc.click(timeout=8000)
                        resp = ri.value
                        body_obj: Any = None
                        with suppress(Exception):
                            body_obj = resp.json()
                        if body_obj is None:
                            with suppress(Exception):
                                body_obj = resp.text()[:2000]
                        rec = {
                            "url": resp.url,
                            "method": resp.request.method,
                            "status": resp.status,
                            "body": body_obj,
                            "business_error": extract_business_error(body_obj) if isinstance(body_obj, dict) else None,
                        }
                        captured_responses.append(rec)
                        step_res["response"] = {"url": rec["url"], "status": rec["status"], "business_error": rec["business_error"]}
                    else:
                        loc.click(timeout=8000)
                    self._wait_after_action(
                        "click",
                        wait_url=raw_step.get("wait_url"),
                        wait_selector=raw_step.get("wait_selector"),
                        wait_text=raw_step.get("wait_text"),
                        wait_timeout_ms=int(raw_step.get("timeout_ms") or 8000),
                    )
                elif act == "wait_for":
                    cond = self.wait_for_condition(
                        selector=raw_step.get("selector") or (target if target.startswith(("#", ".", "[")) else None),
                        text=raw_step.get("text"),
                        url_contains=raw_step.get("url_contains"),
                        timeout_ms=int(raw_step.get("timeout_ms") or 8000),
                    )
                    step_res["wait_result"] = cond
                    if not cond.get("ok"):
                        raise TimeoutError(str(cond.get("reason") or "wait_for 超时"))
                elif act == "assert_visible":
                    loc, desc = self._resolve_locator(target, **lk)
                    if not loc.is_visible(timeout=int(raw_step.get("timeout_ms") or 3000)):
                        raise AssertionError(f"元素不可见：{desc}")
                elif act == "assert_text":
                    expected_txt = str(raw_step.get("expect_text") or raw_step.get("text") or _resolve_value(raw_step))
                    if target or lk["row_key"] or lk["role"] or lk["test_id"] or lk["label"]:
                        loc, desc = self._resolve_locator(target, **lk)
                        actual_txt = loc.inner_text(timeout=3000)
                    else:
                        desc = "page.body"
                        actual_txt = str(self._page.evaluate("() => document.body ? document.body.innerText : ''") or "")
                    if expected_txt not in actual_txt:
                        raise AssertionError(f"文本断言失败（{desc}）：预期包含 {expected_txt!r}，实际为 {actual_txt[:200]!r}")
                elif act == "assert_api":
                    url_pat = str(raw_step.get("url_contains") or raw_step.get("url") or "").strip()
                    exp_status = int(raw_step.get("expected_status", 200))
                    matched: dict[str, Any] | None = None
                    for rec in reversed(captured_responses):
                        if not url_pat or url_pat in str(rec.get("url") or ""):
                            matched = rec
                            break
                    if matched is None:
                        for entry in reversed(self.network_logs[net_cursor:]):
                            if not url_pat or url_pat in str(entry.get("url") or ""):
                                matched = {
                                    "url": entry.get("url"),
                                    "status": entry.get("status"),
                                    "body": entry.get("response_body"),
                                    "business_error": entry.get("business_error"),
                                }
                                break
                    if matched is None:
                        raise AssertionError(f"assert_api 未捕获匹配 {url_pat!r} 的响应")
                    st_code = int(matched.get("status") or 0)
                    if st_code != exp_status:
                        raise AssertionError(f"assert_api 状态码不符：预期 {exp_status}，实际 {st_code}（{matched.get('url')}）")
                    body_val = matched.get("body")
                    biz_err = matched.get("business_error") or (extract_business_error(body_val) if isinstance(body_val, dict) else None)
                    allow_biz_err = bool(raw_step.get("allow_business_error", False))
                    if biz_err and not allow_biz_err:
                        raise AssertionError(f"assert_api 拦截到 HTTP {st_code} 业务错误：{biz_err}")
                    exp_contains = raw_step.get("expect_contains")
                    if exp_contains is not None:
                        raw_body_s = json.dumps(body_val, ensure_ascii=False) if isinstance(body_val, (dict, list)) else str(body_val or "")
                        if str(exp_contains) not in raw_body_s:
                            raise AssertionError(f"assert_api 响应体未包含 {exp_contains!r}")
                    json_eq = raw_step.get("json_equals")
                    if isinstance(json_eq, dict):
                        for jp, jv in json_eq.items():
                            got = _get_json_path(body_val, str(jp))
                            if got != jv:
                                raise AssertionError(f"assert_api 字段 {jp!r} 不符：预期 {jv!r}，实际 {got!r}")
                    verdict, v_reason = verify_business_effect(
                        api_status=st_code,
                        api_biz_ok=(biz_err is None and (exp_contains is not None or bool(json_eq) or isinstance(body_val, dict))),
                    )
                    step_res["verification"] = {"status": verdict, "reason": v_reason, "http_status": st_code}
                elif act == "reload_and_check":
                    self._page.reload(wait_until="domcontentloaded", timeout=15000)
                    if raw_step.get("wait_selector") or raw_step.get("wait_text"):
                        cond = self.wait_for_condition(
                            selector=raw_step.get("wait_selector"),
                            text=raw_step.get("wait_text"),
                            timeout_ms=int(raw_step.get("timeout_ms") or 8000),
                        )
                        if not cond.get("ok"):
                            raise AssertionError(f"reload_and_check 刷新后等待失败：{cond.get('reason')}")
                    else:
                        self._wait_after_action("reload")
                    if target or lk["row_key"] or lk["role"] or lk["test_id"] or lk["label"]:
                        loc, desc = self._resolve_locator(target, **lk)
                        actual_txt = loc.inner_text(timeout=3000)
                    else:
                        desc = "page.body"
                        actual_txt = str(self._page.evaluate("() => document.body ? document.body.innerText : ''") or "")
                    exp_txt = raw_step.get("expect_text")
                    exp_not = raw_step.get("expect_not_text")
                    ok_reload = True
                    if exp_txt is not None and str(exp_txt) not in actual_txt:
                        ok_reload = False
                        raise AssertionError(
                            f"reload_and_check 刷新回读失败（{desc}）：预期包含 {exp_txt!r}，实际为 {actual_txt[:200]!r}"
                        )
                    if exp_not is not None and str(exp_not) in actual_txt:
                        ok_reload = False
                        raise AssertionError(f"reload_and_check 刷新回读失败（{desc}）：预期不包含 {exp_not!r}")
                    verdict, v_reason = verify_business_effect(reload_verified=ok_reload)
                    step_res["verification"] = {"status": verdict, "reason": v_reason}

                # 检查交互步骤是否触发了意外原生弹窗、HTTP >= 400 或 HTTP 200 业务错误
                if not bool(raw_step.get("allow_dialog", False)) and len(self._pending_dialogs) > dlg_before:
                    new_dlg = self._pending_dialogs[-1]
                    raise RuntimeError(f"步骤触发意外原生弹窗：{new_dlg.get('type')}: {new_dlg.get('message')}")

                if act in ("click", "fill", "select_option", "press") and not bool(raw_step.get("allow_error_response", False)):
                    new_logs = self.network_logs[net_before:]
                    for nl in new_logs:
                        st_n = int(nl.get("status") or 0)
                        if st_n >= 400:
                            raise RuntimeError(f"步骤触发异常 HTTP 响应：{nl.get('method')} {nl.get('url')} -> {st_n}")
                        if nl.get("business_error") and not bool(raw_step.get("allow_business_error", False)):
                            raise RuntimeError(f"步骤触发业务错误响应：{nl.get('url')} -> {nl.get('business_error')}")

                step_res["elapsed_ms"] = round((time.monotonic() - step_t0) * 1000.0, 1)
                results.append(step_res)
                last_confirmed = {
                    "step_index": idx,
                    "action": act,
                    "url": str(self._page.url or ""),
                    "snapshot_version": self._snapshot_version,
                }
            except AmbiguousLocatorError as exc:
                step_res.update({"status": "failed", "error_code": "AMBIGUOUS_LOCATOR", "error": str(exc), "candidates": exc.candidates})
                results.append(step_res)
                stopped_at, stop_reason, error_code, stop_candidates = idx, str(exc), "AMBIGUOUS_LOCATOR", exc.candidates
                if stop_on_error:
                    break
            except StaleSnapshotRefError as exc:
                step_res.update({"status": "failed", "error_code": "STALE_SNAPSHOT_REF", "error": str(exc)})
                results.append(step_res)
                stopped_at, stop_reason, error_code = idx, str(exc), "STALE_SNAPSHOT_REF"
                if stop_on_error:
                    break
            except PermissionError as exc:
                step_res.update({"status": "failed", "error_code": "GUARD_BLOCKED", "error": str(exc)})
                results.append(step_res)
                stopped_at, stop_reason, error_code = idx, str(exc), "GUARD_BLOCKED"
                if stop_on_error:
                    break
            except TimeoutError as exc:
                step_res.update({"status": "failed", "error_code": "TIMEOUT", "error": str(exc)})
                results.append(step_res)
                stopped_at, stop_reason, error_code = idx, str(exc), "TIMEOUT"
                if stop_on_error:
                    break
            except Exception as exc:  # noqa: BLE001
                step_res.update({"status": "failed", "error_code": "STEP_FAILED", "error": f"{type(exc).__name__}: {exc}"})
                results.append(step_res)
                stopped_at, stop_reason, error_code = idx, f"{type(exc).__name__}: {exc}", "STEP_FAILED"
                if stop_on_error:
                    break

        final_snap = self.snapshot(
            action="run_steps",
            target=f"{flow_id or 'batch'} ({len([r for r in results if r['status'] == 'passed'])}/{len(steps)})",
            skip_wait=True,
        )
        completed_cnt = sum(1 for r in results if r["status"] == "passed")
        return {
            "flow_id": flow_id,
            "status": "stopped" if stopped_at is not None else "completed",
            "completed_steps": completed_cnt,
            "total_steps": len(steps),
            "stopped_at": stopped_at,
            "stop_reason": stop_reason,
            "error_code": error_code,
            "candidates": stop_candidates,
            "last_confirmed_state": last_confirmed,
            "results": results,
            "final_snapshot": final_snap,
        }

    def close(self, *, keep_video: bool | None = None) -> None:
        with suppress(Exception):
            self._close_all_tabs_and_contexts()
            should_keep = (
                bool(keep_video)
                if keep_video is not None
                else any(s.console_errors or s.failed_requests or s.business_errors for s in self.steps)
            )
            for vp, clip in self._recorded_video_paths.items():
                if not vp.exists():
                    self.artifacts_meta["videos"].append({"name": vp.name, "status": "missing"})
                    continue
                try:
                    rel = str(vp.relative_to(self.screenshot_dir))
                except ValueError:
                    rel = vp.name
                if should_keep:
                    self.artifacts_meta["videos"].append(
                        {
                            "name": vp.name,
                            "clip": clip,
                            "rel_path": rel,
                            "status": "available",
                            "size_bytes": vp.stat().st_size,
                            "sha256": _file_sha256(vp),
                        }
                    )
                else:
                    try:
                        vp.unlink()
                        self.artifacts_meta["videos"].append(
                            {"name": vp.name, "rel_path": rel, "status": "pruned", "reason": "passed_run_pruned"}
                        )
                    except OSError as exc:
                        self.artifacts_meta["save_errors"].append(f"video_prune({vp.name}): {exc}")
            if self.artifacts_meta["videos"] or self.artifacts_meta["traces"] or self.artifacts_meta["save_errors"]:
                with suppress(OSError):
                    (self.screenshot_dir / "artifacts_meta.json").write_text(
                        json.dumps(self.artifacts_meta, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
            if self._browser is not None:
                self._browser.close()
            if self._pw is not None:
                self._pw.stop()


_LIVE_ROUTE_HARVEST_JS = r"""
() => {
  const isVisible = (el) => {
    try {
      const st = window.getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    } catch (_) {
      return false;
    }
  };

  const title = (document.title || '').replace(/\s+/g, ' ').trim();
  const visibleH1s = Array.from(document.querySelectorAll('h1'))
    .filter(isVisible)
    .map((h) => (h.innerText || h.textContent || '').replace(/\s+/g, ' ').trim())
    .filter(Boolean);

  // Harvest ALL <a href> nodes in DOM, including inside collapsed/un-hovered dropdowns, sidebars, and navbars
  const anchors = Array.from(document.querySelectorAll('a[href]')).slice(0, 800);
  const links = [];
  for (const a of anchors) {
    const rawHref = (a.getAttribute('href') || '').trim();
    if (!rawHref) continue;
    let absHref = '';
    try {
      absHref = a.href || '';
    } catch (_) {
      absHref = '';
    }
    const label = (
      a.innerText ||
      a.textContent ||
      a.getAttribute('aria-label') ||
      a.getAttribute('title') ||
      ''
    )
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, 80);
    const inNav = Boolean(
      a.closest &&
        a.closest(
          'nav, header, aside, [role="navigation"], [role="menubar"], [role="tablist"], [class*="nav"], [class*="menu"], [class*="dropdown"], [class*="sidebar"], [class*="tab"]'
        )
    );
    links.push({
      raw_href: rawHref.slice(0, 300),
      abs_href: String(absHref || '').slice(0, 500),
      label,
      in_nav: inNav,
    });
  }
  return {
    url: String(location.href || ''),
    title,
    visible_h1s: visibleH1s,
    links,
  };
}
"""

_CRAWL_SKIP_SCHEME_RE = re.compile(r"^(?:javascript|mailto|tel|data|blob|about):", re.IGNORECASE)
_CRAWL_LOGOUT_RE = re.compile(r"(?:^|/)(?:logout|sign[-_]?out|log[-_]?off)(?:/|$|\?)", re.IGNORECASE)
_CRAWL_STATIC_EXT_RE = re.compile(
    r"\.(?:png|jpe?g|gif|svg|webp|ico|bmp|avif|js|mjs|cjs|css|map|pdf|zip|tar|gz|tgz|bz2|xz|rar|7z|woff2?|ttf|eot|otf|mp4|webm|mp3|wav|json|xml|rss|atom|txt|csv|log|patch|diff)$",
    re.IGNORECASE,
)
_CRAWL_EXCLUDED_SEG_RE = re.compile(
    r"(?:^|/)(?:logs|api|rest|metrics|favicon\.ico|swagger|openapi|socket\.io)(?:/|$)",
    re.IGNORECASE,
)
_CRAWL_NON_SEED_LEAF_RE = re.compile(
    r"^/(?:#/)?(?:login|signin|sign-in|register|signup|sign-up|forgot[-_]?password|reset[-_]?password|privacy|terms|tos|license|healthz?|ping)(?:/|$)",
    re.IGNORECASE,
)
_CRAWL_404_TITLE_OR_H1_RE = re.compile(
    r"^(?:404|error\s*404|404\s*[-:]?\s*(?:page\s+)?not\s+found|page\s+not\s+found|not\s+found)$|\b404\s+not\s+found\b|\bpage\s+not\s+found\b",
    re.IGNORECASE,
)


def _is_crawled_page_404(status_code: int | None, page_info: dict[str, Any]) -> bool:
    if status_code is not None and int(status_code) >= 400:
        return True
    title = str(page_info.get("title") or "").strip()
    if title and _CRAWL_404_TITLE_OR_H1_RE.search(title):
        return True
    for h1 in page_info.get("visible_h1s") or []:
        h1_clean = str(h1 or "").strip()
        if h1_clean and _CRAWL_404_TITLE_OR_H1_RE.search(h1_clean):
            return True
    return False


def _canonicalize_crawled_link(
    raw_href: str,
    abs_href: str,
    *,
    base_netloc: str,
    allowed_hosts: list[str],
) -> tuple[str, bool] | None:
    """将页面中提取的 `<a href>` 归一化为同源 UI 路由 `(path, is_hash)`，过滤登出、静态资源与外链。"""
    raw = (raw_href or "").strip()
    if not raw or _CRAWL_SKIP_SCHEME_RE.match(raw):
        return None
    # Pure in-page anchor (e.g. "#section-2" or "#") that is NOT a hash route ("#/..." or "#!/...")
    if raw.startswith("#") and not raw.startswith(("#/", "#!/")):
        return None

    full = (abs_href or "").strip()
    if not full.startswith(("http://", "https://")):
        return None
    parsed = urlparse(full)
    if parsed.netloc.lower() != base_netloc.lower():
        return None
    host = parsed.hostname or ""
    if allowed_hosts and not (host in allowed_hosts or any(host.endswith("." + h) for h in allowed_hosts)):
        return None

    frag = (parsed.fragment or "").strip()
    if frag.startswith(("/", "!/")):
        clean_frag = "/" + frag.lstrip("!").lstrip("/")
        frag_path = clean_frag.split("?", 1)[0].strip() or "/"
        if len(frag_path) > 1:
            frag_path = frag_path.rstrip("/")
        if _CRAWL_LOGOUT_RE.search(frag_path) or _CRAWL_STATIC_EXT_RE.search(frag_path) or _CRAWL_EXCLUDED_SEG_RE.search(frag_path):
            return None
        base_p = (parsed.path or "/").rstrip("/")
        prefix = "" if base_p in ("", "/") else base_p
        return f"{prefix}/#{frag_path}", True

    # Reject links that only jump to an in-page `#fragment` on an existing path if raw started with `#`
    clean_path = (parsed.path or "/").split("?", 1)[0].strip() or "/"
    if len(clean_path) > 1:
        clean_path = clean_path.rstrip("/")
    if _CRAWL_LOGOUT_RE.search(clean_path) or _CRAWL_STATIC_EXT_RE.search(clean_path) or _CRAWL_EXCLUDED_SEG_RE.search(clean_path):
        return None
    return clean_path, False


def _route_logical_segments(route_path: str) -> list[str]:
    logical = route_path[2:] if route_path.startswith("/#/") else (route_path.split("#", 1)[-1] if "/#/" in route_path else route_path)
    return [seg for seg in logical.strip("/").split("/") if seg]


def _score_entity_seed_candidate(item: dict[str, Any]) -> tuple[int, str]:
    """为候选种子链接打分，优先挑选具象实体页（如 `/{owner}/{repo}`、`/#/product/1`、`/#/category/...`）与管理/探索枢纽页。"""
    path = str(item.get("path") or "")
    if path in ("/", "/#/") or _CRAWL_NON_SEED_LEAF_RE.search(path):
        return (-1, "")
    segs = _route_logical_segments(path)
    if not segs:
        return (-1, "")
    seg0 = segs[0].lower()

    # High priority: 2-segment concrete entity roots (e.g. /{owner}/{repo}, /#/product/1, /#/category/tools, /projects/alpha)
    if len(segs) == 2:
        if seg0 in ("admin", "explore", "dashboard", "org", "orgs"):
            return (85, f"hub:{seg0}")
        if seg0 in ("product", "products", "category", "categories", "item", "items", "project", "projects", "repo", "repos", "catalog"):
            return (95, f"entity:{seg0}")
        if seg0 not in ("user", "users", "account", "auth", "help", "docs"):
            return (100, f"entity_pair:{seg0}")
        return (70, f"user:{seg0}")

    # Single-segment hubs (e.g. /admin, /explore, /dashboard, /settings) that often expose entity links or sub-tabs
    if len(segs) == 1:
        if seg0 in ("admin", "explore", "dashboard", "repos", "projects", "catalog", "categories", "rentals"):
            return (80, f"top_hub:{seg0}")
        return (40, f"top:{seg0}")

    # 3+ segment admin/settings/explore sub-hubs (e.g. /explore/repos, /admin/dashboard, /user/settings)
    if len(segs) >= 3 and seg0 in ("admin", "explore", "user", "settings"):
        return (78, f"deep_hub:{seg0}/{segs[1].lower()}")

    return (30, f"other:{seg0}")


def discover_live_ui_routes(
    project: ProjectConfig,
    surface_code: str,
    actor: str | None = None,
    max_entity_seeds: int = 3,
    timeout_ms: int = 8000,
) -> list[dict[str, Any]]:
    """启动短生命周期无头 Chromium 抓取真实具象 UI 路由与 2/3 级实体子标签页（如 `/{owner}/{repo}/issues`、`/#/product/1`）。"""
    raw_base = project.environment.base_urls.get(surface_code) or next(
        iter(project.environment.base_urls.values()), ""
    )
    if not raw_base or not raw_base.startswith(("http://", "https://")):
        return []

    parsed_base = urlparse(raw_base)
    base_netloc = parsed_base.netloc
    if not base_netloc:
        return []
    base_uses_hash = "/#/" in raw_base or raw_base.rstrip("/").endswith("#")
    clean_base = raw_base.split("#", 1)[0].rstrip("/") or f"{parsed_base.scheme}://{base_netloc}"
    allowed_hosts = list(project.environment.allowed_hosts or [])
    effective_timeout = max(1000, int(timeout_ms or 8000))
    seed_budget = max(0, int(max_entity_seeds))

    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001
        return []

    discovered_by_path: dict[str, dict[str, Any]] = {}
    invalid_paths: set[str] = set()
    visited_paths: set[str] = set()

    def _record_route(path: str, *, label: str, is_hash: bool, parent_entity: str = "", in_nav: bool = False) -> None:
        if path in invalid_paths:
            return
        existing = discovered_by_path.get(path)
        if existing is None:
            discovered_by_path[path] = {
                "path": path,
                "label": label,
                "is_hash": bool(is_hash),
                "parent_entity": parent_entity,
                "_in_nav": bool(in_nav),
            }
        else:
            if not existing["label"] and label:
                existing["label"] = label
            if not existing["parent_entity"] and parent_entity:
                existing["parent_entity"] = parent_entity

    def _visit_and_harvest(page: Any, target_path: str, *, parent_entity_ctx: str = "") -> bool:
        visited_paths.add(target_path)
        nav_url = f"{clean_base}{target_path}" if target_path.startswith("/") else f"{clean_base}/{target_path}"
        status_code: int | None = None
        try:
            resp = page.goto(nav_url, wait_until="domcontentloaded", timeout=effective_timeout)
            if resp is not None:
                status_code = int(getattr(resp, "status", 200) or 200)
        except Exception:  # noqa: BLE001
            invalid_paths.add(target_path)
            discovered_by_path.pop(target_path, None)
            return False

        with suppress(Exception):
            page.wait_for_timeout(120)
            page.wait_for_load_state("networkidle", timeout=min(1500, effective_timeout // 3))

        try:
            info = page.evaluate(_LIVE_ROUTE_HARVEST_JS)
        except Exception:  # noqa: BLE001
            return False
        if not isinstance(info, dict):
            return False

        # Give client-hydrated SPAs a brief extra tick if DOM has zero anchors right at domcontentloaded
        if not info.get("links"):
            with suppress(Exception):
                page.wait_for_timeout(250)
                retry_info = page.evaluate(_LIVE_ROUTE_HARVEST_JS)
                if isinstance(retry_info, dict):
                    info = retry_info

        if _is_crawled_page_404(status_code, info):
            invalid_paths.add(target_path)
            discovered_by_path.pop(target_path, None)
            return False

        # Ensure the visited valid page itself is recorded
        cur_canon = _canonicalize_crawled_link(
            target_path,
            str(info.get("url") or nav_url),
            base_netloc=base_netloc,
            allowed_hosts=allowed_hosts,
        )
        if cur_canon is not None:
            c_path, c_hash = cur_canon
            visited_paths.add(c_path)
            _record_route(
                c_path,
                label=str(info.get("title") or ("Home" if c_path in ("/", "/#/") else c_path)),
                is_hash=c_hash,
                parent_entity="",
            )

        seed_prefix = parent_entity_ctx.rstrip("/") if parent_entity_ctx and parent_entity_ctx not in ("/", "/#/") else ""
        for raw_link in info.get("links") or []:
            if not isinstance(raw_link, dict):
                continue
            canon = _canonicalize_crawled_link(
                str(raw_link.get("raw_href") or ""),
                str(raw_link.get("abs_href") or ""),
                base_netloc=base_netloc,
                allowed_hosts=allowed_hosts,
            )
            if canon is None:
                continue
            l_path, l_hash = canon
            inferred_parent = ""
            if seed_prefix and l_path != seed_prefix and l_path.startswith(seed_prefix + "/"):
                inferred_parent = seed_prefix
            _record_route(
                l_path,
                label=str(raw_link.get("label") or ""),
                is_hash=l_hash,
                parent_entity=inferred_parent,
                in_nav=bool(raw_link.get("in_nav")),
            )
        return True

    pw: Any = None
    browser: Any = None
    context: Any = None
    try:
        with suppress(Exception):
            launch_args = (
                ["--no-sandbox", "--disable-dev-shm-usage"]
                if (os.path.exists("/.dockerenv") or os.environ.get("AQA_SANDBOX") == "1")
                else []
            )
            pw = sync_playwright().start()
            exe = _find_chromium_executable(pw)
            browser = pw.chromium.launch(headless=True, executable_path=exe, args=launch_args)
            context = browser.new_context(
                base_url=clean_base,
                viewport={"width": 1440, "height": 900},
                locale="zh-CN",
                ignore_https_errors=True,
            )

            base_host = (parsed_base.hostname or "").lower()
            allowed_low = [h.lower() for h in allowed_hosts if h]

            def _crawl_route_guard(route: Any) -> None:
                req_url = str(getattr(route.request, "url", "") or "")
                if req_url.startswith(("data:", "blob:", "about:")):
                    route.continue_()
                    return
                p_req = urlparse(req_url)
                r_host = (p_req.hostname or "").lower()
                if allowed_low:
                    if not (r_host in allowed_low or any(r_host.endswith("." + h) for h in allowed_low)):
                        route.abort()
                        return
                elif r_host != base_host:
                    route.abort()
                    return
                route.continue_()

            context.route("**/*", _crawl_route_guard)
            page = context.new_page()
            page.set_default_timeout(effective_timeout)

            # 1. Optional login as actor (gracefully fall back to anonymous crawl if login fails)
            if actor:
                with suppress(Exception):
                    with _acquire_actor_lock(project.id, actor):
                        AuthManager(project).ui_login(page, actor, base=surface_code)
                    post_login_url = str(getattr(page, "url", "") or "")
                    if post_login_url.startswith(("http://", "https://")):
                        post_info = page.evaluate(_LIVE_ROUTE_HARVEST_JS)
                        if isinstance(post_info, dict) and not _is_crawled_page_404(200, post_info):
                            for raw_link in post_info.get("links") or []:
                                if not isinstance(raw_link, dict):
                                    continue
                                canon = _canonicalize_crawled_link(
                                    str(raw_link.get("raw_href") or ""),
                                    str(raw_link.get("abs_href") or ""),
                                    base_netloc=base_netloc,
                                    allowed_hosts=allowed_hosts,
                                )
                                if canon is not None:
                                    _record_route(
                                        canon[0],
                                        label=str(raw_link.get("label") or ""),
                                        is_hash=canon[1],
                                        in_nav=bool(raw_link.get("in_nav")),
                                    )

            # 2. Visit root `/` (and `/#/` if hash-routed)
            _visit_and_harvest(page, "/")
            has_hash_links = base_uses_hash or any(v["is_hash"] for v in discovered_by_path.values())
            if has_hash_links and "/#/" not in visited_paths:
                _visit_and_harvest(page, "/#/")

            # 2b. Synthesize implied 2-segment entity roots when >=2 deep links share `/{seg0}/{seg1}/...`
            prefix_counts: dict[tuple[str, bool], int] = {}
            non_entity_seg0 = {
                "admin",
                "explore",
                "user",
                "users",
                "org",
                "orgs",
                "notifications",
                "settings",
                "account",
                "auth",
                "-",
                "api",
            }
            for item in list(discovered_by_path.values()):
                segs = _route_logical_segments(item["path"])
                if len(segs) >= 3 and segs[0].lower() not in non_entity_seg0:
                    is_h = bool(item["is_hash"])
                    root2 = f"/#/{segs[0]}/{segs[1]}" if is_h else f"/{segs[0]}/{segs[1]}"
                    prefix_counts[(root2, is_h)] = prefix_counts.get((root2, is_h), 0) + 1
            for (root2, is_h), cnt in prefix_counts.items():
                if cnt >= 2 and root2 not in discovered_by_path and root2 not in invalid_paths:
                    _record_route(root2, label="", is_hash=is_h)

            # 3. Dynamically select up to `max_entity_seeds` diverse primary content/entity links to harvest 2nd/3rd-level sub-tabs
            seeds_visited = 0
            seed_attempts = 0
            max_attempts = seed_budget + 3 if seed_budget > 0 else 0
            picked_buckets: set[str] = set()
            while seeds_visited < seed_budget and seed_attempts < max_attempts:
                best_item: dict[str, Any] | None = None
                best_score = -1
                best_bucket = ""
                all_known_paths = [p for p in discovered_by_path if p not in invalid_paths]
                for cand in list(discovered_by_path.values()):
                    c_path = cand["path"]
                    if c_path in visited_paths or c_path in invalid_paths:
                        continue
                    score, bucket = _score_entity_seed_candidate(cand)
                    if score < 0:
                        continue
                    child_cnt = sum(1 for kp in all_known_paths if kp != c_path and kp.startswith(c_path.rstrip("/") + "/"))
                    eff_score = score + min(25, child_cnt * 5) + (20 if bucket not in picked_buckets else 0)
                    if eff_score > best_score:
                        best_score = eff_score
                        best_item = cand
                        best_bucket = bucket

                if best_item is None:
                    break
                seed_attempts += 1
                seed_path = best_item["path"]
                if _visit_and_harvest(page, seed_path, parent_entity_ctx=seed_path):
                    seeds_visited += 1
                    picked_buckets.add(best_bucket)
    finally:
        with suppress(Exception):
            if context is not None:
                context.close()
        with suppress(Exception):
            if browser is not None:
                browser.close()
        with suppress(Exception):
            if pw is not None:
                pw.stop()

    return [
        {
            "path": entry["path"],
            "label": entry["label"],
            "is_hash": entry["is_hash"],
            "parent_entity": entry["parent_entity"],
        }
        for entry in discovered_by_path.values()
        if entry["path"] not in invalid_paths
    ]


def browser_open_second_tab(session: BrowserExplorerSession, path: str = "", actor: str = "") -> dict[str, Any]:
    """模块级快捷入口：打开辅助浏览器标签页用于陈旧状态并发测试。"""
    return session.open_second_tab(path=path, actor=actor)


def browser_switch_tab(session: BrowserExplorerSession, tab_index: int = 0) -> dict[str, Any]:
    """模块级快捷入口：切换活动浏览器标签页（不刷新目标页，保留陈旧 DOM 与未提交输入）。"""
    return session.switch_tab(tab_index=tab_index)


def browser_close_tab(session: BrowserExplorerSession, tab_index: int = -1) -> dict[str, Any]:
    """模块级快捷入口：关闭辅助标签页并切回主标签页 Tab 0。"""
    return session.close_tab(tab_index=tab_index)


def browser_check_responsive_layout(
    session: BrowserExplorerSession,
    width: int = 390,
    height: int = 844,
    *,
    record_step: bool = True,
) -> dict[str, Any]:
    """模块级快捷入口：对当前探索浏览器会话执行 `390x844` 响应式布局碰撞与溢出探测并恢复桌面视口。"""
    return session.check_responsive_layout(width=width, height=height, record_step=record_step)
