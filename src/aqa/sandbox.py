"""加固 Docker 沙箱构建与运行器（PoC 本地开发用；M1 对应 K8s Job 驱动）。

沿用 data-agent coding-runtime 的安全基线：
- 非 root 固定身份 10000:10000
- 只读根文件系统（--read-only）+ 去掉全部 Linux capabilities（--cap-drop=ALL）+ no-new-privileges
- 被测代码库与配置以只读卷挂载（:ro）；只把 workspace 目录设为可写
- 环境变量按最小白名单传入，控制面/宿主敏感变量不进容器
"""

from __future__ import annotations

import os
import subprocess

from aqa.config import aqa_home, config_dir, load_project, workspace_root

DEFAULT_IMAGE = "aqa-v2-sandbox:latest"


def build_sandbox_image(image: str = DEFAULT_IMAGE, no_cache: bool = False) -> int:
    root = aqa_home()
    cmd = [
        "docker",
        "build",
        "-f",
        str(root / "sandbox" / "Dockerfile"),
        "-t",
        image,
        *(["--no-cache"] if no_cache else []),
        str(root),
    ]
    return subprocess.call(cmd)


def run_in_sandbox(
    project_id: str,
    aqa_args: list[str],
    *,
    image: str = DEFAULT_IMAGE,
    proxy_url: str | None = None,
    memory: str = "2g",
    cpus: str = "2",
) -> int:
    """在加固 Docker 沙箱内执行 `aqa <aqa_args>`。"""
    project = load_project(project_id)
    root = aqa_home()
    ws = workspace_root()
    ws.mkdir(parents=True, exist_ok=True)
    cfg_dir = config_dir()

    # 宿主机访问容器外的 Proxy 或被测服务时，把 127.0.0.1/localhost 自动改写为 host.docker.internal
    raw_proxy = proxy_url or os.environ.get("AQA_PROXY_URL", "http://127.0.0.1:8790")
    container_proxy = raw_proxy.replace("://127.0.0.1", "://host.docker.internal").replace(
        "://localhost", "://host.docker.internal"
    )

    cmd = [
        "docker", "run", "--rm",
        "--user", "10000:10000",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt", "no-new-privileges:true",
        "--memory", memory,
        "--cpus", cpus,
        "--shm-size", "1g",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g",
        "--add-host", "host.docker.internal:host-gateway",
        "-v", f"{cfg_dir}:/opt/aqa/config:ro",
        "-v", f"{ws}:/opt/aqa/workspace:rw",
        "-v", f"{root / 'skills'}:/opt/aqa/skills:ro",
    ]

    # 以原路径（或约定路径）只读挂载被测代码库，保证项目配置中的路径在容器内一致
    for repo in project.repos:
        if repo.path.exists():
            cmd += ["-v", f"{repo.path}:{repo.path}:ro"]

    env_pass: dict[str, str] = {
        "AQA_HOME": "/opt/aqa",
        "AQA_CONFIG_DIR": "/opt/aqa/config",
        "AQA_WORKSPACE": "/opt/aqa/workspace",
        "AQA_PROXY_URL": container_proxy,
        "AQA_REWRITE_LOCALHOST": "host.docker.internal",
        "TZ": os.environ.get("TZ", "Asia/Shanghai"),
    }
    # 传递任务 token 密钥、凭证主密钥、只读库 DSN 和鉴权插件引用的环境变量
    needed_envs = {"AQA_TASK_TOKEN_SECRET", "AQA_SECRET_KEY"}
    needed_envs.update(db.dsn_env for db in project.databases.values())
    needed_envs.update(v for k, v in project.auth.options.items() if k.endswith("_env") and isinstance(v, str))
    for k in sorted(needed_envs):
        if k in os.environ:
            val = os.environ[k]
            if k.endswith("_DSN"):
                val = val.replace("@127.0.0.1", "@host.docker.internal").replace("@localhost", "@host.docker.internal")
            env_pass[k] = val

    for k, v in env_pass.items():
        cmd += ["-e", f"{k}={v}"]

    cmd += [image, *aqa_args]
    return subprocess.call(cmd)
