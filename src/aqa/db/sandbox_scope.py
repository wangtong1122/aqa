"""为沙箱内的 AQA ORM 会话限定项目范围，不改变平台库或被测数据库。"""

from collections import defaultdict
from functools import lru_cache

from sqlalchemy import event, false, inspect, or_, select
from sqlalchemy.orm import Session, with_loader_criteria

from aqa.db import tables as t

# 明细表通过所属业务记录确定项目。子查询用 Core 列，避免与外层同名 ORM 关联自动相关。
_OWNERS = {
    t.SourceSnapshotRow: (t.SourceSnapshotRow.version_id, t.VersionRow),
    t.RequirementFileRow: (t.RequirementFileRow.requirement_id, t.RequirementRow),
    t.TestScriptRow: (t.TestScriptRow.test_case_id, t.TestCaseRow),
    t.CaseMaterialRow: (t.CaseMaterialRow.test_case_id, t.TestCaseRow),
    t.CallbackTicketRow: (t.CallbackTicketRow.test_case_id, t.TestCaseRow),
    t.TaskEventRow: (t.TaskEventRow.task_id, t.AgentTaskRow),
    t.RunManifestItemRow: (t.RunManifestItemRow.manifest_id, t.RunManifestRow),
    t.TestResultRow: (t.TestResultRow.run_id, t.TestRunRow),
    t.DefectObservationRow: (t.DefectObservationRow.defect_id, t.DefectRow),
    t.DefectCaseLinkRow: (t.DefectCaseLinkRow.defect_id, t.DefectRow),
}
_SHARED = {t.ReportTemplateRow, t.ReviewChecklistRow}
_CONTROL = {t.ModelRequestRow, t.ProjectMemberRow, t.AuditRow, t.ReleaseDecisionRow}


@lru_cache(maxsize=4)
def _criteria(project_id: str):
    options = []
    for mapper in sorted(t.Base.registry.mappers, key=lambda m: m.local_table.name):
        model = mapper.class_
        if model is t.ProjectRow:
            condition = model.id == project_id
        elif model in _SHARED:
            condition = or_(model.project_id == project_id, model.project_id.is_(None))
        elif model in _OWNERS:
            key, parent = _OWNERS[model]
            cols = parent.__table__.c
            condition = key.in_(select(cols.id).where(cols.project_id == project_id).correlate(None))
        elif hasattr(model, "project_id") and model not in _CONTROL:
            condition = model.project_id == project_id
        else:
            # 例如用户、平台模型密钥、调度表以及尚未定义归属的新明细表。
            condition = false()
        options.append(with_loader_criteria(model, condition, include_aliases=True))
    return tuple(options)


def _filter_statement(state):
    if not state.is_orm_statement or not (state.is_select or state.is_update or state.is_delete):
        raise PermissionError("沙箱平台库仅允许受项目约束的 ORM 操作")
    # 工作流只在关闭回调票据时使用批量写，其余写入统一走 before_flush。
    if not state.is_select and (not state.is_update or state.bind_mapper.class_ is not t.CallbackTicketRow):
        raise PermissionError("沙箱禁止批量修改项目数据")
    state.statement = state.statement.options(*_criteria(state.session.info["sandbox_project"]))


def _check_writes(db, _context, _instances):
    pid = db.info["sandbox_project"]
    references = defaultdict(set)
    new_ids = defaultdict(set)
    for row in db.new:
        new_ids[row.__table__].add(getattr(row, "id", None))
    for row in db.new | db.dirty | db.deleted:
        model = type(row)
        if model in _CONTROL | _SHARED or model is t.ProjectRow:
            raise PermissionError("沙箱不可修改平台配置")
        if model not in _OWNERS and getattr(row, "project_id", None) != pid:
            raise PermissionError("沙箱不能写入其他项目")
        if row in db.deleted:
            continue
        # 一批用例/事件按关联表合并校验，禁止用其他项目的版本、任务、用例等 ID 挂接明细。
        for fk in row.__table__.foreign_keys:
            key = fk.parent.name
            if key == "project_id" or (
                row not in db.new and not inspect(row).attrs[key].history.has_changes()
            ):
                continue
            value = getattr(row, key)
            if value is not None:
                references[fk.column.table].add(value)
    for table, ids in references.items():
        ids -= new_ids[table]
        if ids:
            parent = next(m.class_ for m in t.Base.registry.mappers if m.local_table is table)
            visible = db.scalars(select(parent.id).where(parent.id.in_(ids)))
            if ids != set(visible):
                raise PermissionError("沙箱关联记录不属于当前项目")


def restrict_session(db: Session, project_id: str) -> None:
    if not project_id:
        raise PermissionError("沙箱缺少授权项目")
    db.info["sandbox_project"] = project_id
    event.listen(db, "do_orm_execute", _filter_statement)
    event.listen(db, "before_flush", _check_writes)
