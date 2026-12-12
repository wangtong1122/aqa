"""栅栏同步并发突发测试原语：用于验证库存超卖、重复提交、优惠券并发领取、余额并发扣减等竞态缺陷。

纯标准库（threading.Barrier + concurrent.futures.ThreadPoolExecutor）+ 已安装 httpx 实现，零新增依赖。
"""

from __future__ import annotations

import inspect
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from aqa.config import ProjectConfig
from aqa.runtime.auth import ApiSession, AuthManager
from aqa.runtime.context import RunContext, redact
from aqa.runtime.db import actor_session_lock


def _is_ok_biz_code(code: Any) -> bool:
    if code is None:
        return True
    if isinstance(code, bool):
        return code is True
    if isinstance(code, int):
        return code in (0, 200)
    if isinstance(code, str):
        return code in ("0", "200", "OK", "ok", "SUCCESS", "success")
    return False


def _is_empty_err_code(err_code: Any) -> bool:
    if err_code is None or err_code is False:
        return True
    if isinstance(err_code, bool):
        return False
    if isinstance(err_code, int):
        return err_code == 0
    if isinstance(err_code, str):
        return err_code in ("", "0")
    return False


def _extract_biz_error(parsed: Any) -> dict[str, Any] | None:
    """识别 HTTP 2xx JSON 响应中的业务错误（success=False / errCode 非空 / code 非成功值）。"""
    if not isinstance(parsed, dict):
        return None
    if parsed.get("success") is False:
        return {
            "code": parsed.get("code"),
            "success": False,
            "message": str(parsed.get("msg") or parsed.get("message") or parsed.get("error") or "success=false")[:300],
        }
    if "errCode" in parsed or "err_code" in parsed:
        err_code = parsed.get("errCode") if "errCode" in parsed else parsed.get("err_code")
        if not _is_empty_err_code(err_code):
            return {
                "code": err_code,
                "errCode": err_code,
                "message": str(parsed.get("errMsg") or parsed.get("msg") or parsed.get("message") or "")[:300],
            }
    if "code" in parsed:
        code = parsed.get("code")
        if not _is_ok_biz_code(code):
            return {
                "code": code,
                "message": str(parsed.get("msg") or parsed.get("message") or parsed.get("error") or "")[:300],
            }
    return None


def _is_biz_500(parsed: Any) -> bool:
    if not isinstance(parsed, dict) or "code" not in parsed:
        return False
    code = parsed.get("code")
    return not isinstance(code, bool) and code in (500, "500")


def _extract_biz_code(parsed: Any) -> tuple[bool, Any]:
    if not isinstance(parsed, dict):
        return False, None
    for key in ("code", "errCode", "err_code"):
        if key in parsed:
            return True, parsed.get(key)
    return False, None


def _serialize_response_item(item: Any) -> Any:
    if isinstance(item, BaseException):
        return {"error": f"{type(item).__name__}: {item}"}
    if isinstance(item, httpx.Response):
        body: Any
        try:
            body = redact(item.json())
        except Exception:  # noqa: BLE001
            body = redact(item.text[:1000])
        return {
            "status_code": item.status_code,
            "url": str(item.url),
            "body": body,
        }
    if hasattr(item, "status_code"):
        body = None
        if hasattr(item, "json") and callable(item.json):
            with suppress(Exception):
                body = redact(item.json())
        if body is None and hasattr(item, "text"):
            with suppress(Exception):
                body = redact(str(item.text)[:1000])
        return {"status_code": getattr(item, "status_code", None), "body": body}
    return redact(item)


@dataclass
class RaceBurstResult:
    """并发突发测试聚合结果。"""

    total: int
    http_2xx_count: int = 0
    biz_success_count: int = 0
    server_error_count: int = 0
    rejected_count: int = 0
    exception_count: int = 0
    status_counts: dict[int, int] = field(default_factory=dict)
    biz_codes: list[Any] = field(default_factory=list)
    spread_ms: float = 0.0
    responses: list[Any] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "http_2xx_count": self.http_2xx_count,
            "biz_success_count": self.biz_success_count,
            "server_error_count": self.server_error_count,
            "rejected_count": self.rejected_count,
            "exception_count": self.exception_count,
            "status_counts": dict(self.status_counts),
            "biz_codes": list(self.biz_codes),
            "spread_ms": self.spread_ms,
            "responses": [_serialize_response_item(r) for r in self.responses],
        }


