"""pytest 插件：为生成的脚本提供 aqa / api / page_as / db 夹具，并采集证据与结果。

平台通过 `python -m pytest -p aqa.runtime.plugin ...` 加载本插件（见 aqa.execution）。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from aqa.runtime.auth import AuthManager, check_managed_account_mutation
from aqa.runtime.context import RunContext
from aqa.runtime.db import ReadonlyDB, actor_session_lock
from aqa.runtime.ui_perception import (
    PassivePageObserver,
    attach_passive_observers,
    collect_dom_anomalies,
)

_outcomes: dict[str, dict[str, Any]] = {}
_open_pages: list[Any] = []


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _video_recording_enabled() -> bool:
    return os.environ.get("AQA_RECORD_VIDEO", "1") == "1" and os.environ.get("AQA_DISABLE_VIDEO", "0") != "1"


def _load_artifacts_meta(run_dir: Path) -> dict[str, Any]:
    fp = run_dir / "artifacts_meta.json"
    if fp.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            data = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    return {
        "video_enabled": _video_recording_enabled(),
        "video_disabled_by_env": os.environ.get("AQA_DISABLE_VIDEO", "0") == "1",
        "trace_enabled": True,
        "videos": [],
        "traces": [],
        "save_errors": [],
        "expired": False,
    }


def _save_artifacts_meta(run_dir: Path, meta: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        (run_dir / "artifacts_meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def _ctx() -> RunContext:
    return RunContext.get()


# ---------------------------------------------------------------- 出口白名单


def _host_allowed(url: str) -> bool:
    from aqa.common import is_host_allowed

    return is_host_allowed(url, _ctx().project.environment.allowed_hosts)


# ---------------------------------------------------------------- 夹具


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args: dict[str, Any]) -> dict[str, Any]:
    """在加固容器（非 root + cap-drop ALL）中自动追加 Chromium 所需启动参数。"""
    args = list(browser_type_launch_args.get("args") or [])
    if os.path.exists("/.dockerenv") or os.environ.get("AQA_SANDBOX") == "1":
        for flag in ("--no-sandbox", "--disable-dev-shm-usage"):
            if flag not in args:
                args.append(flag)
    return {**browser_type_launch_args, "args": args}


@pytest.fixture(scope="session")
def aqa() -> RunContext:
    return _ctx()


@pytest.fixture(scope="session")
def _auth() -> AuthManager:
    return AuthManager(_ctx().project)


@pytest.fixture
def race_burst(aqa: RunContext) -> Callable[..., Any]:
    """栅栏同步并发突发请求夹具，直接代理 aqa.race_burst。"""
    return aqa.race_burst


@pytest.fixture
def api(_auth: AuthManager) -> Callable[..., httpx.Client]:
    """api("pm_lin") -> 已登录的 httpx.Client；api() -> 匿名客户端。base 取 environment.base_urls 的键。"""
    clients: list[httpx.Client] = []
    ctx = _ctx()

    def factory(alias: str | None = None, base: str = "api") -> httpx.Client:
        env = ctx.project.environment
        if base not in env.base_urls:
            if base == "api" and env.base_urls:
                base = "web" if "web" in env.base_urls else next(iter(env.base_urls))
            else:
                raise KeyError(f"environment.base_urls 中没有 {base!r}，可用: {sorted(env.base_urls)}")

        def _on_request(request: httpx.Request) -> None:
            if not _host_allowed(str(request.url)):
                raise PermissionError(f"出口白名单拒绝访问 {request.url.host}")
            req_body: Any = None
            with contextlib.suppress(Exception):
                req_body = request.content
            reason = check_managed_account_mutation(ctx.project, alias, request.method, str(request.url), req_body)
            if reason:
                raise PermissionError(reason)
            request.extensions["aqa_t0"] = time.monotonic()

        def _on_response(response: httpx.Response) -> None:
            response.read()
            req = response.request
            body_preview: Any
            try:
                body_preview = response.json()
            except Exception:  # noqa: BLE001
                body_preview = response.text[:4000]
            req_body: Any = None
            if req.content:
                try:
                    req_body = json.loads(req.content)
                except Exception:  # noqa: BLE001
                    req_body = req.content[:2000].decode("utf-8", "replace")
            ctx.append_jsonl(
                "http",
                {
                    "method": req.method,
                    "url": str(req.url),
                    "request_headers": dict(req.headers),
                    "request_body": req_body,
                    "status": response.status_code,
                    "response_headers": dict(response.headers),
                    "response_body": body_preview,
                    "elapsed_ms": round((time.monotonic() - req.extensions.get("aqa_t0", time.monotonic())) * 1000),
                    "actor": alias,
                    "surface": base,
                },
            )

        headers = dict(env.default_headers)
        cookies: dict[str, str] = {}
        if alias:
            with actor_session_lock(ctx.project.id, alias):
                session = _auth.api_session(alias)
            headers.update(session.headers)
            cookies.update(session.cookies)
        client = httpx.Client(
            base_url=env.base_urls[base].split("#", 1)[0],
            headers=headers,
            cookies=cookies,
            timeout=env.timeout_s,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=25),
            event_hooks={"request": [_on_request], "response": [_on_response]},
        )
        clients.append(client)
        return client

    yield factory
    for c in clients:
        c.close()


@pytest.fixture
def page_as(request: pytest.FixtureRequest, _auth: AuthManager) -> Callable[..., Any]:
    """page_as("pm_lin", base="web") -> 已登录的 Playwright Page；page_as(None) -> 未登录页面。"""
    browser = request.getfixturevalue("browser")
    ctx = _ctx()
    run_dir = Path(ctx.run_dir)
    video_enabled = _video_recording_enabled()
    ctx_records: list[dict[str, Any]] = []
    page_observers: list[tuple[Any, PassivePageObserver, str]] = []

    def factory(alias: str | None = None, base: str = "web", path: str = "") -> Any:
        env = ctx.project.environment
        is_h5 = "h5" in base.lower()
        viewport = {"width": 390, "height": 844} if is_h5 else {"width": 1440, "height": 900}
        ctx_kwargs: dict[str, Any] = {
            "base_url": env.base_urls.get(base),
            "viewport": viewport,
            "is_mobile": is_h5,
            "locale": "zh-CN",
            "ignore_https_errors": True,
        }
        if video_enabled:
            vid_dir = run_dir / "videos"
            vid_dir.mkdir(parents=True, exist_ok=True)
            ctx_kwargs["record_video_dir"] = str(vid_dir)
            ctx_kwargs["record_video_size"] = dict(viewport)
        bctx = browser.new_context(**ctx_kwargs)

        def _route(route: Any) -> None:
            req = route.request
            url = req.url
            if not (url.startswith(("data:", "blob:", "about:")) or _host_allowed(url)):
                route.abort()
                return
            post_data: Any = None
            with contextlib.suppress(Exception):
                post_data = req.post_data
            reason = check_managed_account_mutation(ctx.project, alias, req.method, url, post_data)
            if reason:
                route.fulfill(
                    status=403,
                    content_type="application/json",
                    body=json.dumps({"error": reason}, ensure_ascii=False),
                )
                return
            route.continue_()

        bctx.route("**/*", _route)
        bctx.tracing.start(screenshots=True, snapshots=True, sources=True)
        page = bctx.new_page()
        page.set_default_timeout(15000)
        ctx_records.append(
            {
                "bctx": bctx,
                "surface": base,
                "actor": alias or "",
                "page": page,
                "nodeid": ctx.current.nodeid if ctx.current is not None else request.node.nodeid,
            }
        )
        obs = attach_passive_observers(
            page,
            host_allowed=_host_allowed,
            actor=alias,
            surface=base,
            on_http_entry=lambda entry: ctx.append_jsonl("http", entry),
        )
        page_observers.append((page, obs, base))
        _open_pages.append(page)
        if alias:
            with actor_session_lock(ctx.project.id, alias):
                _auth.ui_login(page, alias, base=base)
        if path:
            page.goto(path)
        return page

    yield factory

    # 采集前端隐性不变量与被动观测异常（仅作证据/辅助诊断，绝不导致原本通过的用例失败）
    for page, obs, base in page_observers:
        try:
            anomalies = collect_dom_anomalies(page, is_h5=("h5" in base.lower()))
            events = obs.drain_events()
            has_any = bool(
                anomalies
                or events["page_errors"]
                or events["console_errors"]
                or events["console_warnings"]
                or events["failed_requests"]
                or events["business_errors"]
            )
            if has_any:
                try:
                    page_url = str(page.url or "")[:300]
                except Exception:  # noqa: BLE001
                    page_url = ""
                inv_entry = {
                    "actor": obs.actor,
                    "surface": obs.surface,
                    "url": page_url,
                    "dom_anomalies": anomalies,
                    "page_errors": events["page_errors"],
                    "console_errors": events["console_errors"],
                    "console_warnings": events["console_warnings"],
                    "failed_requests": events["failed_requests"],
                    "business_errors": events["business_errors"],
                }
                ctx.append_jsonl("frontend_invariants", inv_entry)
                ctx.record_frontend_invariant(inv_entry)
                if ctx.current is not None and ctx.current.nodeid in _outcomes:
                    _outcomes[ctx.current.nodeid]["frontend_invariants"] = list(ctx.current.frontend_invariants)
        except Exception as exc:  # noqa: BLE001
            ctx.append_jsonl("plugin_errors", {"stage": "frontend_invariants", "error": str(exc)})

    if ctx_records:
        ameta = _load_artifacts_meta(run_dir)
        ameta["video_enabled"] = video_enabled
        for rec in ctx_records:
            bctx = rec["bctx"]
            page = rec["page"]
            nodeid = str(rec.get("nodeid") or "")
            vid_handle = None
            with contextlib.suppress(Exception):
                vid_handle = getattr(page, "video", None)
            try:
                trace = ctx.evidence_path("trace", ".zip")
                bctx.tracing.stop(path=str(trace))
                ctx.add_evidence(trace)
                if trace.is_file():
                    ameta["traces"].append(
                        {
                            "name": trace.name,
                            "rel_path": str(trace.relative_to(run_dir)),
                            "surface": rec["surface"],
                            "actor": rec["actor"],
                            "nodeid": nodeid,
                            "status": "available",
                            "size_bytes": trace.stat().st_size,
                            "sha256": _file_sha256(trace),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                msg = f"trace_stop: {type(exc).__name__}: {exc}"
                ameta["save_errors"].append(msg)
                ctx.append_jsonl("plugin_errors", {"stage": "trace_stop", "error": str(exc)})
            with contextlib.suppress(Exception):
                bctx.close()
            if vid_handle is not None:
                try:
                    vp = Path(str(vid_handle.path()))
                except Exception as exc:  # noqa: BLE001
                    ameta["save_errors"].append(f"video_path: {type(exc).__name__}: {exc}")
                    continue
                if not vp.is_file():
                    ameta["videos"].append({"name": vp.name, "nodeid": nodeid, "status": "missing"})
                    continue
                try:
                    rel_vp = str(vp.relative_to(run_dir))
                except ValueError:
                    rel_vp = vp.name
                node_outcome = str(_outcomes.get(nodeid, {}).get("outcome") or "") if nodeid else ""
                is_failed = node_outcome in ("failed", "error") or (
                    not node_outcome and any(v.get("outcome") in ("failed", "error") for v in _outcomes.values())
                )
                if is_failed or os.environ.get("AQA_KEEP_PASSED_VIDEO") == "1":
                    with contextlib.suppress(Exception):
                        ctx.add_evidence(vp)
                    if nodeid and nodeid in _outcomes:
                        ev_arr = _outcomes[nodeid].setdefault("evidence", [])
                        if str(vp) not in ev_arr:
                            ev_arr.append(str(vp))
                    ameta["videos"].append(
                        {
                            "name": vp.name,
                            "rel_path": rel_vp,
                            "surface": rec["surface"],
                            "actor": rec["actor"],
                            "nodeid": nodeid,
                            "status": "available",
                            "size_bytes": vp.stat().st_size,
                            "sha256": _file_sha256(vp),
                        }
                    )
                else:
                    try:
                        vp.unlink()
                        ameta["videos"].append(
                            {
                                "name": vp.name,
                                "rel_path": rel_vp,
                                "nodeid": nodeid,
                                "status": "pruned",
                                "reason": "passed_run_pruned",
                            }
                        )
                    except OSError as exc:
                        ameta["save_errors"].append(f"video_prune({vp.name}): {exc}")
        _save_artifacts_meta(run_dir, ameta)
    _open_pages.clear()


class _LoggedDB:
    def __init__(self, inner: ReadonlyDB):
        self.inner = inner

    def query(self, name: str, sql: str, params: Any = None) -> list[dict[str, Any]]:
        rows = self.inner.query(name, sql, params)
        _ctx().append_jsonl("db", {"database": name, "sql": sql, "params": params, "rows": len(rows), "sample": rows[:20]})
        return rows

    def scalar(self, name: str, sql: str, params: Any = None) -> Any:
        rows = self.query(name, sql, params)
        if not rows:
            return None
        return next(iter(rows[0].values()))


@pytest.fixture(scope="session")
def db() -> _LoggedDB:
    return _LoggedDB(ReadonlyDB(_ctx().project))


# ---------------------------------------------------------------- 钩子


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    tp_id = getattr(item.module, "TEST_POINT_ID", None) if hasattr(item, "module") else None
    _ctx().begin_test(item.nodeid, tp_id)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):  # type: ignore[no-untyped-def]
    outcome = yield
    report = outcome.get_result()
    # 配置回调后，测试函数正常返回仍需核对等待结果，防止脚本漏掉异步业务验收。
    if report.when == "call" and report.passed:
        ctx = _ctx()
        if "callback.json" in ctx.material_names() and ctx.current and not ctx.current.callback_matched:
            report.outcome = "failed"
            report.longrepr = "已要求外部回调，但脚本未成功等待并核对回调"
    # 按参数实例累加三个阶段的耗时。测试主体失败记为 failed，准备或清理失败记为 error。
    entry = _outcomes.setdefault(item.nodeid, {"nodeid": item.nodeid, "outcome": "passed", "duration_s": 0.0, "message": ""})
    entry["duration_s"] = round(entry["duration_s"] + report.duration, 3)
    entry["test_point_id"] = getattr(getattr(item, "module", None), "TEST_POINT_ID", None)
    if report.failed:
        entry["outcome"] = "failed" if report.when == "call" else "error"
        entry["message"] = (report.longreprtext or "")[-6000:]
        ctx = _ctx()
        for page in _open_pages:
            try:
                shot = ctx.evidence_path("screenshot", ".png")
                page.screenshot(path=str(shot), full_page=True)
                ctx.add_evidence(shot)
                html = ctx.evidence_path("dom", ".html")
                html.write_text(page.content()[:500_000], encoding="utf-8")
                ctx.add_evidence(html)
            except Exception as exc:  # noqa: BLE001
                ctx.append_jsonl("plugin_errors", {"stage": "failure_capture", "error": str(exc)})
    elif report.skipped and entry["outcome"] == "passed":
        entry["outcome"] = "skipped"


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    # 必须在 pytest 销毁 HTTP 客户端和页面之前完成逆序清理。
    failures = [r["label"] for r in _ctx().run_cleanups() if not r["ok"]]
    if failures:
        pytest.fail("测试数据清理失败 " + "、".join(failures))


def pytest_runtest_logfinish(nodeid: str, location: Any) -> None:
    # 到 logfinish 时 teardown 已结束，此时才能把清理结果和失败现场一并归到该参数实例。
    ctx = _ctx()
    rec = ctx.records.get(nodeid)
    if rec and nodeid in _outcomes:
        _outcomes[nodeid]["expectation_results"] = rec.expectation_results
        _outcomes[nodeid]["cleanup_results"] = rec.cleanup_results
        _outcomes[nodeid]["evidence"] = rec.evidence
        if rec.frontend_invariants:
            _outcomes[nodeid]["frontend_invariants"] = rec.frontend_invariants
    ctx.end_test()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    try:
        ctx = _ctx()
    except RuntimeError:
        return
    # 一个参数化测试的不同实例可使用不同文件，按用例合并检查，防止脚本忽略整份输入。
    used: dict[str, set[str]] = {}
    for record in ctx.records.values():
        if record.test_point_id:
            used.setdefault(record.test_point_id, set()).update(record.used_materials)
    for entry in _outcomes.values():
        code = entry.get("test_point_id")
        missing = set(ctx._materials.get(code, {})) - used.get(code, set())
        if missing and entry["outcome"] == "passed":
            entry.update(outcome="error", message="脚本未读取指定物料 " + "、".join(sorted(missing)))
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
    out = Path(ctx.run_dir) / "outcomes.json"
    out.write_text(json.dumps(list(_outcomes.values()), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
