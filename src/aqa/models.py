"""核心领域模型：测试点（事实来源）、脚本清单、运行结果、分诊与缺陷候选。

PoC 阶段以文件形式持久化（见 store.py），字段与 M1 的数据库表一一对应。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


def normalize_expectation_id(raw: Any) -> str:
    """将大模型常见的预期编号（如 EXP-01 / EXP_1 / exp-2 / E03 / 1）归一化为标准 E1、E2 格式。"""
    if raw is None or isinstance(raw, bool):
        raise ValueError("预期编号不能为空")
    s = str(raw).strip()
    if not s:
        raise ValueError("预期编号不能为空")
    digit_groups = re.findall(r"\d+", s)
    if digit_groups:
        return f"E{int(digit_groups[-1])}"
    alpha_only = re.sub(r"[^A-Za-z\u4e00-\u9fff]", "", s)
    if not alpha_only:
        raise ValueError(f"无效的预期编号: {raw!r}")
    m_letter = re.fullmatch(r"(?:exp(?:ectation)?|e)?[-_:\s]*([A-Za-z])", s, flags=re.IGNORECASE)
    if m_letter:
        return f"E{ord(m_letter.group(1).upper()) - ord('A') + 1}"
    digest_val = (int(hashlib.sha256(s.lower().encode("utf-8")).hexdigest()[:6], 16) % 900) + 100
    return f"E{digest_val}"


def normalize_test_point_id(raw: Any) -> str:
    """容忍测试点/用例编号的轻微前缀、分隔符或位数差异（如 TC-PROJ-01 / tp_proj_1 -> TP-PROJ-0001）。"""
    if raw is None or isinstance(raw, bool):
        raise ValueError("测试点编号不能为空")
    s = str(raw).strip()
    if not s:
        raise ValueError("测试点编号不能为空")
    if re.fullmatch(r"^TP-[A-Z0-9]+-\d{4,}$", s):
        return s
    m = re.fullmatch(r"^(?:TP|TC|CASE|TEST)[-_:\s]+([A-Za-z0-9_-]+?)[-_:\s]+(\d+)$", s, flags=re.IGNORECASE)
    if m:
        proj_tok = re.sub(r"[^A-Z0-9]", "", m.group(1).upper()) or "CASE"
        num_raw = m.group(2)
        num_padded = num_raw if len(num_raw) >= 4 else f"{int(num_raw):04d}"
        return f"TP-{proj_tok}-{num_padded}"
    m2 = re.fullmatch(r"^(?:TP|TC|CASE|TEST)[-_:\s]*(\d+)$", s, flags=re.IGNORECASE)
    if m2:
        num_raw = m2.group(1)
        num_padded = num_raw if len(num_raw) >= 4 else f"{int(num_raw):04d}"
        return f"TP-CASE-{num_padded}"
    m3 = re.fullmatch(r"^([A-Za-z][A-Za-z0-9_]{1,24})[-_](\d+)$", s)
    if m3:
        proj_tok = re.sub(r"[^A-Z0-9]", "", m3.group(1).upper()) or "CASE"
        num_raw = m3.group(2)
        num_padded = num_raw if len(num_raw) >= 4 else f"{int(num_raw):04d}"
        return f"TP-{proj_tok}-{num_padded}"
    return s


def normalize_business_rule_code(raw: Any) -> str:
    """将业务规则编号（如 BR-1 / br_01 / RULE-02）归一化为标准 BR-0001 格式。"""
    if raw is None or isinstance(raw, bool):
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    if re.fullmatch(r"^BR-\d{4,}$", s):
        return s
    m = re.fullmatch(r"^(?:BR|RULE|R)[-_:\s]*(\d+)$", s, flags=re.IGNORECASE)
    if m:
        num = int(m.group(1))
        return f"BR-{num:04d}"
    return s.upper()


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


class TestPointStatus(str, Enum):
    __test__ = False
    DRAFT = "draft"
    IN_REVIEW = "in_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    DEPRECATED = "deprecated"


class TestPointSource(str, Enum):
    __test__ = False
    PRD = "prd"
    DEFECT = "defect"
    EXPLORATION = "exploration"
    MANUAL = "manual"


CheckKind = Literal["api", "ui", "db", "permission"]
Priority = Literal["P0", "P1", "P2", "P3"]


class Expectation(BaseModel):
    """一条预期。审核通过后锁定，Agent 无权修改。"""

    id: str = Field(pattern=r"^E\d+$", description="预期编号，如 E1")
    check: CheckKind
    text: str = Field(min_length=2, description="自然语言描述的预期结果")
    key_values: list[str] = Field(
        default_factory=list,
        description="断言中必须出现的关键值（如 403、2020）。守护层据此校验脚本断言没有被放宽。",
    )

    @field_validator("id", mode="before")
    @classmethod
    def _normalize_id(cls, v: Any) -> str:
        return normalize_expectation_id(v)


class Trace(BaseModel):
    docs: list[str] = Field(default_factory=list, description="文档出处，如 docs/xx.md#3.2")
    code: list[str] = Field(default_factory=list, description="相关代码位置")
    defect: str | None = None


class TestPoint(BaseModel):
    __test__ = False
    id: str = Field(pattern=r"^TP-[A-Z0-9]+-\d{4,}$")
    project: str
    version: int = 1
    status: TestPointStatus = TestPointStatus.DRAFT
    source: TestPointSource = TestPointSource.PRD
    title: str
    feature: str = Field(default="", description="所属功能/模块")
    priority: Priority = "P1"
    kinds: list[CheckKind] = Field(default_factory=list)
    actor: str = Field(description="执行该测试点的账号别名，必须是项目里已登记的账号")
    preconditions: list[str] = Field(default_factory=list)
    steps: list[str] = Field(min_length=1)
    expectations: list[Expectation] = Field(min_length=1)
    trace: Trace = Field(default_factory=Trace)
    rationale: str = Field(default="", description="为什么要测这个点（风险、文档依据）")
    created_by: dict[str, str] = Field(default_factory=dict, description="task_id / model / workflow")
    created_at: datetime = Field(default_factory=utcnow)
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    review_note: str | None = None
    locked_hash: str | None = Field(default=None, description="审核通过时对预期计算的 SHA-256")

    @field_validator("id", mode="before")
    @classmethod
    def _normalize_tp_id(cls, v: Any) -> str:
        return normalize_test_point_id(v)

    @field_validator("expectations")
    @classmethod
    def _unique_expectation_ids(cls, v: list[Expectation]) -> list[Expectation]:
        ids = [e.id for e in v]
        if len(ids) != len(set(ids)):
            raise ValueError(f"预期编号重复: {ids}")
        return v

    def expectation_hash(self) -> str:
        payload = [e.model_dump(mode="json") for e in sorted(self.expectations, key=lambda e: e.id)]
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def is_locked(self) -> bool:
        return self.status == TestPointStatus.APPROVED and self.locked_hash is not None


class RequirementQuestion(BaseModel):
    """用例设计阶段产出的“需求疑问”：文档没写清、需 QA 或产品确认的点。"""

    id: str
    project: str
    question: str
    context: str = ""
    docs: list[str] = Field(default_factory=list)
    related_test_points: list[str] = Field(default_factory=list)
    created_by: dict[str, str] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)
    answer: str | None = None


class AssertionRef(BaseModel):
    expectation_id: str
    function: str
    line: int
    op: str
    expected: str


class ScriptManifest(BaseModel):
    test_point_id: str
    test_point_version: int
    version: int
    file: str
    assertions: list[AssertionRef]
    created_by: dict[str, str] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)
    parent_version: int | None = None
    change_reason: str | None = None


class TriageCategory(str, Enum):
    PRODUCT_DEFECT = "product_defect"
    SCRIPT_ISSUE = "script_issue"
    ENV_ISSUE = "env_issue"
    EXPECTATION_OUTDATED = "expectation_outdated"


class TestOutcome(BaseModel):
    __test__ = False
    nodeid: str
    test_point_id: str | None = None
    outcome: Literal["passed", "failed", "error", "skipped"]
    duration_s: float = 0.0
    message: str = ""
    expectation_results: list[dict] = Field(default_factory=list)
    cleanup_results: list[dict] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)


class RunRecord(BaseModel):
    id: str
    project: str
    kind: Literal["script_trial", "regression", "repro"]
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    files: list[str] = Field(default_factory=list)
    outcomes: list[TestOutcome] = Field(default_factory=list)
    exit_code: int | None = None
    task_id: str | None = None

    @property
    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for o in self.outcomes:
            out[o.outcome] = out.get(o.outcome, 0) + 1
        return out


class TriageRecord(BaseModel):
    id: str
    project: str
    run_id: str
    test_point_id: str
    category: TriageCategory
    reasoning: str
    healed: bool = False
    healed_script_version: int | None = None
    defect_id: str | None = None
    created_by: dict[str, str] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)


class DefectStatus(str, Enum):
    PENDING_REPRO = "pending_repro"
    PENDING_REVIEW = "pending_review"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    NOT_REPRODUCED = "not_reproduced"


class DefectCandidate(BaseModel):
    id: str
    project: str
    title: str
    test_point_id: str
    severity: Literal["critical", "major", "minor", "trivial"] = "major"
    steps: list[str]
    expected: str
    actual: str
    evidence: list[str] = Field(default_factory=list)
    source_run_id: str
    repro_run_ids: list[str] = Field(default_factory=list)
    repro_passed: int = 0
    status: DefectStatus = DefectStatus.PENDING_REPRO
    created_by: dict[str, str] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)
    reviewed_by: str | None = None
    review_note: str | None = None
