"""一个保存批次共用一次编号查询，随调用方事务一起提交或回滚。"""

from typing import Any
from uuid import uuid4

from sqlalchemy import Integer, cast, func, select
from sqlalchemy.orm import Session

from aqa.db.tables import ProjectRow, TestCaseRow


def first_case_number(db: Session, project_id: str, prefix: str) -> int:
    """只取最大数字后缀。不能按字符串排序，否则 9999 会排在 10000 之后。"""
    # 同一项目的不同 worker 可能同时保存首批用例。锁住已有的项目行，
    # 再用 MySQL 当前读获取最新编号，避免沿用事务之前的一致性快照。
    if db.get_bind().dialect.name == "mysql":
        db.execute(select(ProjectRow.id).where(ProjectRow.id == project_id).with_for_update()).one()
    number = cast(func.substr(TestCaseRow.code, len(prefix) + 2), Integer)
    latest = db.scalar(
        select(number)
        .where(TestCaseRow.project_id == project_id, TestCaseRow.code.regexp_match(f"^{prefix}-[0-9]+$"))
        .order_by(number.desc())
        .limit(1)
        .with_for_update()
    )
    return (latest or 0) + 1


class CaseBatch:
    """用于设计、导入、补漏和知识库分片。只在首条新增时申请编号。"""

    def __init__(self, db: Session, project_id: str, project_code: str):
        self.db = db
        self.project_id = project_id
        self.prefix = f"TP-{project_code}"
        self._next = 0
        self.pending: dict[str, TestCaseRow] = {}

    def add(self, **fields: Any) -> TestCaseRow:
        if not self._next:
            self._next = first_case_number(self.db, self.project_id, self.prefix)
        # 提前分配 UUID，后续关联和批内去重无需逐条 flush。
        row = TestCaseRow(
            id=str(uuid4()), project_id=self.project_id, code=f"{self.prefix}-{self._next:04d}", **fields
        )
        self._next += 1
        self.db.add(row)
        self.pending[row.id] = row
        return row

    def get(self, case_id: str) -> TestCaseRow | None:
        return self.pending.get(case_id) or self.db.get(TestCaseRow, case_id)
