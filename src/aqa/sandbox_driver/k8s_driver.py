"""Kubernetes 一次性 Job 沙箱驱动（零重型 K8s SDK 依赖，直接通过 httpx 调集群 REST API）。

沿用 data-agent/deploy/k8s/prod/ 的纵深防御规范：
- 仅在 `aqa-sandbox` 命名空间创建一次性 Secret（存本任务所需环境变量）+ batch/v1 Job；
- Pod 强安全上下文：runAsNonRoot=true、uid/gid 10000、readOnlyRootFilesystem=true、drop ALL、seccomp RuntimeDefault；
- `/tmp` 与 `/dev/shm` 使用 emptyDir 承接（支持 Playwright Chromium）；
- 沙箱写入项目任务事件，Worker 轮询 Job 状态；
- 任务完成、失败或取消时自动清理临时 Secret（取消/超时同时删除 Job 及其 Pod）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any

import httpx

from aqa.common import sandbox_resource_name
from aqa.sandbox_driver.access import sandbox_environment
from aqa.sandbox_driver.base import SandboxConfig, SandboxDriver, TaskLaunchSpec
from aqa.sandbox_driver.mounts import task_mounts

log = logging.getLogger(__name__)
SA_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
_job_name = sandbox_resource_name


def _code(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,96}", value) else "-"


def _api_error(response: httpx.Response) -> str:
    # 准入校验可能在 message 中回显 Secret，仅读取状态码、原因和字段路径。
    summary = f"HTTP {response.status_code}"
    try:
        status = response.json()
    except ValueError:
        return summary
    if not isinstance(status, dict):
        return summary
    summary += f" reason={_code(status.get('reason'))}"
    details = status.get("details")
    causes = details.get("causes") if isinstance(details, dict) else None
    if isinstance(causes, list):
        for cause in causes[:3]:
            if isinstance(cause, dict):
                field = cause.get("field")
                if isinstance(field, str) and re.fullmatch(r"[a-zA-Z0-9_.\[\]-]{1,160}", field):
                    summary += f" {field}={_code(cause.get('reason'))}"
    return summary


def _job_summary(status: dict[str, Any]) -> str:
    conditions = ",".join(
        f"{_code(c.get('type'))}:{_code(c.get('reason'))}"
        for c in status.get("conditions") or [] if isinstance(c, dict) and c.get("status") == "True"
    )
    counts = []
    for key in ("active", "ready", "succeeded", "failed"):
        value = status.get(key, None if key == "ready" else 0)
        counts.append(f"{key}={value if isinstance(value, int) else '-'}")
    return f"{' '.join(counts)} conditions={conditions or '-'}"


async def _cleanup_secret(client: httpx.AsyncClient, path: str, context: str) -> None:
    try:
        result = await client.delete(path)
        if result.status_code not in (200, 202, 204, 404):
            log.warning("清理 K8s 临时 Secret 失败 %s %s", context, _api_error(result))
    except Exception as exc:  # noqa: BLE001 - 清理异常不能覆盖原始失败或取消。
        log.warning("清理 K8s 临时 Secret 失败 %s error=%s", context, type(exc).__name__)


class KubernetesSandboxDriver(SandboxDriver):
    mode = "kubernetes"

    def __init__(self, cfg: SandboxConfig) -> None:
        self.cfg = cfg
        self._active: dict[str, str] = {}  # task_id -> namespace/job_name

    def _api_base(self) -> str:
        if self.cfg.k8s_api_url:
            return self.cfg.k8s_api_url.rstrip("/")
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        if host:
            return f"https://{host}:{port}"
        return ""

    def _headers(self) -> dict[str, str]:
        token = self.cfg.k8s_token
        if not token and SA_TOKEN_PATH.exists():
            token = SA_TOKEN_PATH.read_text(encoding="utf-8").strip()
        h = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def _verify_ssl(self) -> str | bool:
        if self.cfg.k8s_ca_file and Path(self.cfg.k8s_ca_file).exists():
            return self.cfg.k8s_ca_file
        return True

    def build_secret_manifest(self, spec: TaskLaunchSpec, name: str) -> dict[str, Any]:
        data: dict[str, str] = {
            **sandbox_environment(spec),
            "AQA_PROXY_URL": spec.proxy_url or os.environ.get("AQA_PROXY_URL", "http://aqa-api.aqa-control.svc.cluster.local:4810/proxy"),
            "AQA_SANDBOX": "1",
            "TZ": os.environ.get("TZ", "UTC"),
        }
        return {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": f"{name}-env",
                "namespace": self.cfg.k8s_namespace,
                "labels": {"aqa.managed": "true", "aqa.task_id": spec.task_id, "aqa.project": spec.project_id},
            },
            "type": "Opaque",
            "stringData": data,
        }

    def build_job_manifest(self, spec: TaskLaunchSpec, name: str) -> dict[str, Any]:
        volumes: list[dict[str, Any]] = [
            {"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}},
            {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "1Gi"}},
        ]
        mounts: list[dict[str, Any]] = [
            {"name": "tmp", "mountPath": "/tmp"},
            {"name": "dshm", "mountPath": "/dev/shm"},
        ]
        if not self.cfg.k8s_data_pvc:
            raise ValueError("K8s 沙箱需要配置 AQA_K8S_DATA_PVC")
        volumes.append({"name": "data", "persistentVolumeClaim": {"claimName": self.cfg.k8s_data_pvc}})
        for mount in task_mounts(spec):
            relative = f"{mount.area}/{mount.relative}"
            mounts.append({"name": "data", "mountPath": f"/data/{relative}",
                           "subPath": relative, "readOnly": mount.readonly})
        mounts.append({"name": "data", "mountPath": "/opt/aqa/skills", "subPath": "skills", "readOnly": True})

        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": name,
                "namespace": self.cfg.k8s_namespace,
                "labels": {
                    "app.kubernetes.io/name": "aqa-sandbox-worker",
                    "aqa.managed": "true",
                    "aqa.task_id": spec.task_id,
                    "aqa.project": spec.project_id,
                    "aqa.workflow": spec.workflow,
                },
            },
            "spec": {
                "backoffLimit": 0,
                "activeDeadlineSeconds": self.cfg.task_timeout(spec.workflow),
                "ttlSecondsAfterFinished": self.cfg.k8s_ttl_seconds,
                "template": {
                    "metadata": {
                        "labels": {
                            "app.kubernetes.io/name": "aqa-sandbox-worker",
                            "aqa.task_id": spec.task_id,
                            "aqa.project": spec.project_id,
                        }
                    },
                    "spec": {
                        **({"imagePullSecrets": [{"name": self.cfg.k8s_pull_secret}]} if self.cfg.k8s_pull_secret else {}),
                        "restartPolicy": "Never",
                        "automountServiceAccountToken": False,
                        "securityContext": {
                            "runAsNonRoot": True,
                            "runAsUser": 10000,
                            "runAsGroup": 10000,
                            "fsGroup": 10000,
                            "seccompProfile": {"type": "RuntimeDefault"},
                        },
                        "containers": [
                            {
                                "name": "sandbox",
                                "image": self.cfg.image,
                                "imagePullPolicy": self.cfg.k8s_image_pull_policy,
                                "args": ["worker-exec", "--task-id", spec.task_id],
                                "env": [
                                    {"name": "AQA_WORKSPACE", "value": "/data/workspace"},
                                    {"name": "AQA_STORAGE_DIR", "value": "/data/storage"},
                                ],
                                "envFrom": [{"secretRef": {"name": f"{name}-env"}}],
                                "securityContext": {
                                    "allowPrivilegeEscalation": False,
                                    "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]},
                                },
                                "resources": {
                                    "requests": {"cpu": "250m", "memory": "512Mi"},
                                    "limits": {"cpu": str(self.cfg.cpu_limit), "memory": self.cfg.memory_limit, "ephemeral-storage": "2Gi"},
                                },
                                "volumeMounts": mounts,
                            }
                        ],
                        "volumes": volumes,
                    },
                },
            },
        }

    async def run_task(self, spec: TaskLaunchSpec) -> str:
        from aqa.workflows import emit_task_event

        ns = self.cfg.k8s_namespace
        name = _job_name(spec.task_id)
        ref = f"{ns}/{name}"
        context = f"task_id={spec.task_id} job={ref}"
        log.info("准备 K8s 沙箱 %s project=%s workflow=%s image=%s pvc=%s pull_secret=%s",
                 context, spec.project_id, spec.workflow, self.cfg.image, self.cfg.k8s_data_pvc or "-",
                 self.cfg.k8s_pull_secret or "-")
        stage = "api_config"
        api_error = ""
        try:
            base = self._api_base()
            if not base:
                raise RuntimeError("K8s 模式未检测到集群环境（KUBERNETES_SERVICE_HOST 或 AQA_K8S_API_URL 为空）")
            stage = "build_job"
            job = self.build_job_manifest(spec, name)
            timeout = job["spec"]["activeDeadlineSeconds"]
            for mount in task_mounts(spec):
                stage = f"prepare_mounts mount={mount.area}/{mount.relative}"
                mount.prepare()
            stage = "api_client"
            headers = self._headers()
            verify = self._verify_ssl()
            log.info("连接 K8s %s auth=%s custom_ca=%s timeout_s=%s",
                     context, "Authorization" in headers, isinstance(verify, str), timeout)
            async with httpx.AsyncClient(base_url=base, headers=headers, verify=verify, timeout=30.0) as client:
                stage = "build_secret"
                secret = self.build_secret_manifest(spec, name)
                stage = "create_secret"
                response = await client.post(f"/api/v1/namespaces/{ns}/secrets", json=secret)
                if response.status_code not in (200, 201):
                    api_error = _api_error(response)
                    raise RuntimeError(f"创建 K8s 临时 Secret 失败: HTTP {response.status_code}")
                # 只清理本次创建的 Secret，重复调度不能误删其他任务的 Secret。
                self._active[spec.task_id] = ref
                try:
                    log.info("已创建 K8s 临时 Secret %s", context)
                    stage = "create_job"
                    response = await client.post(f"/apis/batch/v1/namespaces/{ns}/jobs", json=job)
                    if response.status_code not in (200, 201):
                        api_error = _api_error(response)
                        raise RuntimeError(f"创建 K8s 沙箱 Job 失败: {api_error}")
                    log.info("已创建 K8s Job %s", context)
                    stage = "sandbox_started"
                    emit_task_event(spec.task_id, "sandbox_started", f"已创建一次性 K8s 沙箱 Job {ref}",
                                    {"container_ref": ref, "mode": "kubernetes"})
                    stage = "poll_job"
                    await self._wait_for_job(client, ns, name, context, timeout)
                    return ref
                finally:
                    self._active.pop(spec.task_id, None)
                    await _cleanup_secret(client, f"/api/v1/namespaces/{ns}/secrets/{name}-env", context)
        except Exception as exc:
            detail = api_error or type(exc).__name__
            if isinstance(exc, httpx.ConnectError):
                # HTTPX 会将 DNS、TCP 和证书错误统一包装为 ConnectError。
                cause = exc.__cause__
                if cause:
                    detail += f" cause={type(cause.__cause__ or cause.__context__ or cause).__name__}"
            log.error("K8s 沙箱失败 %s stage=%s error=%s", context, stage, detail)
            raise

    async def _wait_for_job(
        self, client: httpx.AsyncClient, ns: str, name: str, context: str, timeout: int,
    ) -> None:
        path = f"/apis/batch/v1/namespaces/{ns}/jobs/{name}"
        clock = asyncio.get_running_loop().time
        start = clock()
        previous = None
        next_log = start
        while clock() - start < timeout:
            response = await client.get(path)
            now = clock()
            status = (response.json().get("status") or {}) if response.status_code == 200 else None
            summary = _job_summary(status) if status is not None else _api_error(response)
            # 每 1.5 秒轮询，只在状态变化或持续等待一分钟时打印。
            if summary != previous or now >= next_log:
                level = logging.WARNING if status is None or status.get("failed") else logging.INFO
                log.log(level, "K8s Job 状态 %s elapsed_s=%.1f %s", context, now - start, summary)
                previous = summary
                next_log = now + 60
            if response.status_code == 404:
                raise RuntimeError(f"K8s 沙箱 Job {ns}/{name} 已删除")
            if status is not None:
                if status.get("succeeded", 0) >= 1:
                    return
                if status.get("failed", 0) >= 1:
                    raise RuntimeError(f"K8s 沙箱 Job {ns}/{name} 执行失败")
            await asyncio.sleep(1.5)
        log.error("K8s Job 超时 %s timeout_s=%s last_status=%s", context, timeout, previous)
        result = await client.delete(path, params={"propagationPolicy": "Background"})
        if result.status_code not in (200, 202, 204, 404):
            log.warning("删除超时 K8s Job 失败 %s %s", context, _api_error(result))
        raise RuntimeError(f"K8s 沙箱 Job {ns}/{name} 超时（{timeout}s）")

    async def cancel_task(self, task_id: str, container_ref: str) -> bool:
        base = self._api_base()
        if not base:
            return False
        ns, name = container_ref.split("/", 1) if "/" in container_ref else (self.cfg.k8s_namespace, _job_name(task_id))
        self._active.pop(task_id, None)
        async with httpx.AsyncClient(base_url=base, headers=self._headers(), verify=self._verify_ssl(), timeout=10.0) as client:
            r1 = await client.delete(f"/apis/batch/v1/namespaces/{ns}/jobs/{name}", params={"propagationPolicy": "Background"})
            await client.delete(f"/api/v1/namespaces/{ns}/secrets/{name}-env")
            return r1.status_code in (200, 202, 404)

    def health(self) -> dict[str, Any]:
        base = self._api_base()
        if not base:
            return {
                "mode": "kubernetes", "healthy": False, "namespace": self.cfg.k8s_namespace,
                "image": self.cfg.image, "active_jobs": len(self._active),
                "memory_limit": self.cfg.memory_limit, "cpu_limit": self.cfg.cpu_limit, "timeout_s": self.cfg.timeout_s,
                "error": "未配置 K8s 集群地址（KUBERNETES_SERVICE_HOST / AQA_K8S_API_URL）",
            }
        ok = False
        err = ""
        try:
            r = httpx.get(f"{base}/apis/batch/v1/namespaces/{self.cfg.k8s_namespace}/jobs?limit=1",
                          headers=self._headers(), verify=self._verify_ssl(), timeout=3.0)
            ok = r.status_code == 200
            if not ok:
                err = f"HTTP {r.status_code}: {r.text[:160]}"
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
        return {
            "mode": "kubernetes", "healthy": ok, "namespace": self.cfg.k8s_namespace,
            "image": self.cfg.image, "active_jobs": len(self._active),
            "memory_limit": self.cfg.memory_limit, "cpu_limit": self.cfg.cpu_limit, "timeout_s": self.cfg.timeout_s,
            "error": err,
        }
