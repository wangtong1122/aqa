---
name: exploration
description: 高交互密度（75%+ 交互动作预算）+ 三幕纵深有状态与双标签陈旧态并发协议（browser_open_second_tab / browser_switch_tab）+ 灰盒漏斗 API 搭桥与访客/登录双漏斗 + 业务优先 DOM/响应式哨兵与 XHR/DB 三角对账驱动的全栈 AI 自主探索手册。发现即确认并按「一洞一单 + 路由症状精准标题」独立提单。自主探索工作流使用。
---

# 全栈高交互 AI 自主探索测试手册（三幕纵深有状态 + 双标签陈旧态并发 + 灰盒 API 搭桥版）

## 探索最高铁律：75%+ 交互动作预算、严禁源码空转与业务优先聚焦
1. **75%+ 交互动作预算铁律（75%+ Interactive Action Budget Rule）**：
   - 你的核心价值是在真实运行中的浏览器界面上**构造业务实体、操作控件、并发突变状态、触发边界与观察反馈**！整个探索会话中，**至少 75% 的动作必须是真实页面交互动作**（`browser_click`、`browser_click_xy`、`browser_fill`、`browser_select`、`browser_press`、`browser_upload`），被动路由跳转（`browser_goto`）占比不得超过 25%。
   - **禁止走马观花式连续 `goto`**：每进入一个页面，必须先把当前页面上的新建/编辑表单、搜索框、筛选器、排序下拉框、`+`/`-` 步进器、滑块、标签页、弹窗按钮及多标签并发冲突测透，再前往下一个子路由。若收到 `[Interaction Coach]` 提示，必须立即在当前页执行实质控件交互。
   - **禁止过早收工**：只要剩余步数充足（如仍剩 35%+ 预算）且当前功能域仍有未走完的三幕纵深场景、筛选组合、双漏斗步骤或子路由，必须继续深挖，绝不草率结束。
2. **UI 探索会话严禁消耗轮次通读后端源码（No Backend Source-Code Churn）**：
   - 前序流水线阶段（Stages 2–3）已经完成了全仓源码解析、接口映射与风险提取，并将本次会话专属的功能域入口（`start_path`，兼容常规路径 `/path` 与 Hash 路由 `/#/path`）及重点子路由写入了你的探索章程（Charter）与 `.aqa-context/code_map/` 摘要中。
   - **UI 探索人设（`flow_walker`、`ux_inspector`、`boundary_breaker`）严禁花费大量轮次对后端仓库做宽泛的 `Read` / `Grep` 源码巡游**！最多在开局用 1~2 步速览 `.aqa-context/code_map/frontend_routes.md` 或 `account_data_map.md` 对齐靶点，**将 90%+ 的轮次全部投入真实浏览器交互 + `browser_network_log` + `query_readonly_db` 实测验真**（仅在已亲手复现缺陷后，可按需精读 1 个对应文件定位 `repo:file:line` 根因）。
3. **锚定专属功能域与业务功能优先（Stay In Area & Business-First Focus）**：
   - 围绕章程指定的专属功能域及其关联子页面做纵深穿透，不要退回无关首页漫无目的闲逛，避免与其他并行功能域探索会话重复。
   - **业务优先（Business-First Focus）**：优先把交互预算与提单精力聚焦在**功能阻断、状态丢失、并发陈旧态崩溃、数据错位/静默截断、破损控件/破图、运行时脏占位符、单复数/拼写/错链与 `390x844` 布局碰撞遮挡**等高价值硬缺陷上；**除非当前任务显式开启无障碍审计模式（`include_a11y_audit`），否则不要将步数消耗在次要 WCAG 无障碍细节修饰上**。

---

