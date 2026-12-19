"""运行期上下文：当前项目配置、证据目录、按测试记录的预期结果。"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aqa.common import SENSITIVE_KEY_RE, redact_secrets
from aqa.config import ProjectConfig, load_project

# 保持对外导出名 SENSITIVE_KEYS / redact 兼容已有调用方与测试
SENSITIVE_KEYS = SENSITIVE_KEY_RE


def redact(value: Any, depth: int = 0) -> Any:
    """递归脱敏嵌套字典/列表中的敏感字段（委托 `aqa.common.redact_secrets`）。"""
    return redact_secrets(value, _depth=depth)


@dataclass
class TestRecord:
    __test__ = False
    nodeid: str
    test_point_id: str | None = None
    expectation_results: list[dict[str, Any]] = field(default_factory=list)
    cleanup_results: list[dict[str, Any]] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    frontend_invariants: list[dict[str, Any]] = field(default_factory=list)
    used_materials: set[str] = field(default_factory=set)
    callback_url: str = ""
    callback_matched: bool = False
    data: dict[str, Any] | None = field(default=None, repr=False)
    _cleanups: list[tuple[str, Any]] = field(default_factory=list, repr=False)


class RunContext:
    _instance: RunContext | None = None
    _lock = threading.Lock()

    def __init__(self, project: ProjectConfig, run_dir: Path):
        self.project = project
        self.run_dir = run_dir
        self.evidence_dir = run_dir / "evidence"
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self.current: TestRecord | None = None
        self.records: dict[str, TestRecord] = {}
        self.run_tag = uuid.uuid4().hex[:6]
        root = os.getenv("AQA_INPUT_DIR")
        self._materials = json.loads((Path(root) / "index.json").read_text()) if root else {}
        self._io_lock = threading.RLock()
        self._evidence_counters: dict[tuple[str, str], int] = {}

    @classmethod
    def get(cls) -> RunContext:
        with cls._lock:
            if cls._instance is None:
                project_id = os.environ.get("AQA_PROJECT")
                run_dir = os.environ.get("AQA_RUN_DIR")
                if not project_id or not run_dir:
                    raise RuntimeError("测试运行时缺少 AQA_PROJECT / AQA_RUN_DIR，请通过平台工具运行测试")
                cls._instance = RunContext(load_project(project_id), Path(run_dir))
            return cls._instance

    @classmethod
    def reset(cls) -> None:
        cls._instance = None

    # ------------------------------------------------------------ 测试生命周期
    def begin_test(self, nodeid: str, test_point_id: str | None) -> TestRecord:
        rec = TestRecord(nodeid=nodeid, test_point_id=test_point_id)
        self.records[nodeid] = rec
        self.current = rec
        return rec

    def end_test(self) -> None:
        self.current = None

    def material_names(self) -> list[str]:
        return list(self._materials.get(self.current.test_point_id, {})) if self.current else []

    def material(self, name: str) -> Path:
        """只能按当前用例的清单定位，不拼接用户提供的路径。"""
        if not self.current or name not in self.material_names():
            raise FileNotFoundError(f"当前用例未提供物料 {name}")
        self.current.used_materials.add(name)
        return Path(self._materials[self.current.test_point_id][name])

    def data(self) -> dict:
        """每个参数实例只展开一次，同一实例内多个字段共享唯一值。"""
        if not self.current:
            raise RuntimeError("请在测试用例中读取数据")
        if self.current.data is None:
            template = json.loads(self.material("data.json").read_text(encoding="utf-8-sig"))
            unique = self.unique()

            def expand(value):
                if isinstance(value, str):
                    return value.replace("{{unique}}", unique).replace("{{run_id}}", self.run_dir.name)
                if isinstance(value, list):
                    return [expand(v) for v in value]
                if isinstance(value, dict):
                    return {k: expand(v) for k, v in value.items()}
                return value

            self.current.data = expand(template)
        return self.current.data

    def _callback_request(self, **params) -> dict:
        import httpx

        bridge = os.environ.get("AQA_CALLBACK_BRIDGE")
        if not bridge or not self.current:
            raise RuntimeError("当前运行未启用回调")
        try:
            reply = httpx.post(bridge, json={"code": self.current.test_point_id, **params}, trust_env=False).json()
        except (httpx.HTTPError, ValueError):
            raise RuntimeError("无法连接本次执行的回调通道") from None
        if "error" in reply:
            raise AssertionError(reply["error"])
        return reply

    def callback_url(self) -> str:
        """先登记再发业务请求，同一参数实例多次读取返回同一地址。"""
        if not self.current or "callback.json" not in self.material_names():
            raise RuntimeError("请先配置 callback.json")
        if not self.current.callback_url:
            self.current.callback_url = self._callback_request(execution=self.run_dir.name)["url"]
        return self.current.callback_url

    def callback_id(self) -> str:
        """固定回调地址场景，将此编号作为业务系统的透传字段。"""
        return self.callback_url().rsplit("/", 1)[-1]

    def wait_callback(self, url: str, *, match: dict | None = None) -> dict:
        """同时核对人工配置和脚本中的动态业务编号，后者不能覆盖前者。"""
        import time

        if not url or not self.current or url != self.current.callback_url:
            raise ValueError("需要当前用例登记的回调地址")
        config = json.loads(self.material("callback.json").read_text(encoding="utf-8-sig"))
        deadline = time.monotonic() + config.get("timeout_s", 30) + 2
        while time.monotonic() < deadline:
            reply = self._callback_request(ticket=url.rsplit("/", 1)[-1])
            if "data" in reply:
                data = reply["data"]
                for name, expected in (match or {}).items():
                    # 按 JSON 表示比较，忽略对象键顺序，同时区分 Python 中相等的 True 和 1。
                    if name not in data or json.dumps(data[name], sort_keys=True) != json.dumps(expected, sort_keys=True):
                        raise AssertionError(f"回调字段 {name} 不匹配")
                self.current.callback_matched = True
                return data
            time.sleep(0.5)
        raise AssertionError("等待外部回调超时")

    def prepare(self, create, remove, label: str = "回收测试数据"):
        """创建业务记录后立即登记清理，即使后续断言失败也会尝试回收。"""
        if not self.current or not callable(create) or not callable(remove):
            raise ValueError("需要在测试中提供创建和回收函数")
        record = create()
        self.register_cleanup(lambda: remove(record), label)
        return record

    def register_cleanup(self, fn: Any, label: str = "") -> None:
        """登记数据清理回调；用例结束时（无论成功失败）按后进先出顺序执行。"""
        with self._io_lock:
            if self.current is not None:
                self.current._cleanups.append((label or getattr(fn, "__name__", "cleanup"), fn))

    def run_cleanups(self) -> list[dict[str, Any]]:
        if self.current is None:
            return []
        results: list[dict[str, Any]] = []
        while True:
            # 锁内只取出待清理项。回调可能发起网络请求或写证据，放在锁外执行，单项失败也要继续回收其余数据。
            with self._io_lock:
                if not self.current._cleanups:
                    break
                label, fn = self.current._cleanups.pop()
            try:
                fn()
                results.append({"label": label, "ok": True})
            except Exception as exc:  # noqa: BLE001
                results.append({"label": label, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
        with self._io_lock:
            self.current.cleanup_results.extend(results)
        if results:
            self.append_jsonl("cleanup", {"items": results})
        return results

    def record_expectation(self, result: dict[str, Any]) -> None:
        with self._io_lock:
            if self.current is not None:
                self.current.expectation_results.append(result)

    def record_frontend_invariant(self, entry: dict[str, Any]) -> None:
        with self._io_lock:
            if self.current is not None:
                self.current.frontend_invariants.append(entry)

    def evidence_path(self, kind: str, suffix: str) -> Path:
        with self._io_lock:
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", self.current.nodeid if self.current else "session")[-120:]
            d = self.evidence_dir / safe
            d.mkdir(parents=True, exist_ok=True)
            disk_idx = len(list(d.glob(f"{kind}-*")))
            mem_key = (safe, kind)
            idx = max(disk_idx, self._evidence_counters.get(mem_key, 0)) + 1
            self._evidence_counters[mem_key] = idx
            return d / f"{kind}-{idx:03d}{suffix}"

    def add_evidence(self, path: Path) -> None:
        with self._io_lock:
            if self.current is not None:
                rel = str(path.relative_to(self.run_dir))
                if rel not in self.current.evidence:
                    self.current.evidence.append(rel)

    def append_jsonl(self, kind: str, entry: dict[str, Any]) -> None:
        with self._io_lock:
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", self.current.nodeid if self.current else "session")[-120:]
            d = self.evidence_dir / safe
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"{kind}.jsonl"
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(redact(entry), ensure_ascii=False, default=str) + "\n")
            self.add_evidence(path)

    def race_burst(self, target: Any, *, count: int = 10, timeout_s: float | None = None) -> Any:
        """栅栏同步并发突发请求原语（便捷转发至 aqa.runtime.race.race_burst）。"""
        from aqa.runtime.race import race_burst as _race_burst

        return _race_burst(target, count=count, timeout_s=timeout_s, ctx=self)

    def unique(self, label: str = "") -> str:
        """生成带统一前缀的测试数据名，便于巡检和清理。"""
        prefix = self.project.environment.data_prefix
        return f"{prefix}{label}-{self.run_tag}-{uuid.uuid4().hex[:12]}"
