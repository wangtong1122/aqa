# ProjectPilot FinOps 项目知识库

> 本文件由团队维护、AI 在每轮任务中阅读。发现新的业务规则、接口约定或踩坑，请补充到这里。

## 1. 系统拓扑
- **PC Web**：Vue 3 + Element Plus（`data-agent/apps/web`）
- **H5 移动端**：Vue 3 + Vant 4（`data-agent/apps/h5`）
- **后端微服务**：Spring Cloud（`finops-backend/`），对外统一走 `finops-gateway`（默认 `:9000`），业务接口前缀 `/company-api/finops/*` 与 `/company-api/anonymous/*`。
- **AI 平台后端**：NestJS（`data-agent/apps/api`），前缀 `/data-agent-api/*`。

## 2. 核心角色与权限红线
- **多租户与部门隔离**：测试环境基准公司 `companyId=100`；两个主要业务部门为 `dept_id=2010`（能力应用中心，含平台室 `2011`）与 `dept_id=2020`（用户运营中心，含存量运营团队 `2021`）。
- **单价红线**：`can_view_raw_rate = 0` 的角色（如项目经理 `pm_lin`、`dept_zhou`，普通员工 `staff_li`）**严禁**看到原始日单价（`actual_daily_rate`）或调用人员原始单价接口，且列表接口不可泄露跨部门人员记录。
- **角色分工**：
  - `EXEC_LEADER`（如 `leader_zhang`、`exec_chen`、`dept_zhao`）：只读经营数据，可看原始单价，**不可**访问系统管理接口或执行业务写/删除接口。
  - `PROJ_MGR`（如 `pm_lin`、`dept_zhou`）：可维护本部门项目的收入、其他成本、人员投入，不可跨部门修改，不可看原始单价。
  - `STAFF`（如 `staff_li`）：`OWN_PROJECTS` 范围（仅参与项目 `105`、`137`），无经营总览权限，仅本人投入填报。
  - `SYS_ADMIN`（如 `sys_admin`）：用户/角色/部门/审计管理，无经营数据范围。

## 3. 常见接口约定
- 网关认证走 HttpOnly Cookie `finops_session`，配合请求头 `x-web-platform: pc-emp`、`x-company-id`、`x-team-id`（由运行时 `api("别名")` 自动注入）。
- 业务响应多为 `{"code": 200, "msg": "...", "data": ...}` 或 Spring HTTP 状态码（401/403）；写断言前请查对应 Controller / 全局异常处理器确认实际返回结构。
- 默认基准账期：`2026-09`（2026-01 ~ 2026-09 基准演示数据）；双口径配置 `CAL-2026-V1`。
- 写操作测试必须使用 `aqa.unique(...)`（统一前缀 `[AQA-TEST]`），并在结束后尽量清理。
