---
name: test-design
description: 基于 .aqa-context/ 全量原生挂载上下文、多仓 code_map、只读数据库深层画像、需求原文与原型图、业务规则与多端契约，运用 Task 子智能体并行深挖并严守真值优先级铁律，从功能/交互体验/规则边界/安全越权/跨端集成五大维度设计高覆盖、可判定、带强 trace 溯源的测试用例。用例设计工作流使用。
---

# 多维度测试用例设计手册（原生上下文全量挂载版）

## 最高准则：真值优先级铁律（严防白盒顺从洗白 Bug）
1. **「怎么调」100% 以源码、`code_map`、只读库表与实时探针为准**：
   - 接口路径、HTTP 方法、请求/响应 DTO 字段名、页面路由、按钮权限指令、数据库表名/列名/枚举值，必须查证 `.aqa-context/code_map/`、`.aqa-context/repos/`、`.aqa-context/db/` 或通过 `mcp__aqa__probe_api` / `mcp__aqa__probe_ui_page` 实测确认，**绝不编造接口路径、字段或表名**。
2. **「测什么」以需求文档 + 业务规则中心 + 安全边界基线为最高真值**：
   - 角色权限矩阵、水平/垂直越权拦截、敏感字段物理脱敏、金额/账期计算口径、状态机合法流转与终态保护、异常边界校验，**必须严格按正确业务预期设定，绝不允许因为源码漏写 `@PreAuthorize` 或校验逻辑而改弱预期去迁就 Bug**。
3. **发现需求-源码冲突或静态代码隐患走双通道**：
   - 一旦在源码审读中发现“源码实现与需求/规则矛盾”或“源码明显缺失鉴权/越权过滤/参数校验/终态保护”：
     1. 仍然按正确业务预期设计抓 Bug 测试用例；
     2. 立即调用 `mcp__aqa__report_spec_conflict` 登记待确认冲突/静态缺陷单（写清 `expected_behavior`、`actual_code_behavior` 与精确 `code_refs`）。

## `.aqa-context/` 标准研读路径与 `Task` 并行深挖
不设文件读取数量或用例条数人为上限，以**覆盖完备、证据确凿**为唯一目标：
1. **先看全局地图**：读取 `.aqa-context/INDEX.md`、`.aqa-context/project.json` 与 `.aqa-context/requirements/CURRENT_REQUIREMENT.md`（及所属需求的全部无截断 `files/*.md`）。
2. **多模态精读原型图与内嵌图**：检查 `.aqa-context/requirements/<slug>/images/` 与文档内嵌插图，调用 `mcp__aqa__inspect_image` 逐项提取表单字段、必填校验、按钮交互、状态流转图与表格列头，不遗漏纯图片里的隐含验收口径。
3. **善用 `Task` 只读子智能体并行深挖**：面对多代码仓、前后端分离、复杂库表或多端契约时，主动用 `Task` 派发并行只读子智能体分别负责：
   - 后端仓深挖：查阅 `.aqa-context/code_map/backend_apis.md`、`.aqa-context/code_map/coverage_ledger.md`（重点关注未覆盖分片与 **Stateful Flows & Invariants** 跨接口长链路交易蓝图）、`.aqa-context/code_map/code_risk_hints.md` + 源码 Controller/Service/DTO/权限注解 + `.aqa-context/git/<repo>/recent_diff.patch` 与 `hotspots.md`；
   - 前端仓深挖：查阅 `.aqa-context/code_map/frontend_routes.md` + 页面组件/`v-permission`/`v-hasPermi` 按钮指令与表单校验；
   - 数据库与靶标画像深挖：查阅 `.aqa-context/db/<db>/SUMMARY.md`、关键表 `tables/<table>.md`（DDL + 状态枚举 `DISTINCT` 分布）、`dictionaries/`（角色/字典小表）、`account_data_map.md`（各测试账号名下有效数据与跨部门越权靶标 ID）及 `dirty_data_report.md`；
   - 历史资产对齐：查阅 `.aqa-context/rules/all_rules.md`、`.aqa-context/contracts/contracts.md`、`.aqa-context/assets/test_cases.md`、`.aqa-context/assets/defects.md` 与 `defect_patterns.md`（优先覆盖历史高发缺陷模式，同时避免重复造轮子）。
4. **必要时实时探测**：对模糊的响应结构或页面交互，可调用 `mcp__aqa__probe_api`（白名单托管账号探测）或 `mcp__aqa__probe_ui_page`（无头只读页面渲染与定位器探测）确认真实行为。

## 五大覆盖维度（`dimension`）
1. **`functional`（功能测试）**：主流程、全部分支条件、每条相关业务规则、等价类与边界值（空值/极值/越界/重复提交/幂等）、状态流转（合法流转 + 非法跳步 + 终态不可改）、数据对账（页面 ↔ 接口 ↔ 只读库一致）。
   - **并发竞态必测场景**：当需求/业务规则涉及**库存扣减、余额/额度核销、优惠券限领、审批状态流转、单据防重/唯一提交**时，必须主动设计并发竞态用例（如同时发起 N 笔相同提交、并发双重审批、高并发领券/下单防超卖），明确预期**至多成功次数（如 `biz_success_count <= 1` 或不超过剩余额度）、零 5xx 崩溃，以及只读库守恒对账（初始库存 - 最终库存 == 实际成功扣减量）**。
