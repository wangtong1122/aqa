"""配置加载：项目运行配置（被测系统）、模型路由配置与环境变量运行参数。

- 路径约定：`AQA_HOME`（默认仓库根目录）下的 `config/` 与 `workspace/`；
- 运行器环境变量统一交由 `pydantic-settings`（`BaseSettings`）校验与读取；
- 敏感密钥一律通过环境变量或加密字段（`enc:v1:...`）传入，配置文件中不保留明文。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aqa.common import rewrite_loopback_url
from aqa.project_skills import SkillSet


def aqa_home() -> Path:
    """返回平台根目录（优先 `AQA_HOME`，默认推导为 `src/aqa/config.py` 上两级）。"""
    env = os.environ.get("AQA_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def config_dir() -> Path:
    """返回配置文件目录（默认 `<AQA_HOME>/config`）。"""
    return Path(os.environ.get("AQA_CONFIG_DIR", aqa_home() / "config")).resolve()


def workspace_root() -> Path:
    """返回运行期工作空间根目录（存放会话、执行证据与上下文缓存）。"""
    return Path(os.environ.get("AQA_WORKSPACE", aqa_home() / "workspace")).resolve()


# ---------------------------------------------------------------- 项目配置


class RepoConfig(BaseModel):
    """被测代码仓库配置。"""

    name: str
    path: Path = Field(description="被测代码库的本地只读路径")
    docs_dir: str = "docs"
    git_url: str | None = None


class DatabaseConfig(BaseModel):
    """被测项目只读 MySQL 数据库配置。"""

    dsn_env: str = Field(description="只读账号 DSN 所在环境变量，如 mysql+pymysql://ro:pw@host:3306/db")
    description: str = ""
    max_rows: int = 200


class Account(BaseModel):
    """被测系统托管测试账号（敏感凭证加密存储，对 Agent 永不可见）。"""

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
        """返回剥离敏感凭证后的公开视图（可安全暴露给 Agent）。"""
        return {
            "alias": self.alias,
            "role": self.role,
            "surface": self.surface,
            "description": self.description,
            "attributes": self.attributes,
        }


class UiLoginStep(BaseModel):
    """声明式 UI 登录步骤（供手动策略使用）。"""

    action: str = Field(pattern=r"^(goto|fill|click|check|press|wait_for|wait_url)$")
    target: str = Field(default="", description="URL / 选择器 / 文本")
    value: str = Field(default="", description="可用 {cred.xxx} / {attr.xxx} / {base.xxx} 占位")


class AuthConfig(BaseModel):
    """项目或账号级认证策略配置。"""

    strategy: str = Field(
        default="ai_auto",
        description="内置认证策略：ai_auto（默认）/ phone_test_mode / phone_sms / static_token / custom_plugin / json_login",
    )
    plugin: str | None = Field(
        default=None, description="项目鉴权插件 Python 文件路径，实现 api_login / ui_login"
    )
    options: dict[str, Any] = Field(default_factory=dict)
    ui_login_steps: list[UiLoginStep] = Field(default_factory=list)


class EnvironmentConfig(BaseModel):
    """被测环境入口、出口白名单与全局请求参数。"""

    base_urls: dict[str, str]
    allowed_hosts: list[str] = Field(default_factory=list, description="脚本允许访问的主机（出口白名单）")
    data_prefix: str = "[AQA-TEST]"
    default_headers: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = 20.0

    @model_validator(mode="after")
    def _fill_hosts(self) -> EnvironmentConfig:
        # 容器沙箱内通过 AQA_REWRITE_LOCALHOST=host.docker.internal 将回环地址指向宿主机
        rewrite = os.environ.get("AQA_REWRITE_LOCALHOST", "").strip()
        if rewrite:
            self.base_urls = {k: rewrite_loopback_url(v, rewrite) for k, v in self.base_urls.items()}
            if rewrite not in self.allowed_hosts and self.allowed_hosts:
                self.allowed_hosts = [*self.allowed_hosts, rewrite]

        base_hosts = {urlparse(u).hostname or "" for u in self.base_urls.values()} - {""}
        if "localhost" in base_hosts or "127.0.0.1" in base_hosts:
            base_hosts.update({"localhost", "127.0.0.1"})
        self.allowed_hosts = list(dict.fromkeys([*self.allowed_hosts, *sorted(base_hosts)]))
        return self


# API 与沙箱共用约束，避免项目创建成功却在执行时校验失败。
ProjectId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9\-]{1,60}$")]
ProjectCode = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9]{1,16}$")]


class ProjectConfig(BaseModel):
    """运行时聚合的单个被测项目完整配置（由 `build_project_config` 或 YAML 加载）。"""

    id: ProjectId
    code: ProjectCode
    name: str
    description: str = ""
    repos: list[RepoConfig]
    environment: EnvironmentConfig
    databases: dict[str, DatabaseConfig] = Field(default_factory=dict)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    accounts: list[Account] = Field(default_factory=list)
    agent_skills: SkillSet = Field(default_factory=SkillSet, exclude=True)
    knowledge_files: list[str] = Field(default_factory=list, description="可选知识库 Markdown 路径")

    # 运行期注入的源配置文件路径
    config_path: Path | None = None

    @property
    def config_base(self) -> Path:
        return self.config_path.parent if self.config_path else config_dir() / "projects"

    def account(self, alias: str) -> Account:
        """按别名查找已登记测试账号；不存在时抛出 `KeyError`。"""
        for a in self.accounts:
            if a.alias == alias:
                return a
        raise KeyError(f"项目 {self.id} 没有登记账号 {alias!r}，可用: {[a.alias for a in self.accounts]}")

    def resolve(self, rel: str) -> Path:
        """将相对路径解析为基于项目配置目录的绝对路径。"""
        p = Path(rel)
        return p if p.is_absolute() else (self.config_base / p).resolve()


def project_config_path(project_id: str, cfg_dir: Path | None = None) -> Path:
    """查找项目 YAML 配置文件路径（供 pytest 子进程临时配置目录与单测复用）。"""
    base = (cfg_dir.resolve() if cfg_dir is not None else config_dir()) / "projects"
    for candidate in (base / f"{project_id}.yaml", base / project_id / "project.yaml"):
        if candidate.exists():
            return candidate
    raise FileNotFoundError(f"找不到项目配置: {base}/{project_id}.yaml 或 {base}/{project_id}/project.yaml")


def load_project(project_id: str, cfg_dir: Path | None = None) -> ProjectConfig:
    """从配置目录加载并校验 `ProjectConfig`，自动将相对仓库路径转为绝对路径。"""
    path = project_config_path(project_id, cfg_dir=cfg_dir)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg = ProjectConfig.model_validate(data)
    cfg.config_path = path
    for repo in cfg.repos:
        if not repo.path.is_absolute():
            repo.path = (path.parent / repo.path).resolve()
    return cfg


# ---------------------------------------------------------------- 模型路由配置

# 各工作流未显式配置路由时的回退顺序
_ROUTE_FALLBACKS: dict[str, tuple[str, ...]] = {
    "rule_extraction": ("case_design",),
    "case_import": ("case_design",),
    "case_review": ("case_design",),
    "exploration": ("case_design",),
    "ai_login": ("failure_triage",),
    "full_auto": ("case_design",),
}


def normalize_workflow(workflow: str) -> str:
    """规范化工作流标识（去除首尾空白）。"""
    return (workflow or "").strip()


class ModelsConfig(BaseModel):
    """平台模型供应商、模型别名与工作流路由配置。"""

    proxy: dict[str, Any] = Field(default_factory=dict)
    providers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    models: dict[str, dict[str, Any]]
    routes: dict[str, str] = Field(default_factory=dict)

    def model_for(self, workflow: str, override: str | None = None) -> str:
        """按“显式覆盖 > 工作流路由 > 环节回退 > default > 首个模型”解析模型别名。"""
        if not self.models:
            raise ValueError("尚未配置模型，请管理员先在「AI 模型」页面添加模型")
        wf = normalize_workflow(workflow)
        alias = (override or "").strip() or self.routes.get(wf)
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
            raise ValueError(f"工作流 {wf} 没有配置模型路由，且未指定模型别名")
        if alias not in self.models:
            raise ValueError(f"模型别名 {alias!r} 未在 models 中定义，可用: {sorted(self.models)}")
        return alias


def load_models() -> ModelsConfig:
    """控制面按次读取主库，沙箱仅使用本次派发的模型路由及非敏感元数据。"""
    from aqa.db.model_configs import read_models
    from aqa.db.session import session_scope

    if os.getenv("AQA_SANDBOX") == "1":
        return ModelsConfig.model_validate_json(os.environ["AQA_SANDBOX_MODELS"])
    with session_scope() as db:
        return read_models(db)


# ---------------------------------------------------------------- 运行器环境变量设置


class RuntimeSettings(BaseSettings):
    """Agent 运行器环境变量配置（由 `pydantic-settings` 自动读取 `AQA_*` 前缀）。"""

    model_config = SettingsConfigDict(env_prefix="AQA_", extra="ignore")

    proxy_url: str = "http://127.0.0.1:4810/proxy"
    task_token_secret: str = ""
    claude_cli_path: str | None = None
    max_turns_rule_extraction: int = 240
    max_turns_case_design: int = 260
    case_design_concurrency: int = Field(default=3, ge=1, le=4)
    evidence_subagents: int = Field(default=2, ge=0, le=2)
    max_turns_case_review: int = 200
    max_turns_script_generation: int = 220
    max_turns_failure_triage: int = 180
    max_turns_exploration: int = 320
    script_max_rounds: int = 8
    script_idempotency_runs: int = 2
    repro_times: int = 2

    @field_validator("claude_cli_path", mode="before")
    @classmethod
    def _empty_str_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value