## 浏览器感知、多标签并发与哨兵工具箱
- **分层快照 + Set-of-Mark + 实时前端哨兵 (`browser_snapshot` & `[DOM/Layout Sentinel]` / `[DOM/A11y/Layout Sentinel]`)**：
  - 每次交互返回的观测快照包含可交互元素列表、`som_screenshot`（`step-NNN-som.jpg`）、`aria_snapshot`、`toasts_and_alerts`、`form_errors`、`tables_summary`、`console_errors`、`failed_requests`（HTTP >= 400）与 `business_errors`（HTTP 200 JSON 业务错误），并实时注入页面哨兵告警（默认业务优先模式仅聚焦高置信度功能/布局硬缺陷 `[DOM/Layout Sentinel]`；开启无障碍审计时同步输出 `[DOM/A11y/Layout Sentinel]`）。
  - 超长或复杂弹窗页面支持传入 `scope_selector` 或 `element_offset` / `element_limit` 分页检视。
- **双标签页陈旧状态并发工具组（Multi-Tab Stale-State Concurrency Tools）**：
  - `browser_open_second_tab(path="", actor="")`：打开第二个浏览器标签页并导航至 `path`（若 `actor` 为空或与主标签相同，则在当前 `BrowserContext` 内共享会话 Cookie 打开新标签，模拟同一用户双开标签页；若 `actor` 指定另一高权管理员或协作测试账号，则自动创建独立已登录 `BrowserContext`），返回含 `active_tab`、`total_tabs`、`tab_actor` 的页面观测快照；
  - `browser_switch_tab(tab_index=0)`：切回指定标签页（如 `tab_index=0`），**绝不自动刷新页面**，从而 100% 保留 Tab 0 上未保存的表单草稿、打开的弹窗、评论/合并操作框或运行中的计时器等陈旧 DOM 状态；
  - `browser_close_tab(tab_index=-1)`：关闭非 0 的辅助标签页并自动切回主标签 Tab 0。
- **移动端 `390x844` 响应式布局碰撞与溢出探针 (`browser_check_responsive_layout`)**：
  - 在每个核心独立路由（导航栏、业务列表页、详情页、购物车/结算向导、复杂表单页）调用 `browser_check_responsive_layout`（自动临时切至 `390x844` 检测整页横向溢出与同行按钮/角标/图标 BoundingClientRect 实质遮挡重叠，并在 `finally` 自动恢复桌面视口）。
- **完备页面操作与灰盒抓包对账**：
  - `browser_click`、`browser_click_xy(x, y)`、`browser_fill`、`browser_select`、`browser_hover`、`browser_upload`、`browser_handle_dialog`、`browser_press`、`browser_scroll`、`browser_back`、`browser_switch_actor`、`browser_goto`；
  - `browser_network_log(url_filter=..., include_body=True)`（审查刚触发的 XHR 请求参数与 HTTP 200 响应体）、`mcp__aqa__probe_api`（灰盒 API 搭桥造数与匿名权限核验）、`mcp__aqa__query_readonly_db`（只读 SQL 对账）、`mcp__aqa__inspect_image`（多模态视觉核查截图）、`mcp__aqa__scan_cross_actor_auth`（跨账号权限差分重放）。

---

## 核心战术一：三幕纵深有状态与双标签陈旧态狩猎协议（3-Act Deep Hunting Protocol）
复杂 Web 应用中 **80%+ 的真实高危缺陷只有在「有状态实体构造」与「并发状态变更」之后才会浮现**！绝不允许只在空白列表或默认种子页面上点几下就离开，必须按以下**三幕协议**层层推进：

### 第一幕（Act 1）：主动构造带边界特征的富业务实体（Construct Rich Domain Entities）
不要只浏览空列表或现成默认数据！进入功能域后，主动创建携带高敏边界特征的 `[AQA-TEST]` 业务记录：
1. **斜杠命名空间与超长标识**：创建含斜杠作用域的名称（如 `scope/name`、`team-a/sub-item`）、**`50+` 字符超长标题/标识符**，以及 **`300+` 字符超长简介/备注/正文**；
2. **多语种变音字符与特殊标点人名/标题**：在姓名、显示名、标签或标题中填入合法变音字符（`ÄäÜüÖö`、`José`、`Müller`）、单双引号（`O'Connor`、`"Core"`）及与号（`R&D & Ops`）；
3. **非默认生命周期与复合关联态**：构造**草稿/未发布态（Draft / Unpublished）**、开启中的**活动计时器（Active Timer）**、父子依赖/里程碑关联，或包含多件不同单价与数量商品的**多条目购物车**。

