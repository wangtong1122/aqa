"""沙箱执行驱动抽象与公共配置（`docker` | `kubernetes`）。

每任务独立一次性容器隔离模型：
- `docker`：每任务拉起一个加固一次性容器（`--rm --read-only --cap-drop=ALL --user 10000:10000`），跑完即毁（默认，本地与单机部署使用）；
- `kubernetes`：在 `aqa-sandbox` 命名空间创建一次性 Secret + Job，受 NetworkPolicy 和 ResourceQuota 约束，跑完自动清理。
"""

from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 沙箱容器 stdout 向控制面转发实时 SSE 事件的行前缀
EVENT_LINE_PREFIX = "@@AQA_EVENT@@"
SUPPORTED_EXECUTION_MODES = frozenset({"docker", "kubernetes"})


def parse_event_line(line: str) -> dict[str, Any] | None:
    """解析沙箱 stdout 中携带 `EVENT_LINE_PREFIX` 的 JSON 事件行；非事件或非法 JSON 返回 `None`。"""
    if not line.startswith(EVENT_LINE_PREFIX):
        return None
    try:
        parsed = json.loads(line[len(EVENT_LINE_PREFIX) :])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


class SandboxConfig(BaseSettings):
    """沙箱调度环境变量配置（基于 `pydantic-settings`，支持字段名构造与环境变量注入）。"""

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    mode: str = Field(default="docker", validation_alias="AQA_EXECUTION_MODE")
    image: str = Field(default="aqa-v2-sandbox:latest", validation_alias="AQA_SANDBOX_IMAGE")
    memory_limit: str = Field(default="2Gi", validation_alias="AQA_SANDBOX_MEMORY")
    cpu_limit: str = Field(default="2", validation_alias="AQA_SANDBOX_CPU")
    timeout_s: int = Field(default=1800, validation_alias="AQA_SANDBOX_TIMEOUT_S")

    # Kubernetes 专用配置
    k8s_namespace: str = Field(default="aqa-sandbox", validation_alias="AQA_K8S_SANDBOX_NAMESPACE")
    k8s_api_url: str = Field(default="", validation_alias="AQA_K8S_API_URL")
    k8s_token: str = Field(default="", validation_alias="AQA_K8S_TOKEN")
    k8s_ca_file: str = Field(
        default="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
        validation_alias="AQA_K8S_CA_FILE",
    )
    k8s_data_pvc: str = Field(default="", validation_alias="AQA_K8S_DATA_PVC")
    k8s_models_configmap: str = Field(default="aqa-models-config", validation_alias="AQA_K8S_MODELS_CONFIGMAP")
    k8s_pull_secret: str = Field(default="", validation_alias="AQA_K8S_PULL_SECRET")
    k8s_image_pull_policy: str = Field(default="IfNotPresent", validation_alias="AQA_K8S_PULL_POLICY")
    k8s_ttl_seconds: int = Field(default=120, validation_alias="AQA_K8S_JOB_TTL_S")

    def task_timeout(self, workflow: str) -> int:
        """多阶段任务包含多个智能体，两个驱动使用同一个超时口径。"""
        if workflow == "full_auto":
            return max(self.timeout_s, int(os.environ.get("AQA_AUTOPILOT_TIMEOUT_S", "7200")))
        return self.timeout_s

    @field_validator("mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: Any) -> str:
        mode = str(value or "").strip().lower() or "docker"
        if mode not in SUPPORTED_EXECUTION_MODES:
            raise ValueError(f"不支持的沙箱执行模式: {mode!r}，仅支持 docker 或 kubernetes")
        return mode


@dataclass
class TaskLaunchSpec:
    """派发单个后台任务到沙箱驱动的启动参数包。"""

    task_id: str
    project_id: str
    workflow: str
    repo_paths: list[Path] = field(default_factory=list)
    secret_env: dict[str, str] = field(default_factory=dict)
    proxy_url: str = ""


class SandboxDriver(ABC):
    """沙箱执行后端抽象基类。"""

    mode: str

    @abstractmethod
    async def run_task(self, spec: TaskLaunchSpec) -> str:
        """启动一次性沙箱执行任务并流式转发事件，返回 `container_ref`。"""

    @abstractmethod
    async def cancel_task(self, task_id: str, container_ref: str) -> bool:
        """强制停止并销毁运行中的任务容器/Job。"""

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """检查当前执行后端的健康状态与配额信息。"""
