"""接口文档采集。一个沙箱任务内共享结果，独立任务之间没有共享缓存。"""

import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock

import httpx


@dataclass(frozen=True)
class Contract:
    endpoint: str = ""
    data: dict | None = None
    error: str = ""


def _download(base: str) -> Contract:
    error = ""
    # 入口之间并行。同一入口按常见路径顺序尝试，首个命中后不再请求。
    for endpoint in ("/openapi.json", "/v3/api-docs", "/swagger.json"):
        try:
            response = httpx.get(base + endpoint, timeout=4.0, follow_redirects=True)
            if response.status_code != 200:
                error = f"HTTP {response.status_code}"
                continue
            data = response.json()
            if isinstance(data, dict) and any(k in data for k in ("openapi", "swagger", "paths")):
                return Contract(endpoint, data)
            error = "响应不是有效的 OpenAPI/Swagger JSON"
        except httpx.ConnectError as exc:
            # 同一个服务连不上，换文档路径没有帮助。
            return Contract(error=str(exc))
        except (httpx.HTTPError, ValueError) as exc:
            error = f"{type(exc).__name__}: {exc}"
    return Contract(error=error)


class ContractReader:
    def __init__(self, pool: ThreadPoolExecutor):
        self.pool = pool
        self.lock = Lock()
        self.cache: dict[str, tuple[float, Future[Contract]]] = {}

    def fetch(self, base: str, refresh: bool) -> Future[Contract]:
        # 设计分片可能同时请求相同文档。共享尚未完成的 Future，网络等待放在锁外。
        with self.lock:
            if base in self.cache and not refresh:
                started, result = self.cache[base]
                if not result.done():
                    return result
                # 失败结果只短暂复用，既能合并密集的重复请求，也给后续阶段留下重新获取文档的机会。
                ttl = 120 if result.result().data else 15
                if time.monotonic() - started < ttl:
                    return result
            future = self.pool.submit(_download, base)
            self.cache[base] = (time.monotonic(), future)
            return future


_current: ContextVar[ContractReader | None] = ContextVar("contract_reader", default=None)


@contextmanager
def contract_scope() -> Iterator[ContractReader]:
    """asyncio.to_thread 会复制上下文，预热、设计、评审可直接复用同一读取器。"""
    existing = _current.get()
    if existing:
        yield existing
        return
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="openapi") as pool:
        reader = ContractReader(pool)
        token = _current.set(reader)
        try:
            yield reader
        finally:
            _current.reset(token)
