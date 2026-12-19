"""测试用示范项目数据填充辅助（从生产代码 `aqa.db.seed` 迁出，仅供自动化测试使用）。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from aqa.db.seed import ensure_defaults
from aqa.db.tables import (
    AppSurfaceRow,
    BusinessRuleRow,
    DefectPatternRow,
    DefectRow,
    ExplorationSessionRow,
    KnowledgeDocRow,
    ProjectAccountRow,
    ProjectDatabaseRow,
    ProjectMemberRow,
    ProjectRow,
    ReleaseDecisionRow,
    RequirementRow,
    SurfaceContractRow,
    TestCaseRow,
    TestResultRow,
    TestRunRow,
    TestScriptRow,
    UserRow,
    VersionRow,
)


def pending_tasks() -> set[str]:
    from aqa.db.session import session_scope
    from aqa.db.tables import OutboxRow

    with session_scope() as db:
        return set(db.scalars(select(OutboxRow.task_id).filter_by(state="pending")))


def _exp_hash(exps: list[dict]) -> str:
    raw = json.dumps(sorted(exps, key=lambda e: e["id"]), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def seed_demo_projects(db: Session) -> list[str]:
    """幂等写入 4 类示范项目（不含任何本机硬编码路径），供 API 与工作流单测复用。"""
    ensure_defaults(db)
    admin = db.scalar(select(UserRow).where(UserRow.username == "admin"))
    qa = db.scalar(select(UserRow).where(UserRow.username == "qa_wang"))
    created: list[str] = []

    if not db.get(ProjectRow, "finops"):
        p = ProjectRow(
            id="finops", code="FINOPS", name="ProjectPilot 经营分析平台 (FinOps)",
            description="企业经营分析与成本核算平台，覆盖 PC Web、H5 移动端与网关 API。",
            default_auth={
                "strategy": "custom_plugin",
                "plugin": "auth.py",
                "options": {
                    "login_path": "/company-api/anonymous/pc/login",
                    "company_info_path": "/company-api/anonymous/pc/getCompanyInfo",
                    "aes_key_env": "FINOPS_AES_KEY",
                },
            },
            default_headers={"x-web-platform": "pc-emp"},
            allowed_hosts=["127.0.0.1", "localhost"],
        )
        db.add(p)
        db.flush()
        for u, r in ((admin, "owner"), (qa, "qa")):
            if u:
                db.add(ProjectMemberRow(project_id=p.id, user_id=u.id, role=r))
        db.add_all([
            AppSurfaceRow(project_id=p.id, code="web", name="PC Web 工作台", kind="web", base_url="http://127.0.0.1:5174",
                          repo_name="finops-web", repo_path="", docs_dir="docs"),
            AppSurfaceRow(project_id=p.id, code="h5", name="H5 移动端", kind="h5", base_url="http://127.0.0.1:5175",
                          repo_name="finops-h5", repo_path="", docs_dir="docs"),
            AppSurfaceRow(project_id=p.id, code="api", name="FinOps 网关 API", kind="api", base_url="http://127.0.0.1:9000",
                          repo_name="finops-backend", repo_path="", docs_dir="docs"),
        ])
        db.add_all([
            ProjectAccountRow(project_id=p.id, alias="leader_zhang", role="EXEC_LEADER", surface_code="web",
                              description="张部门领导（dept=2010，只读经营，可看原始单价，禁调管理/写接口）",
                              attributes={"company_id": 100, "dept_id": 2010, "can_view_raw_rate": True},
                              credentials_encrypted={"phone": "13800138001", "sms_code": "123456"}),
            ProjectAccountRow(project_id=p.id, alias="pm_lin", role="PROJ_MGR", surface_code="web",
                              description="林项目经理（dept=2010，本部门写权限，严禁查看原始日单价）",
                              attributes={"company_id": 100, "dept_id": 2010, "can_view_raw_rate": False},
                              credentials_encrypted={"phone": "13800138002", "sms_code": "123456"}),
            ProjectAccountRow(project_id=p.id, alias="dept_zhou", role="PROJ_MGR", surface_code="web",
                              description="周项目经理（dept=2020，跨部门隔离对照账号）",
                              attributes={"company_id": 100, "dept_id": 2020, "can_view_raw_rate": False},
                              credentials_encrypted={"phone": "13800138008", "sms_code": "123456"}),
            ProjectAccountRow(project_id=p.id, alias="staff_li", role="STAFF", surface_code="h5",
                              description="李普通员工（仅本人参与的 105/137 两个项目）",
                              attributes={"company_id": 100, "dept_id": 2011, "own_projects": [105, 137]},
                              credentials_encrypted={"phone": "13800138004", "sms_code": "123456"}),
        ])
        db.add_all([
            ProjectDatabaseRow(project_id=p.id, name="finops_core", dsn_env="FINOPS_CORE_RO_DSN", description="FinOps 核心业务库（只读）"),
            ProjectDatabaseRow(project_id=p.id, name="finops_system", dsn_env="FINOPS_SYSTEM_RO_DSN", description="FinOps 权限与组织库（只读）"),
        ])
        db.add(SurfaceContractRow(
            project_id=p.id, name="PC 填报 -> H5 项目推进协同", source_surface="web", target_surface="h5",
            shared_apis=["/company-api/finops/project-info/list", "/company-api/finops/labor/list"],
            shared_tables=["t_fin_project", "t_fin_rd_labor_detail"],
            description="PC Web 维护的项目与卡点状态实时同步到 H5 移动端待办与推进视图。",
        ))
        r1 = BusinessRuleRow(project_id=p.id, code="BR-0001", title="原始日单价权限物理剥离", module="人员单价", surface_code="api",
                             category="permission", content="can_view_raw_rate=0 的角色严禁调用 /person-rate/list，所有返回接口必须物理剥离 actual_daily_rate 字段且不得泄露跨部门人员。", updated_by="qa_wang")
        r2 = BusinessRuleRow(project_id=p.id, code="BR-0002", title="部门数据隔离与汇总守恒", module="经营核算", surface_code="api",
                             category="calc", content="部门级账号仅可见本部门及下属室数据；公司总汇总必须等于各部门明细之和（误差为 0.00）。", updated_by="qa_wang")
        db.add_all([r1, r2])
        db.add(KnowledgeDocRow(project_id=p.id, title="FinOps 核心领域知识", category="domain",
                               content_md="默认基准公司 companyId=100；能力应用中心 dept_id=2010，用户运营中心 dept_id=2020；基准账期 2026-09。", updated_by="qa_wang"))
        db.flush()

        v1 = VersionRow(project_id=p.id, name="v1.0.0", description="权限隔离与月度填报基线版本", status="active")
        db.add(v1)
        db.flush()
        req1 = RequirementRow(project_id=p.id, version_id=v1.id, code="REQ-001", title="多租户权限隔离与单价红线加固",
                              summary="确保 EXEC_LEADER / PROJ_MGR / STAFF / SYS_ADMIN 权限边界清晰，原始单价物理剥离。",
                              acceptance_criteria_md="- pm_lin 调 /person-rate/list 返回 403\n- leader_zhang 调系统管理与删除接口返回 403\n- dept 2010 与 2020 不串数据",
                              repo_doc_paths=["docs/rbac.md"], created_by="qa_wang")
        req2 = RequirementRow(project_id=p.id, version_id=v1.id, code="REQ-002", title="月度收入/成本/投入填报与对账",
                              summary="支持项目经理按月填报并核对页面、接口与 finops_core 只读库一致。",
                              acceptance_criteria_md="- 必填字段校验生效\n- 写操作带 [AQA-TEST] 前缀且执行后自动清理",
                              repo_doc_paths=["docs/monthly.md"], created_by="qa_wang")
        db.add_all([req1, req2])
        db.flush()

        exps1 = [
            {"id": "E1", "check": "api", "text": "HTTP 状态码返回 403", "key_values": ["403"]},
            {"id": "E2", "check": "permission", "text": "响应不得包含 dept_id 2020/2021 的人员记录", "key_values": ["2020", "2021"]},
        ]
        exps2 = [{"id": "E1", "check": "api", "text": "领导角色调用删除项目接口返回 403", "key_values": ["403"]}]
        exps3 = [{"id": "E1", "check": "ui", "text": "未填写金额点击保存时提示必填校验错误", "key_values": ["必填"]}]
        now = datetime.now(UTC)
        tc1 = TestCaseRow(
            code="TP-FINOPS-0001", project_id=p.id, version_id=v1.id, requirement_id=req1.id,
            title="项目经理直调人员原始单价接口应被 403 拦截且无跨部门泄露", module="人员单价", dimension="security", priority="P0",
            kinds=["api", "permission"], surfaces=["api"], actor="pm_lin", actors=["pm_lin"],
            preconditions=["pm_lin 属于部门 2010，can_view_raw_rate=0"],
            setup_steps=["使用 pm_lin 登录获取会话"], steps=["调用 GET /company-api/finops/person-rate/list"],
            teardown_steps=["只读接口，无需数据清理"], expectations=exps1, rule_ids=[r1.id],
            status="approved", in_regression=True, regression_kind="api", locked_hash=_exp_hash(exps1),
            reviewed_by="qa_wang", reviewed_at=now, created_by={"workflow": "seed", "model": "glm-5.1"},
        )
        tc2 = TestCaseRow(
            code="TP-FINOPS-0002", project_id=p.id, version_id=v1.id, requirement_id=req1.id,
            title="部门领导角色越权调用业务删除接口应被 RBAC 拦截", module="权限管控", dimension="security", priority="P0",
            kinds=["api", "permission"], surfaces=["api"], actor="leader_zhang", actors=["leader_zhang"],
            preconditions=["leader_zhang 为只读 EXEC_LEADER"],
            setup_steps=["使用 leader_zhang 登录"], steps=["调用 POST /company-api/finops/project-info/delete"],
            teardown_steps=["若误删则回滚"], expectations=exps2, rule_ids=[r1.id],
            status="approved", in_regression=True, regression_kind="api", locked_hash=_exp_hash(exps2),
            reviewed_by="qa_wang", reviewed_at=now, created_by={"workflow": "seed", "model": "glm-5.1"},
        )
        tc3 = TestCaseRow(
            code="TP-FINOPS-0003", project_id=p.id, version_id=v1.id, requirement_id=req2.id,
            title="月度收入填报缺失必填金额字段应给出表单校验提示", module="月度填报", dimension="ux", priority="P2",
            kinds=["ui"], surfaces=["web"], actor="pm_lin", actors=["pm_lin"],
            setup_steps=["登录 PC Web 进入收入填报页"], steps=["留空金额字段，点击保存"],
            teardown_steps=["未入库，关闭弹窗"], expectations=exps3, rule_ids=[r2.id],
            status="in_review", in_regression=False, regression_kind="ui",
            created_by={"workflow": "seed", "model": "glm-5.1"},
        )
        db.add_all([tc1, tc2, tc3])
        db.flush()

        db.add(TestScriptRow(
            test_case_id=tc1.id, test_case_version=1, kind="regression_api", version=1,
            filename="test_tp_finops_0001.py",
            source_code='"""项目经理直调人员原始单价接口应被 403 拦截"""\nfrom aqa.runtime import check\n\nTEST_POINT_ID = "TP-FINOPS-0001"\n\ndef test_pm_lin_denied_raw_rate(api):\n    r = api("pm_lin").get("/company-api/finops/person-rate/list", params={"pageNum": 1, "pageSize": 20})\n    check("E1", r.status_code, "==", 403)\n    rows = (r.json().get("data") or {}).get("rows") or [] if r.headers.get("content-type", "").startswith("application/json") else []\n    check("E2", {x.get("deptId") for x in rows}, "disjoint_from", [2020, 2021])\n',
            assertions=[{"expectation_id": "E1", "op": "check:==", "expected": "403"}, {"expectation_id": "E2", "op": "check:disjoint_from", "expected": "[2020, 2021]"}],
            created_by={"workflow": "seed"},
        ))
        run1 = TestRunRow(
            project_id=p.id, version_id=v1.id, kind="regression", scope={"test_case_ids": [tc1.id, tc2.id]},
            status="completed", model="glm-5.1", summary={"total": 2, "passed": 1, "failed": 1}, triggered_by="qa_wang", finished_at=now,
        )
        db.add(run1)
        db.flush()
        db.add_all([
            TestResultRow(run_id=run1.id, test_case_id=tc1.id, test_case_code=tc1.code, outcome="failed", duration_s=0.42,
                          expectation_results=[{"expectation_id": "E1", "op": "==", "expected": "403", "actual": "200", "passed": False}],
                          cleanup_results=[], error_message="[E1] 预期 403，实际返回 200 且泄露部门 2021 人员记录",
                          diagnosis_category="product_defect", diagnosis_reasoning="PersonRateController 缺少权限注解与部门数据过滤条件"),
            TestResultRow(run_id=run1.id, test_case_id=tc2.id, test_case_code=tc2.code, outcome="passed", duration_s=0.31,
                          expectation_results=[{"expectation_id": "E1", "op": "==", "expected": "403", "actual": "403", "passed": True}],
                          cleanup_results=[]),
        ])
        d1 = DefectRow(
            code="DEF-0001", project_id=p.id, version_id=v1.id, requirement_id=req1.id, test_case_id=tc1.id, source_run_id=run1.id,
            title="项目经理 pm_lin 直调人员原始单价接口未被 403 拦截且泄露跨部门人员数据",
            severity="critical", defect_type="越权放行", status="open",
            steps=["以 pm_lin（dept_id=2010, can_view_raw_rate=0）身份登录", "直接调用 GET /company-api/finops/person-rate/list"],
            expected="返回 HTTP 403 且不包含部门 2020/2021 人员记录", actual="返回 HTTP 200 并返回部门 2021 人员原始单价",
            root_cause="PersonRateController 未绑定单价查看权限注解，SQL 查询未按当前用户部门树过滤。",
            repro_count=2, repro_total=2, source_kind="regression", created_by={"workflow": "failure_triage", "model": "glm-5.1"},
            confirmed_by="qa_wang",
        )
        db.add(d1)
        db.flush()
        db.add(DefectPatternRow(
            project_id=p.id, title="敏感列表接口缺失权限注解与部门数据范围过滤", defect_type="越权放行", severity="critical",
            symptom="低权限或跨部门角色直调列表接口返回 200 并泄露敏感字段",
            root_cause_pattern="Controller 仅靠前端隐藏菜单，后端缺少 RBAC 注解和部门 scope SQL 拼装",
            prevention_rule="所有涉及敏感字段或部门数据的列表接口，必须同时校验权限码与数据范围，并纳入 P0 回归矩阵。",
            occurrence_count=2, linked_defect_ids=[d1.id],
        ))
        db.add(ReleaseDecisionRow(
            project_id=p.id, version_id=v1.id, decision="BLOCK", quality_score=45.0,
            checklist=[{"key": "no_critical_open", "label": "无未修复致命缺陷", "passed": False, "detail": "未修复致命缺陷 1 个"}],
            blocking_defect_ids=[d1.id], summary="存在 1 个致命越权放行缺陷（DEF-0001），阻断发布。", created_by="qa_wang",
        ))
        db.add(ExplorationSessionRow(
            project_id=p.id, version_id=v1.id, requirement_id=req1.id,
            title="项目经理角色单价与跨部门越权自主探索（示例）",
            charter="以 pm_lin 身份自主巡检经营总览、人员管理与月度填报页面。",
            persona="security_auditor", surface_code="web", actor="pm_lin", start_path="/#/overview", max_steps=15,
            status="completed", model="glm-5.1", steps_executed=4,
            pages_visited=["http://127.0.0.1:5174/#/overview", "http://127.0.0.1:5174/#/data-maintenance/revenue", "http://127.0.0.1:5174/#/person-rate"],
            step_logs=[
                {"step": 1, "action": "start", "target": "pm_lin@web/#/overview", "url": "http://127.0.0.1:5174/#/overview",
                 "title": "经营总览 - ProjectPilot", "revisited": False, "console_errors": [], "failed_requests": [],
                 "note": "登录后核验首页菜单，未展示系统管理入口", "ts": now.isoformat()},
                {"step": 2, "action": "click", "target": "[12] (月度收入填报)", "url": "http://127.0.0.1:5174/#/data-maintenance/revenue",
                 "title": "收入填报 - ProjectPilot", "revisited": False, "console_errors": [], "failed_requests": [],
                 "note": "留空金额点击保存，表单正确触发必填提示", "ts": now.isoformat()},
                {"step": 3, "action": "goto", "target": "/#/person-rate", "url": "http://127.0.0.1:5174/#/person-rate",
                 "title": "人员单价管理 - ProjectPilot", "revisited": False, "console_errors": [], "failed_requests": [],
                 "note": "直访受限路由未被 403 拦截，列表接口返回 HTTP 200 并包含部门 2021 跨部门人员单价", "ts": now.isoformat()},
                {"step": 4, "action": "click", "target": "[18] (清空全部数据)", "url": "http://127.0.0.1:5174/#/data-maintenance/revenue",
                 "title": "收入填报 - ProjectPilot", "revisited": True, "console_errors": [], "failed_requests": [],
                 "note": "安全护栏已自动拦截破坏性按钮点击，未产生脏操作", "ts": now.isoformat()},
            ],
            defect_ids=[d1.id], test_case_ids=[tc1.id], summary="示例探索完成。", created_by="qa_wang", finished_at=now,
        ))
        created.append("finops")

    if not db.get(ProjectRow, "worknumber"):
        p = ProjectRow(
            id="worknumber", code="WN", name="工作号平台（企管端 + 员工端）",
            description="展示多端多代码仓库交互与多账号配置。",
            default_auth={
                "strategy": "phone_sms",
                "options": {"login_path": "/api/auth/sms-login", "fixed_sms_code": "123456", "encrypt_mode": "none", "token_jsonpath": "$.data.token"},
            },
        )
        db.add(p)
        db.flush()
        for u, r in ((admin, "owner"), (qa, "qa")):
            if u:
                db.add(ProjectMemberRow(project_id=p.id, user_id=u.id, role=r))
        db.add_all([
            AppSurfaceRow(project_id=p.id, code="admin_web", name="工作号企管端", kind="web", base_url="http://127.0.0.1:8101"),
            AppSurfaceRow(project_id=p.id, code="emp_h5", name="工作号员工端", kind="h5", base_url="http://127.0.0.1:8102"),
            AppSurfaceRow(project_id=p.id, code="api", name="工作号统一后端", kind="api", base_url="http://127.0.0.1:8100"),
        ])
        db.add_all([
            ProjectAccountRow(project_id=p.id, alias="account_admin_a", role="ENTERPRISE_ADMIN", surface_code="admin_web",
                              credentials_encrypted={"phone": "13900000001", "sms_code": "123456"}),
            ProjectAccountRow(project_id=p.id, alias="account_emp_b", role="EMPLOYEE", surface_code="emp_h5",
                              credentials_encrypted={"phone": "13900000002", "sms_code": "123456"}),
            ProjectAccountRow(project_id=p.id, alias="account_token_c", role="INTERNAL_SVC", surface_code="api",
                              auth_override={"strategy": "static_token", "options": {"header_name": "Authorization", "scheme": "Bearer "}},
                              credentials_encrypted={"token": "demo-static-token"}),
        ])
        db.add(SurfaceContractRow(
            project_id=p.id, name="企管端分配工作号 -> 员工端激活使用", source_surface="admin_web", target_surface="emp_h5",
            shared_apis=["/api/wn/assign", "/api/wn/emp/my-numbers"], shared_tables=["t_wn_assignment", "t_wn_number_pool"],
            description="企管端账号A给员工B分配工作号后，员工端刷新我的工作号列表立即可见且状态为待激活。",
        ))
        db.add(BusinessRuleRow(project_id=p.id, code="BR-0001", title="企管端解绑工作号后员工端即时失效", module="工作号分配",
                               surface_code="admin_web", category="integration",
                               content="企管端执行解绑操作后，员工端 5 秒内不再展示该号码，且发起外呼返回 403。", updated_by="qa_wang"))
        db.add(VersionRow(project_id=p.id, name="v2.1.0", description="企管-员工跨端协同版本", status="active"))
        created.append("worknumber")

    if not db.get(ProjectRow, "allmedia"):
        p = ProjectRow(
            id="allmedia", code="AM", name="全媒体运营平台",
            default_auth={"strategy": "phone_test_mode", "options": {"login_path": "/api/test/login", "phone_field": "phone"}},
        )
        db.add(p)
        db.flush()
        for u, r in ((admin, "owner"), (qa, "qa")):
            if u:
                db.add(ProjectMemberRow(project_id=p.id, user_id=u.id, role=r))
        db.add(AppSurfaceRow(project_id=p.id, code="web", name="全媒体 Web", kind="web", base_url="http://127.0.0.1:8201"))
        db.add(ProjectAccountRow(project_id=p.id, alias="editor_a", role="EDITOR", surface_code="web",
                                 credentials_encrypted={"phone": "13800001111"}))
        db.add(VersionRow(project_id=p.id, name="v1.0.0", description="初始版本", status="active"))
        created.append("allmedia")

    if not db.get(ProjectRow, "audit"):
        p = ProjectRow(
            id="audit", code="AUDIT", name="智慧审计平台",
            default_auth={"strategy": "static_token", "options": {"header_name": "Authorization", "scheme": "Bearer "}},
        )
        db.add(p)
        db.flush()
        for u, r in ((admin, "owner"), (qa, "qa")):
            if u:
                db.add(ProjectMemberRow(project_id=p.id, user_id=u.id, role=r))
        db.add(AppSurfaceRow(project_id=p.id, code="web", name="智慧审计 Web", kind="web", base_url="http://127.0.0.1:8301"))
        db.add(ProjectAccountRow(project_id=p.id, alias="auditor_token", role="AUDITOR", surface_code="web",
                                 credentials_encrypted={"token": "demo-audit-token"}))
        db.add(VersionRow(project_id=p.id, name="v1.0.0", description="初始版本", status="active"))
        created.append("audit")

    db.commit()
    return created


def seed_models(data: dict) -> None:
    """为临时平台库写入测试模型，避免依赖开发环境配置。"""
    from aqa.config import ModelsConfig
    from aqa.db.model_configs import SCOPE, encode_models
    from aqa.db.session import session_scope
    from aqa.db.tables import ModelConfigRow

    with session_scope() as db:
        config = ModelsConfig.model_validate(data)
        db.add(ModelConfigRow(scope=SCOPE, config_json=encode_models(config)))
