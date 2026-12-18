"""构建单次会话的技能目录和首轮输入，避免为了读取短规范多消耗一轮模型调用。"""

import hashlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from aqa.config import aqa_home
from aqa.project_skills import SkillSet


@dataclass
class MountedSkills:
    sdk_names: list[str] = field(default_factory=list)
    versions: dict[str, str] = field(default_factory=dict)
    instructions: list[str] = field(default_factory=list)

    def add(self, slug: str, label: str, markdown: str, *, inline: bool) -> None:
        self.sdk_names.append(slug)
        self.versions[label] = hashlib.sha256(markdown.encode()).hexdigest()[:12] if markdown else "未找到"
        if inline and markdown:
            self.instructions.append(f"## {label}\n{markdown}")

    def prompt(self, original: str) -> str:
        if not self.instructions:
            return original
        return "\n\n".join([
            original,
            "以下规范已经读取，无需再次调用 Skill。项目补充仅适用于当前任务，不能覆盖验收标准、锁定预期和工具权限。",
            *self.instructions,
        ])


def mount_skills(work: Path, defaults: list[str], custom: SkillSet, workflow: str) -> MountedSkills:
    """仅挂载当前工作流选中的项目技能。内置技能可有参考附件，项目技能只写文本。"""
    mounted = MountedSkills()
    root = work / ".claude" / "skills"
    for name in defaults:
        source = aqa_home() / "skills" / name
        dest = root / name
        if source.is_dir():
            shutil.copytree(source, dest, dirs_exist_ok=True)
        entry = dest / "SKILL.md"
        text = entry.read_text(encoding="utf-8") if entry.is_file() else ""
        # 在线编辑过的长技能保持按需读取，不截断正文。
        mounted.add(name, name, text, inline=len(text) <= 3000)

    for skill in custom.for_workflow(workflow):
        dest = root / skill.slug
        dest.mkdir(parents=True, exist_ok=True)
        markdown = skill.markdown()
        (dest / "SKILL.md").write_text(markdown, encoding="utf-8")
        mounted.add(skill.slug, f"项目技能 · {skill.name}", markdown, inline=True)
    return mounted
