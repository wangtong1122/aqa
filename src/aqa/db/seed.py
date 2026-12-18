"""数据库初始种子：幂等写入默认平台账号（admin / qa_wang）、默认评审清单与默认报告模板。

不写入任何示范业务项目，确保新部署环境开箱即用且保持洁净（测试用示例数据位于 `tests/helpers.py`）。
"""

from __future__ import annotations

import os

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.auth_hash import hash_password
from aqa.db.tables import ReportTemplateRow, ReviewChecklistRow, UserRow
from aqa.reports import DEFAULT_REPORT_TEMPLATE


def ensure_defaults(db: Session) -> list[str]:
    """幂等确保默认登录账号（`admin` / `qa_wang`）、默认评审清单与默认报告模板存在。"""
    created_users: list[str] = []
    production = os.environ.get("AQA_PROFILE") == "production"

    if not db.scalar(select(UserRow).where(UserRow.username == "admin")):
        admin_pw = os.environ.get("AQA_ADMIN_PASSWORD") or "Admin@123456"
        if production and (admin_pw == "Admin@123456" or admin_pw.startswith("REPLACE_")):
            raise RuntimeError("生产环境首次初始化前请设置 AQA_ADMIN_PASSWORD")
        db.add(UserRow(username="admin", display_name="平台管理员", role="admin", password_hash=hash_password(admin_pw)))
        created_users.append("admin")

    if not production and not db.scalar(select(UserRow).where(UserRow.username == "qa_wang")):
        db.add(UserRow(username="qa_wang", display_name="王测试", role="qa", password_hash=hash_password("Qa@123456")))
        created_users.append("qa_wang")

    if not db.scalar(
        select(ReviewChecklistRow).where(ReviewChecklistRow.project_id.is_(None), ReviewChecklistRow.is_default.is_(True))
    ):
        db.add(
            ReviewChecklistRow(
                project_id=None,
                name="标准六维用例评审检查清单（默认）",
                description="检查需求完整性、业务规则一致性、预期可判定性、权限越权、数据清理与 P0/P1 优先级合理性。",
                prompt_instructions="请逐条对照检查清单与项目业务规则严格评审；凡存在阻断项问题的用例必须标记为 needs_revision 并给出可直接替换的修订建议。",
                is_default=True,
                items=[
                    {"id": "CK-1", "title": "需求与原型覆盖完整", "rule": "文档与原型中的每个主流程、分支、按钮、异常提示都应有对应用例", "severity": "blocking", "enabled": True},
                    {"id": "CK-2", "title": "与业务规则中心一致", "rule": "用例前置条件和预期不得与已启用的业务规则矛盾", "severity": "blocking", "enabled": True},
                    {"id": "CK-3", "title": "预期结果客观可判定", "rule": "禁止出现“页面正常”“提示友好”等模糊描述，必须有明确状态码、数值、字段或文案及 key_values", "severity": "blocking", "enabled": True},
                    {"id": "CK-4", "title": "权限与多账号隔离覆盖", "rule": "敏感接口和跨部门/跨端功能必须包含无权限、越权或跨账号验证用例", "severity": "blocking", "enabled": True},
                    {"id": "CK-5", "title": "写操作数据准备与清理明确", "rule": "所有新增/修改/删除用例必须写明 setup_steps 和 teardown_steps，且命名含统一前缀", "severity": "blocking", "enabled": True},
                    {"id": "CK-6", "title": "P0/P1 回归优先级合理", "rule": "P0/P1 将自动纳入接口自动化回归池，确保核心业务与安全红线不漏标、纯样式细节不误标 P0", "severity": "advisory", "enabled": True},
                ],
            )
        )

    if not db.scalar(
        select(ReportTemplateRow).where(ReportTemplateRow.project_id.is_(None), ReportTemplateRow.is_default.is_(True))
    ):
        db.add(
            ReportTemplateRow(
                project_id=None,
                name="标准版本测试报告模板（默认）",
                description="按版本汇总发布门禁、KPI、需求覆盖、P0/P1 回归率、缺陷级别/类型分布及明细。",
                template_md=DEFAULT_REPORT_TEMPLATE,
                is_default=True,
            )
        )

    db.flush()
    return created_users
