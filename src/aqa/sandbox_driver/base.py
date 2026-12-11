"""沙箱执行驱动抽象与公共配置（local | docker | kubernetes）。

每任务/每智能体独立一次性容器：
- `local`：在当前进程内运行（本地快速调试与单测）；
- `docker`：每任务拉起一个加固一次性容器（--rm --read-only --cap-drop=ALL --user 10000:10000），跑完即毁；
- `kubernetes`：在 `aqa-sandbox` 命名空间创建一次性 Secret + Job，受 NetworkPolicy 和 ResourceQuota 约束，跑完自动清理。
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EVENT_LINE_PREFIX = "@@AQA_EVENT@@"


@dataclass
class SandboxConfig:
    mode: str = field(default_factory=lambda: os.environ.get("AQA_EXECUTION_MODE", "local").strip().lower())
    image: str = field(default_factory=lambda: os.environ.get("AQA_SANDBOX_IMAGE", "aqa-v2-sandbox:latest"))
    memory_limit: str = field(default_factory=lambda: os.environ.get("AQA_SANDBOX_MEMORY", "2Gi"))
    cpu_limit: str = field(default_factory=lambda: os.environ.get("AQA_SANDBOX_CPU", "2"))
    timeout_s: int = field(default_factory=lambda: int(os.environ.get("AQA_SANDBOX_TIMEOUT_S", "1800")))
    # Kubernetes 专用配置
    k8s_namespace: str = field(default_factory=lambda: os.environ.get("AQA_K8S_SANDBOX_NAMESPACE", "aqa-sandbox"))
    k8s_api_url: str = field(default_factory=lambda: os.environ.get("AQA_K8S_API_URL", ""))
    k8s_token: str = field(default_factory=lambda: os.environ.get("AQA_K8S_TOKEN", ""))
    k8s_ca_file: str = field(default_factory=lambda: os.environ.get("AQA_K8S_CA_FILE", "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"))
    k8s_data_pvc: str = field(default_factory=lambda: os.environ.get("AQA_K8S_DATA_PVC", ""))
    k8s_models_configmap: str = field(default_factory=lambda: os.environ.get("AQA_K8S_MODELS_CONFIGMAP", "aqa-models-config"))
    k8s_image_pull_policy: str = field(default_factory=lambda: os.environ.get("AQA_K8S_PULL_POLICY", "IfNotPresent"))
    k8s_ttl_seconds: int = field(default_factory=lambda: int(os.environ.get("AQA_K8S_JOB_TTL_S", "120")))


@dataclass
class TaskLaunchSpec:
    task_id: str
    project_id: str
    workflow: str
    repo_paths: list[Path] = field(default_factory=list)
    secret_env: dict[str, str] = field(default_factory=dict)
    proxy_url: str = ""


class SandboxDriver(ABC):
    mode: str

    @abstractmethod
    async def run_task(self, spec: TaskLaunchSpec) -> str:
        """启动一次性沙箱执行任务并流式转发事件，返回 container_ref。"""

    @abstractmethod
    async def cancel_task(self, task_id: str, container_ref: str) -> bool:
        """强制停止并销毁运行中的任务容器/Job。"""

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """检查当前执行后端的健康状态与配额信息。"""