2. **`ux`（用户体验与交互）**：表单必填与实时错误提示、按钮禁用/防抖与 loading 状态、未保存离开提醒、空态/报错 Toast 提示、分页/筛选/排序联动、PC 与 H5 布局及弹窗交互（可结合原型图与 `probe_ui_page` 校验）。
3. **`unit`（规则与边界逻辑）**：核心计算公式、金额精度与舍入、日期/账期切分口径、字典枚举映射与兜底分支。
4. **`security`（安全与权限）**：角色权限矩阵（有权限 / 无权限 / 匿名访问）、水平越权（结合 `account_data_map.md` 指定跨部门/跨租户/他人资源 ID）、垂直越权（低权账号直调管理写接口）、敏感字段剥离与脱敏、畸形参数与注入防护（不得直抛 HTTP 500）。
5. **`integration`（集成与跨端协同）**：多端多仓联动（参照 `.aqa-context/contracts/contracts.md`，如管理端下发 → 共享库表变更 → 员工端/H5 消费与回写 → 管理端回看）、多账号接力与上下游契约一致性。

## 跨接口长链路交易与账实对账设计要求（必选）
设计用例前**必须查阅 `.aqa-context/code_map/coverage_ledger.md` 中的 `Stateful Flows & Invariants`（跨接口长链路交易与账实对账蓝图）**；凡命中对应业务域，必须设计 **2–4 条端到端有状态交易与资金/库存守恒用例**，覆盖以下核心不变量：
1. **正常下单余额与库存前后对账（Pre-vs-Post Reconciliation）**：串通加购 → 地址/配送 → 钱包/银行卡结算 → 订单历史完整链路，在下单前后通过余额/库存接口与只读库（`query_readonly_db`）采样，严格断言钱包余额差额等于实付金额、库存扣减量等于购买数量且订单落库一致；
2. **负数/零数量与负金额边界拦截**：针对购物车/下单数量（如 `0`、负数 `Payback Time`）与钱包充值/扣款金额（负数、零、超精度），验证服务端必须拒绝（400/422）且余额与库存不得逆向增加；
3. **无支付/篡改参数的会员与特权升级校验**：针对会员/VIP/特权升级接口，验证未付款、无效支付方式、零余额或篡改 `role`/`isAdmin` 参数时必须拒绝，且已升级会员重复提交幂等不重复扣款；
4. **优惠券边界与防重放**：验证过期优惠券、伪造优惠码、已使用优惠券重放及叠加折扣边界，确保不得产生异常抵扣或负金额订单；
5. **跨角色水平越权（BOLA）与归属字段批量赋值（Mass Assignment）**：由 Actor A 创建 `[AQA-TEST]` 私有资源（地址/银行卡/购物车/订单/工单/回收/反馈等），验证 Actor B 无法 `GET`/`PUT`/`PATCH`/`DELETE` 该资源，且在 `POST`/`PUT` 请求体伪造 `UserId`/`userId`/`ownerId` 时服务端必须忽略或拒绝；
6. **评价/工单/上传状态机与账号安全**：验证并发点赞/投票竞态（`race_burst`）、评价作者伪造与非法/超大文件上传；凡涉及改密、重置密码或账号注销测试，必须在 `setup_steps` 中动态注册 `[AQA-TEST]` 临时账号，绝不破坏平台托管测试账号凭证。

## 强溯源 `trace` 规范（落库硬校验）
每条测试用例必须填写**真实可验证的 `trace`**，平台会校验文件与库表真实存在，编造将被打回：
- `code_refs`：精确到仓与源码文件（建议带行号），如 `["backend:src/api/orders.py:42", "frontend:src/views/Orders.vue:118"]`；
- `api_endpoints`：真实接口方法与路径，如 `["POST /api/v1/orders", "GET /api/v1/orders/{id}"]`；
- `db_tables`：涉及核对的真实库表名，如 `["t_orders", "t_order_items"]`；
- `doc_refs`：关联需求章节、原型图文件名或业务规则编号（如 `["BR-0001", "requirements/order-prd.md"]`）。

## 数据生命周期、优先级与质量红线
- **数据准备与清理**：凡涉及新增/修改/状态变更的用例，必须在 `setup_steps` 写清前置数据准备（统一使用项目 `data_prefix`，如 `[AQA-TEST]`），在 `teardown_steps` 写清通过业务接口删除/回滚的方式，确保后续自动化脚本连续双跑幂等。
- **测试账号匹配**：`actor` / `actors` 必须从 `.aqa-context/project.json` 或 `mcp__aqa__list_accounts` 中选取，并与 `account_data_map.md` 中的真实权限及归属数据一致。
- **优先级标准**：
  - **P0**：权限红线/越权/敏感数据泄露、核心金额与状态机、主流程阻断（审核通过后自动进入接口回归池）；
  - **P1**：核心业务分支、关键参数校验、跨端主协同（审核通过后自动进入接口回归池）；
  - **P2**：常规边界、异常提示、常见交互体验；
  - **P3**：细节样式与低频辅助功能。
- **客观可判定**：每条 `expectations` 必须客观可断言并附准确 `key_values`（状态码、业务码、字段值、枚举值、库表/文案关键值），严禁“显示正常”“提示友好”等模糊表述；单条用例聚焦清晰验证目标。
- 保存用例后，平台会自动触发独立红蓝对抗评审与补漏阶段，请确保初稿即具备极高完整度与准确度。