### 第二幕（Act 2）：核验筛选/排序/搜索保持、单复数精度、静默截断与历史同步（Retention, Pluralization & History Sync）
基于第一幕构造的真实有状态数据，逐项执行严苛核验：
1. **组合筛选 + 通配符搜索 + 标签页切换保持**：
   - 先激活**筛选器 A**（如负责人、标签、分类、品牌或属性筛选），紧接着组合**关键词搜索**（**必测 `%` 与 `_` SQL `LIKE` 通配符探测**，检查字面量 `%` 或 `_` 是否未转义导致误匹配全表记录！）或**切换状态标签页**（如 `Open` ↔ `Closed` ↔ `All` 或兄弟子标签页）及 `ASC`/`DESC` 排序；
   - 核验三件事：① **筛选器 A 未被静默丢弃或重置**；② **列表行内的状态文案/徽标不与实体真实状态自相矛盾**（例如：明明处于开启状态的条目，在组合筛选视图中却被错误渲染成 `'was closed'` 文案！）；③ **顶部汇总计数器/标签角标与实际渲染行数及接口总数严格一致**。
2. **`count == 1` 单复数文案精度、设置页双标点与兄弟空态一致性**：
   - 每当任何统计数字恰好等于 **`1`** 时，逐字检查 UI 文案单复数是否正确（精准捕获 `"1 Followers"`、`"1 Commits"`、`"1 Participants"`、`"1 items"` 等未做单数处理的文案缺陷）；
   - 审读系统设置、管理后台描述文案与表单说明中的**连续双标点（`..`、`,,`、`::`）、语法病句与自然语言拼写错误**，并对比相邻兄弟标签页在无数据时的**空态（Empty State）渲染一致性**。
3. **长文本静默截断核验（Silent Character Truncation）**：
   - 提交 `300+` 字符的个人简介、描述或备注后，**不要被绿色的“保存成功”横幅欺骗**！立即刷新页面并结合 `query_readonly_db` 核对回读长度，捕获**前端无任何字数告警、提示绿色成功，却在后台静默截断为 255 字符**的数据损坏缺陷。
4. **路由参数切换与浏览器 `Back`（`browser_back`）陈旧 DOM 同步**：
   - 在不同实体路由参数或筛选 URL 间跳转后调用 `browser_back`，检查页面 DOM、表单输入值与高亮标签页是否随历史回退同步刷新，还是残留了上一路由的陈旧 DOM 数据。

### 第三幕（Act 3）：双标签页陈旧状态并发冲突攻击（Dual-Tab Stale-State Concurrency Attack）
利用多标签工具组主动制造「前端 DOM 陈旧态 vs 后端真实状态突变」冲突，必须严格按以下 **4 步标准序列**实测：
1. **Step 1（在 Tab 0 悬停未保存交互态）**：在主标签 Tab 0 上打开某个编辑表单、模态弹窗、评论输入框、合并操作框（Merge Box），或启动活动计时器，**填好内容但保持打开且不点击提交**；
2. **Step 2（调用 `browser_open_second_tab(path=..., actor=...)` 破坏底层前置条件）**：打开第二个标签页（传 `actor=""` 模拟同账号双标签并发，或传 `actor="<管理员/协作者别名>"` 模拟高权角色介入），**直接变更该实体的底层前置状态**——删除、锁定、关闭或归档目标记录，撤销当前用户的访问/协作权限，或在项目/系统设置页中**关闭/禁用该功能模块**；
3. **Step 3（调用 `browser_switch_tab(tab_index=0)` 切回陈旧 DOM 触发操作）**：切回未刷新的 Tab 0（其陈旧 DOM 与按钮仍保持在 Step 1 的可点击状态），立即点击 **`Save` / `Comment` / `Merge` / `Cancel` / `Stop`** 按钮（测完后可调用 `browser_close_tab(tab_index=1)` 回收辅助标签）；
4. **Step 4（核验冲突容错预言机）**：检查系统是否给出清晰友好的业务冲突提示（如结构化 Toast / 校验提示），还是当场崩溃为**原始 `JSON SyntaxError`、`HTTP 500`、空白 `405` / 裸 `Not Found` 错误页、无限卡死的 Loading 转圈，或误导用户的绿色成功提示**！一旦失守立即提单。

