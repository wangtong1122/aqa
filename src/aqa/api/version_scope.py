"""版本作用域：基线版本（聚合所有子版本）与普通子版本（单版本）。

设计约定：
- 每个项目有且只有一个 `is_baseline=True` 的版本，默认名 `develop_基线版本`；
- 基线版本是只读聚合视图：读取需求/用例/执行/缺陷/探索/报告时不过滤 version_id；
- 子版本是实际承载数据的版本，新建需求/用例/执行任务等必须落到子版本；
- 基线版本本身可编辑名称、说明、状态，但不可删除。
"""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.tables import ProjectRow, RunManifestRow, VersionRow

BASELINE_NAME = "develop_基线版本"
BASELINE_DESCRIPTION = "项目基线版本：聚合所有子版本的需求、用例、缺陷与测试结果"


def get_version(db: Session, project_id: str, version_id: str) -> VersionRow:
    v = db.get(VersionRow, version_id)
    if not v or v.project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    return v


def is_baseline_version(db: Session, version_id: str | None) -> bool:
    if not version_id:
        return False
    v = db.get(VersionRow, version_id)
    return bool(v and getattr(v, "is_baseline", False))


def ensure_project_baseline(db: Session, project_id: str) -> VersionRow:
    """幂等确保项目存在基线版本；已有同名版本时直接标记为基线。"""
    existing = db.scalar(
        select(VersionRow).where(
            VersionRow.project_id == project_id,
            VersionRow.is_baseline.is_(True),
        )
    )
    if existing:
        return existing

    same_name = db.scalar(
        select(VersionRow).where(
            VersionRow.project_id == project_id,
            VersionRow.name == BASELINE_NAME,
        )
    )
    if same_name:
        same_name.is_baseline = True
        db.flush()
        return same_name

    baseline = VersionRow(
        project_id=project_id,
        name=BASELINE_NAME,
        description=BASELINE_DESCRIPTION,
        status="active",
        is_baseline=True,
    )
    db.add(baseline)
    db.flush()
    return baseline


def ensure_all_baselines(db: Session) -> int:
    """为所有存量项目补齐基线版本，返回新增/补标记数量。"""
    created = 0
    for (project_id,) in db.execute(select(ProjectRow.id)).all():
        before = db.scalar(
            select(VersionRow.id).where(
                VersionRow.project_id == project_id,
                VersionRow.is_baseline.is_(True),
            )
        )
        ensure_project_baseline(db, project_id)
        if not before:
            created += 1
    return created


def version_scope(db: Session, project_id: str, version_id: str) -> tuple[VersionRow, list[str] | None]:
    """返回 (版本行, 作用域版本 ID 列表)。

    - 基线版本：返回 None，表示查询/校验时不做 version_id 过滤；
    - 子版本：返回 [version_id]，表示只看该子版本。
    """
    v = get_version(db, project_id, version_id)
    if getattr(v, "is_baseline", False):
        return v, None
    return v, [v.id]


def assert_writable_version(db: Session, project_id: str, version_id: str) -> VersionRow:
    """写入类操作必须落到具体子版本；基线版本是只读聚合视图。"""
    v = get_version(db, project_id, version_id)
    if getattr(v, "is_baseline", False):
        raise HTTPException(
            status_code=400,
            detail="当前是基线版本（聚合视图），不能直接新建/执行；请先新建或切换到子版本（如 S.2.40.1、20261216迭代）。",
        )
    return v


def scope_contains(scope: list[str] | None, row_version_id: str | None) -> bool:
    """判断某行数据是否属于当前作用域；scope=None 表示基线全量。"""
    return scope is None or bool(row_version_id and row_version_id in scope)


def validate_manifest(
    db: Session,
    project_id: str,
    version_id: str,
    manifest_id: str | None,
    build_id: str | None,
    environment: str | None,
) -> RunManifestRow | None:
    """显式指定清单时拒绝错版、错构建和错环境，避免查询悄悄扩大到整个版本。"""
    if not manifest_id:
        return None
    row = db.get(RunManifestRow, manifest_id)
    if not row or row.project_id != project_id or row.version_id != version_id:
        raise HTTPException(404, "当前版本中不存在该执行清单")
    if build_id and build_id.strip() != row.build_id:
        raise HTTPException(409, "构建号与执行清单不一致")
    if environment and environment.strip() != row.environment:
        raise HTTPException(409, "环境与执行清单不一致")
    return row
