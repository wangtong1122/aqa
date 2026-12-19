"""项目规范只接受 Markdown 文本。文件名由平台生成，用户无需了解 SDK 的目录格式。"""

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Workflow = Literal[
    "rule_extraction", "case_design", "case_import", "case_review",
    "script_generation", "failure_triage", "exploration",
]


class ProjectSkill(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=60, pattern=r"^[^\r\n\x00]+$")
    content: str = Field(min_length=1, max_length=6000)
    workflows: list[Workflow] = Field(min_length=1, max_length=7)
    enabled: bool = True

    @property
    def slug(self) -> str:
        # 目录标识只由名称派生，编辑正文不会改变挂载路径，名称中的特殊字符也不会进入文件路径。
        return "project-" + hashlib.sha256(self.name.encode()).hexdigest()[:16]

    def markdown(self) -> str:
        return f"---\nname: {self.slug}\ndescription: 项目补充测试规范，已随任务下发\n---\n\n# {self.name}\n\n{self.content}\n"


class SkillSet(BaseModel):
    skills: list[ProjectSkill] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def validate_skills(self) -> "SkillSet":
        names = set()
        totals: dict[str, int] = {}
        for skill in self.skills:
            key = skill.name.casefold()
            if key in names:
                raise ValueError(f"技能名称重复，{skill.name}")
            names.add(key)
            if len(set(skill.workflows)) != len(skill.workflows):
                raise ValueError("技能挂载环节不能重复")
            # 禁用的技能仍占用名称，但不占提示词额度。多环节技能分别计入各自的字数上限。
            if skill.enabled:
                for workflow in skill.workflows:
                    totals[workflow] = totals.get(workflow, 0) + len(skill.content)
                    if totals[workflow] > 8000:
                        raise ValueError(f"{workflow} 已启用的技能正文合计超过 8000 字，请缩小挂载范围")
        return self

    @property
    def fingerprint(self) -> str:
        # MySQL 读出 JSON 的键顺序可能变化，先按固定顺序序列化再比较。
        canonical = json.dumps(self.model_dump(), sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()

    def for_workflow(self, workflow: str) -> list[ProjectSkill]:
        return [s for s in self.skills if s.enabled and workflow in s.workflows]