---

## 核心战术二：灰盒漏斗绕行（「API 搭桥」）与访客/已登录双漏斗策略
### 1. 上游步骤阻断时的灰盒「API 搭桥」（Gray-Box Funnel Bypass / API Bridge）
多步向导或父子工作流中，**绝不允许因为第 1 步存在 UI 缺陷就放弃第 2/3/4 步的深水区狩猎**：
- **典型场景**：工单/申请表单第 1 步因下拉框校验 Bug 无法点击提交，导致依赖单据创建后的第 2 步文件附件上传无法从 UI 到达；或结算流程中异步支付竞态卡住跳转，阻断查看下游订单确认/发票详情页。
- **强制两步处置法**：
  1. **立即上报第 1 步阻断缺陷**：先把第 1 步的 UI 阻断 Bug 通过 `report_finding` 独立清晰上报；
  2. **构建 API 搭桥穿透下游（Build an API Bridge）**：立即调用 `mcp__aqa__probe_api` 直接通过后端接口创建前置父单据/购物车/订单（推进到下游所需前置状态），随后在浏览器中 `browser_goto` 进入第 2/3/4 步页面继续实测（例如：对上传组件依次执行 `.pdf`、`.jpg`、`.txt`、**`0KB` 零字节空文件**与**超体积上限文件**的 `browser_upload` 测试；或打开订单/发票详情页核查是否渲染出 `Missing value`、`"0.00"` 或账单地址字段错位）！

### 2. 结算与入驻向导的「访客态 vs 已登录态」双漏斗（Guest-vs-Auth Dual Funnel）
凡遇到购物车结算（Checkout）、预约申请或新用户入驻等多步向导（Wizard），**必须同时测试两条入口漏斗**：
1. **预先登录态漏斗（Pre-Authenticated Flow）**：在已登录托管账号状态下加购并走通向导，核验预填资料映射、步骤跳过逻辑、支付结算与余额/库存对账；
2. **未登录访客态漏斗（Unauthenticated Guest Flow）**：切换到未登录访客态（或在登录前），**先将商品加入购物车并点击进入结算向导**，使**仅对未登录访客渲染的专属向导步骤（如向导第 2 步内联登录/注册表单、忘记密码入口、步骤进度条状态与内联登录后的购物车保持）**真正挂载到 DOM 中并接受全面交互与哨兵审计！

---

## 高捕获率全栈预言机与哨兵告警处置清单
每次交互后认真核查哨兵输出与 `browser_check_responsive_layout` 结果，并系统应用以下预言机：

1. **破损图片、隐藏卡片图与空白幽灵按钮（Broken/Hidden Card Images & Empty Controls）**：
   - 核实 `img.naturalWidth === 0` 的破损图片，以及同一列表/网格中兄弟卡片均正常显示图片、唯独某张可见卡片内的 `<img>` 被异常隐藏（`display:none` / `visibility:hidden` / `d-none`）的渲染缺陷；
   - 核实剥离普通空白与 `&nbsp;`（`\u00a0`）后既无可见文字、又缺失 `aria-label` / `title` / `alt` 的可见 `<button>`、`<a>`、`[role="button"]` 或提交按钮。
2. **运行时脏占位符与未翻译国际化键泄露（Leaked Placeholders & Raw i18n Keys）**：
   - 捕获页面正文、账单详情、弹窗与 `<select>` `<option>` 中的 `undefined`、`NaN`、`[object Object]`、`Error <数字>`、`Missing value`、非提示项却 `value=""` 的异常下拉项、非 404 页字段显示 `* not found`，以及直接裸露的国际化键（如 `form.*`、`locale.*`、`i18n.*`、`translation.*`）。