def _host_allowed(url: str, project: ProjectConfig) -> bool:
    host = urlparse(url).hostname or ""
    allowed = project.environment.allowed_hosts
    return host in allowed or any(host.endswith("." + h) for h in allowed)


def _accepts_positional_arg(fn: Callable[..., Any], *, required_only: bool = False) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            if not required_only or param.default is inspect.Parameter.empty:
                return True
        elif param.kind == inspect.Parameter.VAR_POSITIONAL and not required_only:
            return True
    return False


def _resolve_request_url(spec: dict[str, Any], project: ProjectConfig) -> tuple[str, str, str]:
    surface = str(spec.get("surface") or spec.get("base") or "api")
    raw_url = str(spec.get("url") or "").strip()
    raw_path = str(spec.get("path") or "").strip()
    base_url = project.environment.base_urls.get(surface, "")

    if raw_url.startswith(("http://", "https://")):
        return surface, raw_url, raw_url

    if not base_url and surface == "api" and project.environment.base_urls:
        surface = "web" if "web" in project.environment.base_urls else next(iter(project.environment.base_urls))
        base_url = project.environment.base_urls.get(surface, "")

    if not base_url:
        raise KeyError(f"environment.base_urls 中没有 {surface!r}，可用: {sorted(project.environment.base_urls)}")

    clean_base = base_url.split("#", 1)[0]
    rel_target = raw_path or raw_url or "/"
    resolved_full = str(httpx.URL(clean_base).join(rel_target))
    return surface, rel_target, resolved_full


def _classify_response(
    item: Any,
    *,
    status_counts: dict[int, int],
    biz_codes: list[Any],
) -> tuple[int, int, int, int]:
    """返回 (http_2xx, biz_success, server_error, rejected) 增量。"""
    status: int | None = None
    parsed: Any = None

    if hasattr(item, "status_code"):
        with suppress(Exception):
            status = int(item.status_code)
        if hasattr(item, "json") and callable(item.json):
            with suppress(Exception):
                parsed = item.json()
    elif isinstance(item, dict):
        if isinstance(item.get("status_code"), int):
            status = int(item["status_code"])
            parsed = item.get("json") if "json" in item else item.get("body")
        else:
            parsed = item

    has_code, code_val = _extract_biz_code(parsed)
    if has_code:
        biz_codes.append(code_val)

    if status is not None:
        status_counts[status] = status_counts.get(status, 0) + 1
        if status >= 500:
            return 0, 0, 1, 0
        if 400 <= status < 500:
            return 0, 0, 0, 1
        if 200 <= status < 300:
            if _is_biz_500(parsed):
                return 1, 0, 1, 0
            if _extract_biz_error(parsed) is not None:
                return 1, 0, 0, 1
            return 1, 1, 0, 0
        return 0, 0, 0, 0

    if isinstance(parsed, dict):
        if _is_biz_500(parsed):
            return 0, 0, 1, 0
        if _extract_biz_error(parsed) is not None:
            return 0, 0, 0, 1
    return 0, 0, 0, 0


def _log_http_response(
    ctx: RunContext,
    resp: httpx.Response,
    elapsed_ms: int,
    *,
    actor: str | None,
    surface: str,
) -> None:
    req = resp.request
    body_preview: Any
    try:
        body_preview = resp.json()
    except Exception:  # noqa: BLE001
        body_preview = resp.text[:4000]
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
            "status": resp.status_code,
            "response_headers": dict(resp.headers),
            "response_body": body_preview,
            "elapsed_ms": elapsed_ms,
            "actor": actor,
            "surface": surface,
            "race_burst": True,
        },
    )


