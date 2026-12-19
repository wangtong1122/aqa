"""Kubernetes 一次性 Job 沙箱驱动（零重型 K8s SDK 依赖，直接通过 httpx 调集群 REST API）。

沿用 data-agent/deploy/k8s/prod/ 的纵深防御规范：
- 仅在 `aqa-sandbox` 命名空间创建一次性 Secret（存本任务所需环境变量）+ batch/v1 Job；
- Pod 强安全上下文：runAsNonRoot=true、uid/gid 10000、readOnlyRootFilesystem=true、drop ALL、seccomp RuntimeDefault；
- `/tmp` 与 `/dev/shm` 使用 emptyDir 承接（支持 Playwright Chromium）；
- 轮询 Pod 就绪后实时拉取容器日志并转发 `@@AQA_EVENT@@` 到控制面 SSE；
- 任务完成、失败或取消时自动清理临时 Secret（取消/超时同时删除 Job 及其 Pod）。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path
from typing import Any

import httpx

from aqa.common import sandbox_resource_name
from aqa.db.session import database_url
from aqa.sandbox_driver.base import SandboxConfig, SandboxDriver, TaskLaunchSpec, parse_event_line

SA_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
_job_name = sandbox_resource_name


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
            "AQA_DATABASE_URL": database_url(),
            "AQA_PROXY_URL": spec.proxy_url or os.environ.get("AQA_PROXY_URL", "http://aqa-provider-proxy.aqa-control.svc.cluster.local:8790"),
            "AQA_SANDBOX": "1",
            "AQA_WORKER_STDOUT_EVENTS": "1",
            "TZ": os.environ.get("TZ", "UTC"),
        }
        for k, v in spec.secret_env.items():
            if v:
                data[k] = v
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
        if self.cfg.k8s_data_pvc:
            # API 与 Job 使用相同绝对路径，数据库内的附件引用和执行证据在 Pod 退出后仍可用。
            volumes.append({"name": "data", "persistentVolumeClaim": {"claimName": self.cfg.k8s_data_pvc}})
            for folder in ("storage", "workspace"):
                mounts.append({"name": "data", "mountPath": f"/data/{folder}", "subPath": folder})
            mounts.append({
                "name": "data", "mountPath": "/data/storage/_sources",
                "subPath": "storage/_sources", "readOnly": True,
            })
            for folder in ("config", "skills"):
                mounts.append({
                    "name": "data", "mountPath": f"/opt/aqa/{folder}", "subPath": folder, "readOnly": True,
                })
        else:
            # 兼容无持久盘的临时环境，根文件系统只读，仍需提供可写目录。
            for folder in ("storage", "workspace"):
                volumes.append({"name": folder, "emptyDir": {"sizeLimit": "2Gi"}})
                mounts.append({"name": folder, "mountPath": f"/data/{folder}"})
            if self.cfg.k8s_models_configmap:
                volumes.append({"name": "models-cfg", "configMap": {"name": self.cfg.k8s_models_configmap}})
                mounts.append({"name": "models-cfg", "mountPath": "/opt/aqa/config", "readOnly": True})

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
        from aqa.workflows import emit_task_event, event_bus

        base = self._api_base()
        if not base:
            raise RuntimeError("K8s 模式未检测到集群环境（KUBERNETES_SERVICE_HOST 或 AQA_K8S_API_URL 为空）")
        ns = self.cfg.k8s_namespace
        name = _job_name(spec.task_id)
        ref = f"{ns}/{name}"
        timeout = self.cfg.task_timeout(spec.workflow)
        async with httpx.AsyncClient(base_url=base, headers=self._headers(), verify=self._verify_ssl(), timeout=30.0) as client:
            # 只在本次请求成功创建 Secret 后接管清理，重复调度不能误删其他任务的 Secret。
            response = await client.post(f"/api/v1/namespaces/{ns}/secrets", json=self.build_secret_manifest(spec, name))
            if response.status_code not in (200, 201):
                raise RuntimeError(f"创建 K8s 临时 Secret 失败: HTTP {response.status_code}")
            self._active[spec.task_id] = ref
            try:
                job = self.build_job_manifest(spec, name)
                r_job = await client.post(f"/apis/batch/v1/namespaces/{ns}/jobs", json=job)
                if r_job.status_code not in (200, 201):
                    raise RuntimeError(f"创建 K8s 沙箱 Job 失败: HTTP {r_job.status_code} {r_job.text[:200]}")

                emit_task_event(spec.task_id, "sandbox_started", f"已创建一次性 K8s 沙箱 Job {ref}", {"container_ref": ref, "mode": "kubernetes"})
                seen_lines = 0
                deadline = asyncio.get_running_loop().time() + timeout
                while asyncio.get_running_loop().time() < deadline:
                    # 拉取关联 Pod 日志增量
                    pods_resp = await client.get(f"/api/v1/namespaces/{ns}/pods", params={"labelSelector": f"job-name={name}"})
                    if pods_resp.status_code == 200:
                        items = pods_resp.json().get("items") or []
                        if items:
                            pod_name = items[0]["metadata"]["name"]
                            log_resp = await client.get(f"/api/v1/namespaces/{ns}/pods/{pod_name}/log")
                            if log_resp.status_code == 200:
                                # Pod 日志接口每轮返回已有内容，跳过上轮读过的行，防止向订阅者重复转发进度。
                                lines = log_resp.text.splitlines()
                                for line in lines[seen_lines:]:
                                    ev = parse_event_line(line)
                                    if ev is not None:
                                        event_bus.publish(f"task:{spec.task_id}", ev)
                                seen_lines = len(lines)

                    jr = await client.get(f"/apis/batch/v1/namespaces/{ns}/jobs/{name}")
                    if jr.status_code == 404:
                        raise RuntimeError(f"K8s 沙箱 Job {ref} 已删除")
                    if jr.status_code == 200:
                        st = jr.json().get("status") or {}
                        if st.get("succeeded", 0) >= 1:
                            return ref
                        if st.get("failed", 0) >= 1:
                            raise RuntimeError(f"K8s 沙箱 Job {ref} 执行失败")
                    await asyncio.sleep(1.5)
                await client.delete(f"/apis/batch/v1/namespaces/{ns}/jobs/{name}", params={"propagationPolicy": "Background"})
                raise RuntimeError(f"K8s 沙箱 Job {ref} 超时（{timeout}s）")
            finally:
                self._active.pop(spec.task_id, None)
                # 无论成功或失败，立刻销毁一次性 Secret 避免密钥滞留集群
                with contextlib.suppress(Exception):
                    await client.delete(f"/api/v1/namespaces/{ns}/secrets/{name}-env")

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