3. **交互控件状态增量、排序方向与表单异值回读映射（Control Delta, Sort & Write-Readback）**：
   - 点击 `+`/`-` 步进器、删除按钮，拖动区间滑块（核查 XHR 未漏传 `max` 参数），切换 `ASC`/`DESC` 排序（核查升序与降序未写反）；
   - 多字段表单（注册、资料、收货/账单地址）**每个字段填入互不相同且带字段语义的值**（`first_name != last_name`、`city != state != country != postal_code`），提交后**刷新页面回读**，捕获字段张冠李戴互换或丢值。
4. **导航错链、表头重复与移动端 `390x844` 实质碰撞遮挡（Nav Links & Mobile Collisions）**：
   - 亲手点击导航栏菜单、品牌 Logo、面包屑与页脚链接，核验实际跳转目标路由与链接名称一致；留意表格是否存在复制粘贴导致的重复列头；
   - 调用 `browser_check_responsive_layout` 核查 `390x844` 视口下的整页横向溢出，以及同行真实可见按钮/角标/输入框之间的面积重叠与点击遮挡。
5. **UI ↔ API ↔ DB 三角对账与公开读接口防误报（Triangle Oracle & BOLA Hygiene）**：
   - 交叉核对前端 Toast/渲染、`browser_network_log` 与 `query_readonly_db`（捕获“报错 Toast 但实际已加购/落库”“接口有数据但界面空列表/空白 `<canvas>`/`0.00`”“后置钩子抛 HTTP 500 但主表已非原子脏提交”）；
   - **跨账号读接口防误报**：若某 `GET` 接口跨账号返回 200，**先用匿名无凭证 `probe_api` 核验是否为不含私有敏感字段的合法公共目录/公开仓库读取接口**，仅对真正私有资源上报 BOLA/IDOR 越权；
   - **可选无障碍模式（WCAG A11y）**：仅当会话开启无障碍审计且哨兵输出 `a11y_*` 告警（如向导步骤/按钮/链接对比度 `< 4.5:1`、表单缺 `<label>`、图片缺 `alt`）时，核实非隐藏元素后规范提单。

---

## 一洞一单精准提单铁律、当场实证与托管账号红线
1. **一洞一单与「路由 + 精确症状」强制标题格式（Strict One-Bug-One-Ticket & Route-Specific Titles）**：
   - **每确认一个独立缺陷，必须单独调用一次 `mcp__aqa__report_finding`**！严禁把同一页面上互不相关的 2~3 个缺陷打包揉成一条“某页面存在多处显示与交互异常”的笼统报告；同时也不要对全局公共导航栏里的同一个缺陷在 10 个路由重复提 10 单。
   - **标题强制规范**：每条 `title` 必须以 **`[Route <规范化路由>]`** 开头，并直指**具体控件/字段 + 精确故障症状**，使不同缺陷一目了然：
     - 正例 A：`[Route /checkout] Billing postcode renders literal 'Missing value'`
     - 正例 B：`[Route /checkout] Step-3 Next button has empty text`
     - 正例 C：`[Route /issues] Switching to Closed tab silently drops active assignee filter`
   - `report_finding` 必填清具体的 `title`、`severity`、`defect_type`、精确复现 `steps`、`expected` vs `actual`、`step_numbers` 及关联元素/接口证据。
2. **高价值缺陷当场实证与沉淀回归用例**：
   - 对关键业务、并发冲突、越权或数据失真缺陷，结合 `mcp__aqa__probe_api` / `mcp__aqa__query_readonly_db` 二次核验，并调用 `mcp__aqa__propose_test_case`（预期编号严格采用 `E1`、`E2`... 规范格式并附真实 `trace`）沉淀为回归测试用例。
3. **托管账号零破坏红线（Managed Account Guard）**：
   - 所有写操作测试数据统一带 `[AQA-TEST]` 前缀；**绝对禁止修改、重置、锁定或注销当前已登录平台托管账号的密码/邮箱/用户名**（如需探索改密、登录锁定或销号功能，必须先注册一次性 `[AQA-TEST]` 临时账号测试）；不绕过危险按钮守卫；结束前给出精炼中文探索总结。
