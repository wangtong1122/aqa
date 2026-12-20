"""任务提交防重。检查和创建必须在同一个事务中，并且先于业务写入。"""

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.repositories.cases import review_scope
from aqa.db.tables import AgentTaskRow, ProjectRow, TestCaseRow, TestRunRow

ACTIVE = ("queued", "running")


class TaskConflict(Exception):
    def __init__(self, task_id: str, status: str, label: str, count: int = 0):
        self.task_id = task_id
        self.status = status
        state = "排队中" if status == "queued" else "运行中"
        scope = f"涉及所选的 {count} 条用例，" if count else ""
        super().__init__(f"已有{label}任务{state}，{scope}请等待任务结束后再试。")


def _lock_project(db: Session, project_id: str) -> None:
    # 即使项目还没有任何任务，也要有固定的加锁对象。SQLite 忽略 FOR UPDATE，
    # 在首次读任务前取得写锁，防止两个连接同时通过检查。
    if db.get_bind().dialect.name == "sqlite":
        conn = db.connection()
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        db.execute(select(ProjectRow.id).where(ProjectRow.id == project_id).with_for_update()).one()


def _active(project_id: str, workflow: str):
    return select(AgentTaskRow.id, AgentTaskRow.status, AgentTaskRow.payload).where(
        AgentTaskRow.project_id == project_id,
        AgentTaskRow.workflow == workflow,
        AgentTaskRow.status.in_(ACTIVE),
    )


def active_pipeline_id(db: Session, project_id: str) -> str | None:
    _lock_project(db, project_id)
    return db.scalar(
        _active(project_id, "full_auto").with_only_columns(AgentTaskRow.id).limit(1).with_for_update()
    )


def generating_case_ids(db: Session, project_id: str) -> list[str]:
    # 只读取活动任务，不受工作台分页、版本、脚本类型的限制。
    stmt = _active(project_id, "script_generation").with_only_columns(AgentTaskRow.payload)
    return sorted({cid for payload in db.scalars(stmt) for cid in payload.get("case_ids", [])})


def _review_ids(db: Session, project_id: str, version_id: str, payload: dict) -> set[str]:
    if payload.get("case_ids") is not None:
        return set(payload["case_ids"])
    stmt = review_scope(db, project_id, version_id, payload.get("requirement_id"), None)
    return set(db.scalars(stmt.with_only_columns(TestCaseRow.id)))


def ensure_task_available(db: Session, task: AgentTaskRow) -> None:
    """子版本与核心回归共用同一用例的脚本。其他任务按版本和操作范围区分。"""
    _lock_project(db, task.project_id)
    workflow, payload = task.workflow, task.payload
    stmt = _active(task.project_id, workflow)
    if workflow not in ("script_generation", "case_import"):
        stmt = stmt.where(AgentTaskRow.version_id == task.version_id)
    # MySQL 默认可重复读。拿到项目锁后必须用当前读，不能复用鉴权时的旧快照。
    active = db.execute(stmt.with_for_update()).all()
    if not active:
        return
    if workflow == "case_review":
        requested = _review_ids(db, task.project_id, task.version_id, payload)
    elif workflow == "script_generation":
        requested = set(payload["case_ids"])
    for tid, status, other in active:
        if workflow == "script_generation":
            overlap = requested.intersection(other.get("case_ids", []))
            if overlap:
                raise TaskConflict(tid, status, "脚本生成", len(overlap))
        elif workflow == "case_review":
            overlap = requested & _review_ids(db, task.project_id, task.version_id, other)
            if overlap or payload == other:
                raise TaskConflict(tid, status, "用例评审", len(overlap))
        elif workflow == "case_import":
            if payload["batch_id"] == other.get("batch_id"):
                raise TaskConflict(tid, status, "该批次的导入")
        elif workflow == "case_design":
            # 调整并发度不会改变测试目标，也不能绕过已有任务的防重。
            ignored = {"case_design_concurrency", "session_id"}
            if {k: v for k, v in payload.items() if k not in ignored} == {k: v for k, v in other.items() if k not in ignored}:
                raise TaskConflict(tid, status, "相同参数的")
        elif payload == {k: v for k, v in other.items() if k != "session_id"}:
            raise TaskConflict(tid, status, "相同参数的")


def ensure_execution_available(
    db: Session,
    project_id: str,
    version_id: str,
    kind: str,
    case_ids: Iterable[str],
    build_id: str,
    environment: str,
    *,
    defect_id: str | None = None,
    verification: bool = False,
) -> None:
    """按实际派发的用例防重。不同构建、环境、缺陷的独立验证仍可并行。"""
    _lock_project(db, project_id)
    stmt = (
        _active(project_id, "test_execution")
        .join(TestRunRow, TestRunRow.id == AgentTaskRow.payload["run_id"].as_string())
        .where(
            AgentTaskRow.version_id == version_id,
            TestRunRow.kind == kind,
            TestRunRow.build_id == build_id,
            TestRunRow.environment == environment,
        )
    )
    ids = set(case_ids)
    for tid, status, payload in db.execute(stmt.with_for_update()):
        if (
            payload.get("defect_id") != defect_id
            or bool(payload.get("defect_verification_id")) != verification
        ):
            continue
        overlap = ids.intersection(payload.get("case_ids", []))
        if overlap:
            raise TaskConflict(tid, status, "测试执行", len(overlap))
