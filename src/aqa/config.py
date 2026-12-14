"""配置加载：项目配置（被测系统）与模型路由配置。

- 路径约定：AQA_HOME（默认仓库根目录）下的 config/ 与 workspace/。
- 密钥只从环境变量读取（*_env 字段），配置文件里不出现明文。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator


def aqa_home() -> Path:
    env = os.environ.get("AQA_HOME")
    if env:
        return Path(env).expanduser().resolve()
    # src/aqa/config.py -> 仓库根目录
    return Path(__file__).resolve().parents[2]


def config_dir() -> Path:
    return Path(os.environ.get("AQA_CONFIG_DIR", aqa_home() / "config")).resolve()


def workspace_root() -> Path:
    return Path(os.environ.get("AQA_WORKSPACE", aqa_home() / "workspace")).resolve()


# ---------------------------------------------------------------- 项目配置


class RepoConfig(BaseModel):
    name: str
    path: Path = Field(description="被测代码库的本地路径（PoC 用本地 clone；M1 改为平台只读 clone）")
    docs_dir: str = "docs"
    git_url: str | None = None


class DatabaseConfig(BaseModel):
    dsn_env: str = Field(description="只读账号 DSN 所在环境变量，如 mysql://ro:pw@host:3306/db")
    description: str = ""
    max_rows: int = 200


class Account(BaseModel):
    alias: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_\-]{1,40}$")
    role: str
    description: str = ""
    surface: str = Field(default="", description="默认适用端标识，如 admin_web / emp_h5")
    auth_override: dict[str, Any] | None = Field(
        default=None, description="可选账号级认证策略覆盖（如部分账号用 static_token）"
    )
    attributes: dict[str, Any] = Field(default_factory=dict, description="对 Agent 可见的非敏感属性")
    credentials: dict[str, str] = Field(
        default_factory=dict, description="敏感字段，值为 enc:v1:... 密文；对 Agent 永不可见"
    )

    def public_view(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "role": self.role,
            "surface": self.surface,
            "description": self.description,
            "attributes": self.attributes,
        }


class UiLoginStep(BaseModel):
    action: str = Field(pattern=r"^(goto|fill|click|check|press|wait_for|wait_url)$")
    target: str = Field(default="", description="URL / 选择器 / 文本")
    value: str = Field(default="", description="可用 {cred.xxx} / {attr.xxx} / {base.xxx} 占位")


class AuthConfig(BaseModel):
    strategy: str = Field(
        default="ai_auto",
        description="内置认证策略：ai_auto（默认AI自动识别页面登录）/ phone_test_mode / phone_sms / static_token / custom_plugin / json_login",
    )
    plugin: str | None = Field(
        default=None, description="项目鉴权插件 Python 文件（相对项目配置目录），实现 api_login / ui_login"
    )
    options: dict[str, Any] = Field(default_factory=dict)
    ui_login_steps: list[UiLoginStep] = Field(default_factory=list)


class EnvironmentConfig(BaseModel):
    base_urls: dict[str, str]
    allowed_hosts: list[str] = Field(default_factory=list, description="脚本允许访问的主机（出口白名单）")
    data_prefix: str = "[AQA-TEST]"
    default_headers: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = 20.0

    @model_validator(mode="after")
    def _fill_hosts(self) -> EnvironmentConfig:
        from urllib.parse import urlparse

        rewrite = os.environ.get("AQA_REWRITE_LOCALHOST", "").strip()
        if rewrite:
            self.base_urls = {
                k: v.replace("://127.0.0.1", f"://{rewrite}").replace("://localhost", f"://{rewrite}")
                for k, v in self.base_urls.items()
            }
            if rewrite not in self.allowed_hosts and self.allowed_hosts:
                self.allowed_hosts = [*self.allowed_hosts, rewrite]
        base_hosts = {urlparse(u).hostname or "" for u in self.base_urls.values()} - {""}
        if "localhost" in base_hosts:
            base_hosts.add("127.0.0.1")
        if "127.0.0.1" in base_hosts:
            base_hosts.add("localhost")
        self.allowed_hosts = list(dict.fromkeys([*self.allowed_hosts, *sorted(base_hosts)]))
        return self


class ProjectConfig(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9\-]{1,40}$")
    code: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,12}$", description="测试点编号前缀，如 FINOPS")
    name: str
    description: str = ""
    repos: list[RepoConfig]
    environment: EnvironmentConfig
    databases: dict[str, DatabaseConfig] = Field(default_factory=dict)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    accounts: list[Account] = Field(default_factory=list)
    knowledge_files: list[str] = Field(default_factory=list, description="项目知识库 Markdown（相对项目配置目录）")

    # 运行期注入
    config_path: Path | None = None

    @property
    def config_base(self) -> Path:
        return self.config_path.parent if self.config_path else config_dir() / "projects"

    def account(self, alias: str) -> Account:
        for a in self.accounts:
            if a.alias == alias:
                return a
        raise KeyError(f"项目 {self.id} 没有登记账号 {alias!r}，可用: {[a.alias for a in self.accounts]}")

    def resolve(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else (self.config_base / p).resolve()


def project_config_path(project_id: str) -> Path:
    base = config_dir() / "projects"
    for candidate in (base / f"{project_id}.yaml", base / project_id / "project.yaml"):
        if candidate.exists():
            return candidate
    raise FileNotFoundError(f"找不到项目配置: {base}/{project_id}.yaml 或 {base}/{project_id}/project.yaml")


def load_project(project_id: str) -> ProjectConfig:
    path = project_config_path(project_id)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg = ProjectConfig.model_validate(data)
    cfg.config_path = path
    for repo in cfg.repos:
        if not repo.path.is_absolute():
            repo.path = (path.parent / repo.path).resolve()
    return cfg


def save_project(cfg: ProjectConfig) -> None:
    assert cfg.config_path is not None
    data = cfg.model_dump(mode="json", exclude={"config_path"}, exclude_defaults=False)
    cfg.config_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


# ---------------------------------------------------------------- 工作流标识与模型路由

# 历史代号 -> 语义化工作流标识（用于兼容存量配置、环境变量与历史任务记录）
WORKFLOW_ALIASES: dict[str, str] = {
    "w0_import": "rule_extraction",
    "w1_design": "case_design",
    "w15_review": "case_review",
    "w2_script": "script_generation",
    "w3_run": "test_execution",
    "w3_triage": "failure_triage",
    "w3_regression": "regression_execution",
    "w4_exploration": "exploration",
}


def normalize_workflow(workflow: str) -> str:
    """将历史代号（如 w1_design）归一化为语义化工作流标识（如 case_design）。"""
    key = (workflow or "").strip()
    return WORKFLOW_ALIASES.get(key, key)


def workflow_query_values(workflow: str) -> list[str]:
    """返回某工作流对应的规范名与全部历史代号，用于查询兼容存量任务记录。"""
    norm = normalize_workflow(workflow)
    vals = [norm]
    for legacy, canonical in WORKFLOW_ALIASES.items():
        if canonical == norm and legacy not in vals:
            vals.append(legacy)
    return vals


def normalize_routes(routes: dict[str, str] | None) -> dict[str, str]:
    """将模型路由表中的历史代号归一化为语义化键；新键优先于旧代号。"""
    if not routes:
        return {}
    out: dict[str, str] = {}
    for k, v in routes.items():
        if k in WORKFLOW_ALIASES:
            out.setdefault(WORKFLOW_ALIASES[k], v)
    for k, v in routes.items():
        if k not in WORKFLOW_ALIASES:
            out[k] = v
    return out


_ROUTE_FALLBACKS: dict[str, tuple[str, ...]] = {
    "rule_extraction": ("case_design",),
    "case_import": ("case_design",),
    "case_review": ("case_design",),
    "exploration": ("case_design",),
    "ai_login": ("failure_triage",),
    "full_auto": ("case_design",),
}


class ModelsConfig(BaseModel):
    proxy: dict[str, Any] = Field(default_factory=dict)
    providers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    models: dict[str, dict[str, Any]]
    routes: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_routes(self) -> ModelsConfig:
        self.routes = normalize_routes(self.routes)
        return self

    def model_for(self, workflow: str, override: str | None = None) -> str:
        wf = normalize_workflow(workflow)
        alias = override or self.routes.get(wf)
        if not alias:
            for fb in _ROUTE_FALLBACKS.get(wf, ()):
                if self.routes.get(fb):
                    alias = self.routes[fb]
                    break
        if not alias:
            alias = self.routes.get("default")
        if not alias and self.models:
            alias = next(iter(self.models))
        if not alias:
            raise ValueError(f"工作流 {wf} 没有配置模型路由，且未指定 --model")
        if alias not in self.models:
            raise ValueError(f"模型别名 {alias!r} 未在 models 中定义，可用: {sorted(self.models)}")
        return alias


@lru_cache(maxsize=1)
def load_models() -> ModelsConfig:
    path = Path(os.environ.get("AQA_MODELS_CONFIG", config_dir() / "models.yaml"))
    if not path.exists():
        example = config_dir() / "models.example.yaml"
        if not example.exists():
            raise FileNotFoundError(f"找不到模型配置 {path}")
        path = example
    return ModelsConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _env_int(primary: str, legacy: str, default: int) -> int:
    raw = os.environ.get(primary) or (os.environ.get(legacy) if legacy else None)
    return int(raw) if raw else default


class RuntimeSettings(BaseModel):
    """Agent 运行器设置，全部来自环境变量。"""

    proxy_url: str = Field(default_factory=lambda: os.environ.get("AQA_PROXY_URL", "http://127.0.0.1:8790"))
    task_token_secret: str = Field(default_factory=lambda: os.environ.get("AQA_TASK_TOKEN_SECRET", ""))
    claude_cli_path: str | None = Field(default_factory=lambda: os.environ.get("AQA_CLAUDE_CLI_PATH") or None)
    max_turns_rule_extraction: int = Field(
        default_factory=lambda: _env_int("AQA_MAX_TURNS_RULE_EXTRACTION", "AQA_MAX_TURNS_W0", 240)
    )
    max_turns_case_design: int = Field(
        default_factory=lambda: _env_int("AQA_MAX_TURNS_CASE_DESIGN", "AQA_MAX_TURNS_W1", 260)
    )
    max_turns_case_review: int = Field(
        default_factory=lambda: _env_int("AQA_MAX_TURNS_CASE_REVIEW", "AQA_MAX_TURNS_W15", 200)
    )
    max_turns_script_generation: int = Field(
        default_factory=lambda: _env_int("AQA_MAX_TURNS_SCRIPT_GENERATION", "AQA_MAX_TURNS_W2", 220)
    )
    max_turns_failure_triage: int = Field(
        default_factory=lambda: _env_int("AQA_MAX_TURNS_FAILURE_TRIAGE", "AQA_MAX_TURNS_W3", 180)
    )
    max_turns_exploration: int = Field(
        default_factory=lambda: _env_int("AQA_MAX_TURNS_EXPLORATION", "AQA_MAX_TURNS_W4", 320)
    )
    script_max_rounds: int = Field(
        default_factory=lambda: _env_int("AQA_SCRIPT_MAX_ROUNDS", "AQA_W2_MAX_ROUNDS", 8)
    )
    script_idempotency_runs: int = Field(
        default_factory=lambda: _env_int("AQA_SCRIPT_IDEMPOTENCY_RUNS", "", 2)
    )
    repro_times: int = Field(default_factory=lambda: int(os.environ.get("AQA_REPRO_TIMES", "2")))
