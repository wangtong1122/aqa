"""沙箱沿用 AQA 平台库连接，业务库的只读账号由所属项目配置。"""

import os
import re

from aqa.db.session import database_environment
from aqa.sandbox_driver.base import TaskLaunchSpec

RUNTIME_SETTINGS = {
    "AQA_TASK_TOKEN_SECRET",
    "AQA_SECRET_KEY",
    "AQA_DISABLE_VIDEO",
    "AQA_KEEP_PASSED_VIDEO",
    "AQA_CALLBACK_BASE_URL",
    "AQA_CASE_DESIGN_CONCURRENCY",
    "AQA_EVIDENCE_SUBAGENTS",
}


def project_variable(name: str, project_id: str) -> bool:
    prefix = project_id.upper().replace("-", "_") + "_"
    return bool(
        re.fullmatch(r"AQA_(?:DB_[A-Z0-9_]+_DSN|SUT_[A-Z0-9_]+)", name)
        or (
            name.startswith(prefix) and not name.startswith("AQA_") and re.fullmatch(r"[A-Z][A-Z0-9_]+", name)
        )
    )


def project_secret(project_id: str, name: str) -> str:
    """只转发项目明确引用的外部凭据，不接受任意 Worker 环境变量。"""
    if not project_variable(name, project_id):
        raise ValueError("项目变量必须使用项目专属前缀、AQA_DB_<名称>_DSN 或 AQA_SUT_ 前缀")
    prefix = project_id.upper().replace("-", "_")
    # 共享 Worker 上的通用变量按项目取值，禁止用同名变量读取其他项目凭据。
    if name.startswith("AQA_"):
        return os.getenv(f"AQA_SUT_{prefix}__{name}", "")
    if name.endswith(("_DSN", "_AES_KEY")):
        return os.getenv(name, "")
    return os.getenv(f"AQA_SUT_{prefix}__{name}", "")


def sandbox_environment(spec: TaskLaunchSpec) -> dict[str, str]:
    if any(k not in RUNTIME_SETTINGS and not project_variable(k, spec.project_id) for k in spec.secret_env):
        raise ValueError("沙箱环境变量未获授权")
    return {
        **spec.secret_env,
        **database_environment(),
        "AQA_SANDBOX_PROJECT_ID": spec.project_id,
        "AQA_SANDBOX_TASK_ID": spec.task_id,
        "AQA_SANDBOX_MODELS": spec.models,
    }