def race_burst(
    target: Any,
    *,
    count: int = 10,
    timeout_s: float | None = None,
    ctx: RunContext | None = None,
    project: ProjectConfig | None = None,
) -> RaceBurstResult:
    """使用 threading.Barrier 同步并发发射 N 个任务/请求，汇总竞态结果。

    支持 3 种 target 形态：
    (a) 单个可调用对象 fn（自动识别 0 参 fn() 或 1+ 位置参 fn(idx)），并发执行 count 份；
    (b) 可调用对象列表/元组（至少 2 个，最多 30 个），同时并发执行；
    (c) 单个请求 dict 或 list[dict]（支持 actor/surface/method/path/url/json/params/headers），
        按 distinct actor 在 actor_session_lock 下预先登录一次（防 SSO 互踢），再通过连接池并发发送。
    """
    clamped_count = max(2, min(int(count or 10), 30))
    clients_to_close: list[httpx.Client] = []

    if callable(target):
        takes_idx = _accepts_positional_arg(target, required_only=False)
        n = clamped_count
        tasks: list[Callable[[int], Any]] = [
            (lambda i, _fn=target, _pass_idx=takes_idx: _fn(i) if _pass_idx else _fn()) for _ in range(n)
        ]
    elif isinstance(target, (list, tuple)):
        if len(target) < 2:
            raise ValueError("race_burst 列表目标至少需要 2 个并发项")
        items = list(target)[:30]
        if all(callable(item) for item in items):
            n = len(items)
            tasks = []
            for fn in items:
                pass_idx = _accepts_positional_arg(fn, required_only=True)
                tasks.append(lambda i, _fn=fn, _pass_idx=pass_idx: _fn(i) if _pass_idx else _fn())
        elif all(isinstance(item, dict) for item in items):
            tasks, clients_to_close = _build_dict_tasks(
                items, timeout_s=timeout_s, ctx=ctx, project=project
            )
            n = len(tasks)
        else:
            raise TypeError("race_burst 列表目标的元素必须全部为可调用对象或全部为请求 dict")
    elif isinstance(target, dict):
        specs = [target for _ in range(clamped_count)]
        tasks, clients_to_close = _build_dict_tasks(
            specs, timeout_s=timeout_s, ctx=ctx, project=project
        )
        n = len(tasks)
    else:
        raise TypeError(f"race_burst 不支持的 target 类型: {type(target).__name__}")

    barrier = threading.Barrier(n)
    start_times: list[float] = []
    start_lock = threading.Lock()

    def _worker(idx: int) -> tuple[int, Any, BaseException | None]:
        try:
            barrier.wait(timeout=10.0)
        except threading.BrokenBarrierError as exc:
            return idx, None, exc
        t0 = time.monotonic()
        with start_lock:
            start_times.append(t0)
        try:
            return idx, tasks[idx](idx), None
        except Exception as exc:  # noqa: BLE001
            return idx, None, exc

    try:
        with ThreadPoolExecutor(max_workers=n) as pool:
            futures = [pool.submit(_worker, i) for i in range(n)]
            raw_results = [f.result() for f in futures]
    finally:
        for client in clients_to_close:
            with suppress(Exception):
                client.close()

    raw_results.sort(key=lambda item: item[0])

    http_2xx_count = 0
    biz_success_count = 0
    server_error_count = 0
    rejected_count = 0
    exception_count = 0
    status_counts: dict[int, int] = {}
    biz_codes: list[Any] = []
    responses: list[Any] = []

    for _, resp, exc in raw_results:
        if exc is not None:
            exception_count += 1
            responses.append(exc)
            continue
        responses.append(resp)
        d2xx, dbiz, d5xx, drej = _classify_response(
            resp, status_counts=status_counts, biz_codes=biz_codes
        )
        http_2xx_count += d2xx
        biz_success_count += dbiz
        server_error_count += d5xx
        rejected_count += drej

    spread_ms = round((max(start_times) - min(start_times)) * 1000.0, 2) if len(start_times) >= 2 else 0.0

    return RaceBurstResult(
        total=n,
        http_2xx_count=http_2xx_count,
        biz_success_count=biz_success_count,
        server_error_count=server_error_count,
        rejected_count=rejected_count,
        exception_count=exception_count,
        status_counts=status_counts,
        biz_codes=biz_codes,
        spread_ms=spread_ms,
        responses=responses,
    )


