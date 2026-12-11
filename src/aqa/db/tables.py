"""AQA v2 平台数据库表模型（项目 -> 版本 -> 需求 三级主轴）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from aqa.db.session import Base


def _uuid() -> str:
    return uuid.uuid4().hex


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- 用户与项目隔离


class UserRow(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(24), default="qa")  # admin | qa | viewer
    password_hash: Mapped[str] = mapped_column(String(256))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ProjectRow(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # slug，如 finops / worknumber
    code: Mapped[str] = mapped_column(String(24), unique=True)  # 用例编号前缀，如 FINOPS
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(Text, default="")
    data_prefix: Mapped[str] = mapped_column(String(64), default="[AQA-TEST]")
    default_auth: Mapped[dict] = mapped_column(JSON, default=dict)  # {strategy, plugin, options, ui_login_steps}
    default_headers: Mapped[dict] = mapped_column(JSON, default=dict)
    allowed_hosts: Mapped[list] = mapped_column(JSON, default=list)
    timeout_s: Mapped[float] = mapped_column(Float, default=20.0)
    auto_confirm_repro_defect: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class ProjectMemberRow(Base):
    __tablename__ = "project_members"
    __table_args__ = (UniqueConstraint("project_id", "user_id", name="uq_project_member"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(24), default="qa")  # owner | qa | viewer


class AppSurfaceRow(Base):
    """项目下的“端”配置：支持多端多代码仓库（如企管端、员工端、H5、网关 API）。"""

    __tablename__ = "app_surfaces"
    __table_args__ = (UniqueConstraint("project_id", "code", name="uq_project_surface_code"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(48))  # web | h5 | api | admin_web | emp_h5
    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(24), default="web")  # web | h5 | api | miniapp
    base_url: Mapped[str] = mapped_column(String(512), default="")
    repo_name: Mapped[str] = mapped_column(String(128), default="")
    repo_path: Mapped[str] = mapped_column(String(512), default="")
    repo_git_url: Mapped[str] = mapped_column(String(512), default="")
    repo_branch: Mapped[str] = mapped_column(String(128), default="main")
    docs_dir: Mapped[str] = mapped_column(String(128), default="docs")
    default_auth: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class ProjectAccountRow(Base):
    """项目测试账号（账号 A / B / C...），凭证 AES-GCM 加密保存。"""

    __tablename__ = "project_accounts"
    __table_args__ = (UniqueConstraint("project_id", "alias", name="uq_project_account_alias"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    alias: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(64), default="USER")
    surface_code: Mapped[str] = mapped_column(String(48), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    auth_override: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    attributes: Mapped[dict] = mapped_column(JSON, default=dict)
    credentials_encrypted: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ProjectRepoRow(Base):
    """项目关联的多个代码仓库（支持微服务多仓、前后端多仓、文档库，无需伪造系统入口）。"""

    __tablename__ = "project_repos"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    repo_type: Mapped[str] = mapped_column(String(24), default="backend")  # backend | frontend | fullstack | docs | other
    local_path: Mapped[str] = mapped_column(String(512), default="")
    git_url: Mapped[str] = mapped_column(String(512), default="")
    branch: Mapped[str] = mapped_column(String(128), default="main")
    docs_dir: Mapped[str] = mapped_column(String(128), default="docs")
    surface_code: Mapped[str] = mapped_column(String(48), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ProjectDatabaseRow(Base):
    __tablename__ = "project_databases"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_project_db_name"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    db_type: Mapped[str] = mapped_column(String(24), default="mysql")  # mysql | postgres
    host: Mapped[str] = mapped_column(String(256), default="")
    port: Mapped[int] = mapped_column(Integer, default=3306)
    database: Mapped[str] = mapped_column(String(128), default="")
    username: Mapped[str] = mapped_column(String(128), default="")
    password_encrypted: Mapped[str] = mapped_column(Text, default="")
    dsn_encrypted: Mapped[str] = mapped_column(Text, default="")
    dsn_env: Mapped[str] = mapped_column(String(128), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    max_rows: Mapped[int] = mapped_column(Integer, default=200)


class SurfaceContractRow(Base):
    """端间契约表：显式描述跨端交互关系（如 企管端 -> 员工端 共享的接口与数据表）。"""

    __tablename__ = "surface_contracts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    source_surface: Mapped[str] = mapped_column(String(48))
    target_surface: Mapped[str] = mapped_column(String(48))
    shared_apis: Mapped[list] = mapped_column(JSON, default=list)
    shared_tables: Mapped[list] = mapped_column(JSON, default=list)
    description: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


# ---------------------------------------------------------------- 业务规则与知识库


class BusinessRuleRow(Base):
    __tablename__ = "business_rules"
    __table_args__ = (UniqueConstraint("project_id", "code", name="uq_project_rule_code"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(48))  # BR-0001
    title: Mapped[str] = mapped_column(String(200))
    module: Mapped[str] = mapped_column(String(128), default="")
    surface_code: Mapped[str] = mapped_column(String(48), default="")
    category: Mapped[str] = mapped_column(String(48), default="business")  # business|permission|calc|state|validation|integration|security
    content: Mapped[str] = mapped_column(Text)
    trace: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(24), default="active")  # active | disabled
    source: Mapped[str] = mapped_column(String(24), default="manual")  # manual | import | code_scan
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class KnowledgeDocRow(Base):
    __tablename__ = "knowledge_docs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(48), default="domain")  # domain|history_req|prototype|design|history_case|history_defect|code_scan
    content_md: Mapped[str] = mapped_column(Text, default="")
    source_file: Mapped[str] = mapped_column(String(512), default="")
    updated_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


# ---------------------------------------------------------------- 版本与需求


class VersionRow(Base):
    __tablename__ = "versions"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_project_version_name"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))  # 如 v2.3.0 / 2026-S12
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="active")  # active | released | archived
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class RequirementRow(Base):
    __tablename__ = "requirements"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(48), default="")
    title: Mapped[str] = mapped_column(String(256))
    summary: Mapped[str] = mapped_column(Text, default="")
    acceptance_criteria_md: Mapped[str] = mapped_column(Text, default="")
    repo_doc_paths: Mapped[list] = mapped_column(JSON, default=list)  # 可选关联仓库 docs/ 路径
    status: Mapped[str] = mapped_column(String(24), default="active")  # draft | active | archived
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class RequirementFileRow(Base):
    __tablename__ = "requirement_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    requirement_id: Mapped[str] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(256))
    file_role: Mapped[str] = mapped_column(String(32), default="prd")  # prd | prototype | design | other
    ext: Mapped[str] = mapped_column(String(16))
    content_type: Mapped[str] = mapped_column(String(128), default="")
    storage_path: Mapped[str] = mapped_column(String(512))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    parsed_md: Mapped[str] = mapped_column(Text, default="")
    parse_status: Mapped[str] = mapped_column(String(24), default="parsed")  # parsed | partial | failed
    parse_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


# ---------------------------------------------------------------- 用例、评审与脚本


class ReviewChecklistRow(Base):
    """自定义用例评审规则与检查清单（写入 AI 用例评审 Prompt）。"""

    __tablename__ = "review_checklists"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(Text, default="")
    prompt_instructions: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[list] = mapped_column(JSON, default=list)  # [{id, title, rule, severity: blocking|advisory, enabled}]
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class TestCaseRow(Base):
    __tablename__ = "test_cases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    code: Mapped[str] = mapped_column(String(48), index=True)  # TP-FINOPS-0001
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(300))
    module: Mapped[str] = mapped_column(String(128), default="")
    dimension: Mapped[str] = mapped_column(String(32), default="functional")  # functional|ux|unit|security|integration
    priority: Mapped[str] = mapped_column(String(8), default="P1")  # P0|P1|P2|P3
    kinds: Mapped[list] = mapped_column(JSON, default=list)  # [api, ui, db, permission]
    surfaces: Mapped[list] = mapped_column(JSON, default=list)  # [admin_web, emp_h5]
    actor: Mapped[str] = mapped_column(String(64), default="")
    actors: Mapped[list] = mapped_column(JSON, default=list)
    preconditions: Mapped[list] = mapped_column(JSON, default=list)
    setup_steps: Mapped[list] = mapped_column(JSON, default=list)
    steps: Mapped[list] = mapped_column(JSON, default=list)
    teardown_steps: Mapped[list] = mapped_column(JSON, default=list)
    expectations: Mapped[list] = mapped_column(JSON, default=list)  # [{id, check, text, key_values}]
    rule_ids: Mapped[list] = mapped_column(JSON, default=list)
    trace: Mapped[dict] = mapped_column(JSON, default=dict)
    rationale: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="in_review")  # draft|in_review|approved|rejected|rule_changed|deprecated
    in_regression: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    regression_kind: Mapped[str] = mapped_column(String(16), default="api")  # api | ui
    version: Mapped[int] = mapped_column(Integer, default=1)
    locked_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    review_feedback: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[dict] = mapped_column(JSON, default=dict)
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class TestReviewRow(Base):
    __tablename__ = "test_reviews"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True, index=True)
    checklist_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("review_checklists.id", ondelete="SET NULL"), nullable=True)
    model: Mapped[str] = mapped_column(String(64), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[list] = mapped_column(JSON, default=list)  # [{test_case_id, verdict, issues, suggestion}]
    missing_scenarios: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="completed")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TestScriptRow(Base):
    __tablename__ = "test_scripts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    test_case_id: Mapped[str] = mapped_column(String(36), ForeignKey("test_cases.id", ondelete="CASCADE"), index=True)
    test_case_version: Mapped[int] = mapped_column(Integer, default=1)
    kind: Mapped[str] = mapped_column(String(24), default="executable")  # executable | regression_api
    version: Mapped[int] = mapped_column(Integer, default=1)
    filename: Mapped[str] = mapped_column(String(200))
    source_code: Mapped[str] = mapped_column(Text)
    assertions: Mapped[list] = mapped_column(JSON, default=list)
    verification_status: Mapped[str] = mapped_column(String(24), default="passed")  # passed | product_defect | unverified
    verification_note: Mapped[str] = mapped_column(Text, default="")
    change_reason: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


# ---------------------------------------------------------------- 执行、缺陷与进化


class TestRunRow(Base):
    __tablename__ = "test_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(24), default="requirement")  # requirement | regression | repro | trial
    scope: Mapped[dict] = mapped_column(JSON, default=dict)  # {requirement_ids, test_case_ids}
    status: Mapped[str] = mapped_column(String(24), default="running")  # queued|running|completed|failed
    model: Mapped[str] = mapped_column(String(64), default="")
    summary: Mapped[dict] = mapped_column(JSON, default=dict)  # {total, passed, failed, error, skipped}
    triggered_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TestResultRow(Base):
    __tablename__ = "test_results"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), index=True)
    test_case_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True, index=True)
    test_case_code: Mapped[str] = mapped_column(String(48), default="")
    script_version: Mapped[int] = mapped_column(Integer, default=1)
    outcome: Mapped[str] = mapped_column(String(16))  # passed | failed | error | skipped
    duration_s: Mapped[float] = mapped_column(Float, default=0.0)
    expectation_results: Mapped[list] = mapped_column(JSON, default=list)
    cleanup_results: Mapped[list] = mapped_column(JSON, default=list)
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    error_message: Mapped[str] = mapped_column(Text, default="")
    diagnosis_category: Mapped[str] = mapped_column(String(32), default="")  # product_defect|script_issue|env_issue|expectation_outdated
    diagnosis_reasoning: Mapped[str] = mapped_column(Text, default="")
    healed_script_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class DefectRow(Base):
    __tablename__ = "defects"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    code: Mapped[str] = mapped_column(String(48), index=True)  # DEF-0001
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True)
    test_case_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True)
    source_run_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(300))
    severity: Mapped[str] = mapped_column(String(24), default="major")  # critical(致命)|major(严重)|minor(一般)|trivial(提示)
    defect_type: Mapped[str] = mapped_column(String(64), default="其他")
    status: Mapped[str] = mapped_column(String(24), default="pending_confirm")  # pending_confirm|open(未修复)|closed(关闭)|rejected_fp(误报)
    steps: Mapped[list] = mapped_column(JSON, default=list)
    expected: Mapped[str] = mapped_column(Text, default="")
    actual: Mapped[str] = mapped_column(Text, default="")
    root_cause: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    repro_count: Mapped[int] = mapped_column(Integer, default=0)
    repro_total: Mapped[int] = mapped_column(Integer, default=0)
    source_kind: Mapped[str] = mapped_column(String(24), default="executable")  # executable|regression|exploration|manual|spec_conflict
    created_by: Mapped[dict] = mapped_column(JSON, default=dict)
    confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    closed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    review_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class DefectPatternRow(Base):
    """质量进化中心：缺陷模式库（历史错题本，反哺用例生成与评审清单）。"""

    __tablename__ = "defect_patterns"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    defect_type: Mapped[str] = mapped_column(String(64), default="其他")
    severity: Mapped[str] = mapped_column(String(24), default="major")
    symptom: Mapped[str] = mapped_column(Text, default="")
    root_cause_pattern: Mapped[str] = mapped_column(Text, default="")
    prevention_rule: Mapped[str] = mapped_column(Text, default="")
    occurrence_count: Mapped[int] = mapped_column(Integer, default=1)
    linked_defect_ids: Mapped[list] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class ReleaseDecisionRow(Base):
    """质量进化中心：版本发布门禁检查清单与历史决策。"""

    __tablename__ = "release_decisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    decision: Mapped[str] = mapped_column(String(16))  # ALLOW | WARN | BLOCK
    quality_score: Mapped[float] = mapped_column(Float, default=0.0)
    checklist: Mapped[list] = mapped_column(JSON, default=list)
    blocking_defect_ids: Mapped[list] = mapped_column(JSON, default=list)
    summary: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


# ---------------------------------------------------------------- 报告与后台任务


class ReportTemplateRow(Base):
    __tablename__ = "report_templates"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(Text, default="")
    template_md: Mapped[str] = mapped_column(Text)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class TestReportRow(Base):
    __tablename__ = "test_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    template_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("report_templates.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(256))
    content_md: Mapped[str] = mapped_column(Text)
    content_html: Mapped[str] = mapped_column(Text)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AgentTaskRow(Base):
    __tablename__ = "agent_tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("versions.id", ondelete="SET NULL"), nullable=True)
    workflow: Mapped[str] = mapped_column(String(32))  # rule_extraction|case_design|case_review|script_generation|test_execution|exploration
    status: Mapped[str] = mapped_column(String(24), default="queued")  # queued|running|completed|failed
    model: Mapped[str] = mapped_column(String(64), default="")
    execution_mode: Mapped[str] = mapped_column(String(24), default="local")  # local | docker | kubernetes
    container_ref: Mapped[str] = mapped_column(String(128), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    events: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExplorationSessionRow(Base):
    """AI 自主探索测试会话（含步进截图时间线、访问路由、发现缺陷与沉淀用例）。"""

    __tablename__ = "exploration_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[str] = mapped_column(String(36), ForeignKey("versions.id", ondelete="CASCADE"), index=True)
    requirement_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(200))
    charter: Mapped[str] = mapped_column(Text)
    persona: Mapped[str] = mapped_column(String(48), default="security_auditor")  # security_auditor|boundary_breaker|flow_walker|ux_inspector|cross_surface
    surface_code: Mapped[str] = mapped_column(String(48), default="web")
    actor: Mapped[str] = mapped_column(String(64), default="")
    start_path: Mapped[str] = mapped_column(String(256), default="/")
    max_steps: Mapped[int] = mapped_column(Integer, default=20)
    allow_destructive: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(24), default="running")  # running | completed | failed
    model: Mapped[str] = mapped_column(String(64), default="")
    task_id: Mapped[str] = mapped_column(String(36), default="")
    steps_executed: Mapped[int] = mapped_column(Integer, default=0)
    pages_visited: Mapped[list] = mapped_column(JSON, default=list)
    step_logs: Mapped[list] = mapped_column(JSON, default=list)
    defect_ids: Mapped[list] = mapped_column(JSON, default=list)
    test_case_ids: Mapped[list] = mapped_column(JSON, default=list)
    summary: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
