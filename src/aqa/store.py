"""文件存储（PoC）。目录结构与 M1 数据库表一一对应，便于后续迁移。

workspace/<project>/
  test_points/<TP-ID>/v<N>.yaml       测试点各版本（已审核版本不可修改）
  questions/<Q-ID>.yaml               需求疑问
  scripts/<TP-ID>/v<N>/test_*.py      脚本各版本 + manifest.json
  runs/<RUN-ID>/run.json              运行记录（证据在 runs/<RUN-ID>/evidence/）
  triage/<TRI-ID>.yaml                分诊记录
  defects/<DEF-ID>.yaml               缺陷候选
  sessions/<TASK-ID>/                 Agent 会话：transcript.jsonl、summary.json、工作目录
  reviews/                            盲评表导出/导入
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import TypeVar

import yaml
from pydantic import BaseModel

from aqa.config import workspace_root
from aqa.models import (
    DefectCandidate,
    RequirementQuestion,
    RunRecord,
    ScriptManifest,
    TestPoint,
    TestPointStatus,
    TriageRecord,
    utcnow,
)

M = TypeVar("M", bound=BaseModel)


class StoreError(RuntimeError):
    pass


def new_id(prefix: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{prefix}-{stamp}-{os.urandom(3).hex()}"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _dump_yaml(model: BaseModel) -> str:
    return yaml.safe_dump(model.model_dump(mode="json"), allow_unicode=True, sort_keys=False)


def _load_yaml(path: Path, cls: type[M]) -> M:
    return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


class Store:
    def __init__(self, project: str, root: Path | None = None):
        self.project = project
        self.root = (root or workspace_root()) / project
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ 路径
    def path(self, *parts: str) -> Path:
        return self.root.joinpath(*parts)

    # ------------------------------------------------------------ 测试点
    def _tp_dir(self, tp_id: str) -> Path:
        return self.path("test_points", tp_id)

    def tp_versions(self, tp_id: str) -> list[int]:
        d = self._tp_dir(tp_id)
        if not d.exists():
            return []
        return sorted(int(m.group(1)) for p in d.glob("v*.yaml") if (m := re.match(r"v(\d+)\.yaml$", p.name)))

    def get_tp(self, tp_id: str, version: int | None = None) -> TestPoint:
        versions = self.tp_versions(tp_id)
        if not versions:
            raise StoreError(f"测试点不存在: {tp_id}")
        v = version or versions[-1]
        return _load_yaml(self._tp_dir(tp_id) / f"v{v}.yaml", TestPoint)

    def list_tps(self, status: Iterable[TestPointStatus] | None = None) -> list[TestPoint]:
        base = self.path("test_points")
        if not base.exists():
            return []
        wanted = set(status) if status else None
        out = []
        for d in sorted(base.iterdir()):
            if d.is_dir() and self.tp_versions(d.name):
                tp = self.get_tp(d.name)
                if wanted is None or tp.status in wanted:
                    out.append(tp)
        return out

    def latest_approved(self, tp_id: str) -> TestPoint | None:
        for v in reversed(self.tp_versions(tp_id)):
            tp = self.get_tp(tp_id, v)
            if tp.status == TestPointStatus.APPROVED:
                return tp
        return None

    def next_tp_id(self, code: str) -> str:
        base = self.path("test_points")
        nums = [0]
        if base.exists():
            for d in base.iterdir():
                m = re.match(rf"TP-{code}-(\d+)$", d.name)
                if m:
                    nums.append(int(m.group(1)))
        return f"TP-{code}-{max(nums) + 1:04d}"

    def save_tp_new_version(self, tp: TestPoint) -> TestPoint:
        """保存为新版本。已审核（锁定）的版本永不覆盖。"""
        versions = self.tp_versions(tp.id)
        tp = tp.model_copy(update={"version": (versions[-1] + 1) if versions else 1})
        _atomic_write(self._tp_dir(tp.id) / f"v{tp.version}.yaml", _dump_yaml(tp))
        return tp

    def update_tp_in_place(self, tp: TestPoint) -> TestPoint:
        """只允许修改未锁定版本（草稿/待审）的状态或内容。"""
        path = self._tp_dir(tp.id) / f"v{tp.version}.yaml"
        if not path.exists():
            raise StoreError(f"版本不存在: {tp.id} v{tp.version}")
        current = _load_yaml(path, TestPoint)
        if current.status == TestPointStatus.APPROVED:
            raise StoreError(f"{tp.id} v{tp.version} 已审核锁定，不能修改；请创建新版本")
        _atomic_write(path, _dump_yaml(tp))
        return tp

    def approve_tp(self, tp_id: str, reviewer: str, note: str | None = None) -> TestPoint:
        tp = self.get_tp(tp_id)
        if tp.status not in (TestPointStatus.IN_REVIEW, TestPointStatus.DRAFT):
            raise StoreError(f"{tp_id} 当前状态 {tp.status.value}，不能审核通过")
        tp = tp.model_copy(
            update={
                "status": TestPointStatus.APPROVED,
                "reviewed_by": reviewer,
                "reviewed_at": utcnow(),
                "review_note": note,
                "locked_hash": tp.expectation_hash(),
            }
        )
        _atomic_write(self._tp_dir(tp.id) / f"v{tp.version}.yaml", _dump_yaml(tp))
        return tp

    def reject_tp(self, tp_id: str, reviewer: str, note: str) -> TestPoint:
        tp = self.get_tp(tp_id)
        if tp.status == TestPointStatus.APPROVED:
            raise StoreError(f"{tp_id} 已锁定，请用 deprecate")
        tp = tp.model_copy(
            update={"status": TestPointStatus.REJECTED, "reviewed_by": reviewer, "reviewed_at": utcnow(), "review_note": note}
        )
        return self.update_tp_in_place(tp)

    def verify_lock(self, tp: TestPoint) -> None:
        if tp.status == TestPointStatus.APPROVED and tp.locked_hash != tp.expectation_hash():
            raise StoreError(f"{tp.id} v{tp.version} 预期内容与锁定哈希不一致，疑似被篡改")

    # ------------------------------------------------------------ 需求疑问
    def save_question(self, q: RequirementQuestion) -> None:
        _atomic_write(self.path("questions", f"{q.id}.yaml"), _dump_yaml(q))

    def list_questions(self) -> list[RequirementQuestion]:
        d = self.path("questions")
        return [_load_yaml(p, RequirementQuestion) for p in sorted(d.glob("*.yaml"))] if d.exists() else []

    # ------------------------------------------------------------ 脚本
    def _script_dir(self, tp_id: str) -> Path:
        return self.path("scripts", tp_id)

    def script_versions(self, tp_id: str) -> list[int]:
        d = self._script_dir(tp_id)
        if not d.exists():
            return []
        return sorted(int(p.name[1:]) for p in d.iterdir() if p.is_dir() and re.match(r"v\d+$", p.name))

    def get_script(self, tp_id: str, version: int | None = None) -> tuple[ScriptManifest, Path] | None:
        versions = self.script_versions(tp_id)
        if not versions:
            return None
        v = version or versions[-1]
        d = self._script_dir(tp_id) / f"v{v}"
        manifest = ScriptManifest.model_validate_json((d / "manifest.json").read_text(encoding="utf-8"))
        return manifest, d / manifest.file

    def save_script(self, manifest: ScriptManifest, source_file: Path) -> tuple[ScriptManifest, Path]:
        versions = self.script_versions(manifest.test_point_id)
        manifest = manifest.model_copy(
            update={"version": (versions[-1] + 1) if versions else 1, "parent_version": versions[-1] if versions else None}
        )
        d = self._script_dir(manifest.test_point_id) / f"v{manifest.version}"
        d.mkdir(parents=True, exist_ok=False)
        target = d / manifest.file
        shutil.copyfile(source_file, target)
        _atomic_write(d / "manifest.json", manifest.model_dump_json(indent=2))
        return manifest, target

    # ------------------------------------------------------------ 运行 / 分诊 / 缺陷
    def run_dir(self, run_id: str) -> Path:
        d = self.path("runs", run_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def save_run(self, run: RunRecord) -> None:
        _atomic_write(self.run_dir(run.id) / "run.json", run.model_dump_json(indent=2))

    def get_run(self, run_id: str) -> RunRecord:
        return RunRecord.model_validate_json(self.path("runs", run_id, "run.json").read_text(encoding="utf-8"))

    def list_runs(self) -> list[RunRecord]:
        d = self.path("runs")
        if not d.exists():
            return []
        return [self.get_run(p.name) for p in sorted(d.iterdir()) if (p / "run.json").exists()]

    def save_triage(self, t: TriageRecord) -> None:
        _atomic_write(self.path("triage", f"{t.id}.yaml"), _dump_yaml(t))

    def list_triage(self) -> list[TriageRecord]:
        d = self.path("triage")
        return [_load_yaml(p, TriageRecord) for p in sorted(d.glob("*.yaml"))] if d.exists() else []

    def save_defect(self, d: DefectCandidate) -> None:
        _atomic_write(self.path("defects", f"{d.id}.yaml"), _dump_yaml(d))

    def get_defect(self, defect_id: str) -> DefectCandidate:
        return _load_yaml(self.path("defects", f"{defect_id}.yaml"), DefectCandidate)

    def list_defects(self) -> list[DefectCandidate]:
        d = self.path("defects")
        return [_load_yaml(p, DefectCandidate) for p in sorted(d.glob("*.yaml"))] if d.exists() else []

    # ------------------------------------------------------------ 会话
    def session_dir(self, task_id: str) -> Path:
        d = self.path("sessions", task_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def list_session_summaries(self) -> list[dict]:
        d = self.path("sessions")
        out = []
        if d.exists():
            for p in sorted(d.glob("*/summary.json")):
                out.append(json.loads(p.read_text(encoding="utf-8")))
        return out