def _build_dict_tasks(
    specs: list[dict[str, Any]],
    *,
    timeout_s: float | None,
    ctx: RunContext | None,
    project: ProjectConfig | None,
) -> tuple[list[Callable[[int], Any]], list[httpx.Client]]:
    active_ctx = ctx or RunContext._instance
    proj = project or (active_ctx.project if active_ctx is not None else RunContext.get().project)
    n = len(specs)

    resolved_specs: list[tuple[dict[str, Any], str | None, str, str]] = []
    distinct_actors: list[str] = []
    seen_actors: set[str] = set()

    for spec in specs:
        actor_raw = spec.get("actor")
        actor = str(actor_raw).strip() if actor_raw else None
        surface, req_target, full_url = _resolve_request_url(spec, proj)
        if not _host_allowed(full_url, proj):
            raise PermissionError(f"出口白名单拒绝访问 {urlparse(full_url).hostname}")
        if actor and actor not in seen_actors:
            seen_actors.add(actor)
            distinct_actors.append(actor)
        resolved_specs.append((spec, actor, surface, req_target))

    # 并发启动前按 distinct actor 在 actor_session_lock 下预热会话一次，避免并发登录互踢 SSO Token
    sessions: dict[str, ApiSession] = {}
    if distinct_actors:
        auth = AuthManager(proj)
        for actor in distinct_actors:
            with actor_session_lock(proj.id, actor):
                sessions[actor] = auth.api_session(actor)

    effective_timeout = float(timeout_s) if timeout_s is not None else proj.environment.timeout_s
    limits = httpx.Limits(max_connections=n + 4, max_keepalive_connections=n + 4)

    def _on_request(request: httpx.Request) -> None:
        if not _host_allowed(str(request.url), proj):
            raise PermissionError(f"出口白名单拒绝访问 {request.url.host}")

    clients_by_key: dict[tuple[str | None, str], httpx.Client] = {}
    clients_to_close: list[httpx.Client] = []

    for _, actor, surface, _ in resolved_specs:
        key = (actor, surface)
        if key in clients_by_key:
            continue
        headers = dict(proj.environment.default_headers)
        cookies: dict[str, str] = {}
        if actor and actor in sessions:
            headers.update(sessions[actor].headers)
            cookies.update(sessions[actor].cookies)
        base_url = proj.environment.base_urls.get(surface, "")
        client_kwargs: dict[str, Any] = {
            "headers": headers,
            "cookies": cookies,
            "timeout": effective_timeout,
            "limits": limits,
            "event_hooks": {"request": [_on_request]},
        }
        if base_url:
            client_kwargs["base_url"] = base_url
        client = httpx.Client(**client_kwargs)
        clients_by_key[key] = client
        clients_to_close.append(client)

    tasks: list[Callable[[int], Any]] = []
    for spec, actor, surface, req_target in resolved_specs:
        client = clients_by_key[(actor, surface)]
        default_method = "POST" if ("json" in spec or "data" in spec or "content" in spec) else "GET"
        method = str(spec.get("method") or default_method).upper()
        req_kwargs: dict[str, Any] = {}
        for k in ("json", "data", "content", "params", "headers", "cookies"):
            if k in spec and spec[k] is not None:
                req_kwargs[k] = spec[k]

        def _make_task(
            _client: httpx.Client = client,
            _method: str = method,
            _target: str = req_target,
            _kwargs: dict[str, Any] = req_kwargs,
            _actor: str | None = actor,
            _surface: str = surface,
        ) -> Callable[[int], Any]:
            def _exec(_idx: int) -> httpx.Response:
                t0 = time.monotonic()
                resp = _client.request(_method, _target, **_kwargs)
                elapsed_ms = round((time.monotonic() - t0) * 1000)
                if active_ctx is not None:
                    _log_http_response(active_ctx, resp, elapsed_ms, actor=_actor, surface=_surface)
                return resp

            return _exec

        tasks.append(_make_task())

    return tasks, clients_to_close
