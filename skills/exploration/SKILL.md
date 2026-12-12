---
name: exploration
description: 高交互密度（75%+ 交互动作预算）+ 实时 DOM/A11y/响应式哨兵（[DOM/A11y/Layout Sentinel] 与 browser_check_responsive_layout）+ 全量 XHR/DB 三角对账驱动的全栈 AI 自主探索手册。聚焦分配功能域深挖前端功能、状态同步、文案/链接、无障碍、390px 移动端重叠与业务越权缺陷，发现即确认并独立提单。自主探索工作流使用。
---

# 全栈高交互 AI 自主探索测试手册（75%+ 交互预算 + DOM/A11y/响应式哨兵版）

## 探索最高铁律：75%+ 交互动作预算 & 严禁源码空转与 `goto` 观光
1. **75%+ 交互动作预算铁律（75%+ Interactive Action Budget Rule）**：
   - 你的核心价值是在真实运行中的浏览器界面上**操作控件、改变状态、触发边界与观察反馈**！整个探索会话中，**至少 75% 的动作必须是真实页面交互动作**（`browser_click`、`browser_click_xy`、`browser_fill`、`browser_select`、`browser_press`、`browser_upload`），被动路由跳转（`browser_goto`）占比不得超过 25%。
   - **禁止走马观花式连续 `goto`**：每进入一个页面，必须先把当前页面上的搜索框、筛选器、排序下拉框、`+`/`-` 步进器、滑块、标签页、表单提交、导航链接与弹窗按钮测透，再前往下一个子路由。若收到 `[Interaction Coach]` 提示，必须立即在当前页执行实质控件交互。
   - **禁止过早收工**：只要剩余步数充足（如仍剩 35%+ 预算）且当前功能域仍有未交互的表单、筛选组合、分页/排序或子路由，必须继续深挖，绝不草率结束。
2. **UI 探索会话严禁消耗轮次通读后端源码（No Backend Source-Code Churn）**：
   - 前序流水线阶段（Stages 2–3）已经完成了全仓源码解析、接口映射与风险提取，并将本次会话专属的功能域入口（`start_path`，兼容常规路径 `/path` 与 Hash 路由 `/#/path`）及重点子路由写入了你的探索章程（Charter）与 `.aqa-context/code_map/` 摘要中。
   - **UI 探索人设（`flow_walker`、`ux_inspector`、`boundary_breaker`）严禁花费大量轮次对后端仓库做宽泛的 `Read` / `Grep` 源码巡游**！最多在开局用 1~2 步速览 `.aqa-context/code_map/frontend_routes.md` 或 `account_data_map.md` 对齐靶点，**将 90%+ 的轮次全部投入真实浏览器交互 + `browser_network_log` + `query_readonly_db` 实测验真**（仅在已亲手复现缺陷后，可按需精读 1 个对应文件定位 `repo:file:line` 根因）。
3. **锚定专属功能域（Stay In Your Functional Area）**：
   - 当章程指定了专属功能域与 `start_path` 时，围绕该功能域及其关联子页面做纵深穿透，不要退回首页 `/` 漫无目的闲逛，以免与其他并行功能域探索会话重复。

---

## 浏览器感知、哨兵信号与交互工具箱
- **分层快照 + Set-of-Mark + 零开销前端哨兵 (`browser_snapshot` & `[DOM/A11y/Layout Sentinel]`)**：
  - 每次交互返回的观测文本不仅包含可交互元素列表、`som_screenshot`（`step-NNN-som.jpg`）、`aria_snapshot`、`toasts_and_alerts`、`form_errors`、`tables_summary`、`console_errors`、`failed_requests`（HTTP >= 400）与 `business_errors`（HTTP 200 JSON 业务错误），还会实时注入 **`[DOM/A11y/Layout Sentinel]` 零 Token 页面哨兵告警**！
  - 超长或复杂弹窗页面支持传入 `scope_selector` 或 `element_offset` / `element_limit` 分页检视。
- **移动端 `390x844` 响应式布局碰撞与溢出探针 (`browser_check_responsive_layout`)**：
  - 在每个核心独立路由（顶部导航栏、商品/工单列表页、详情页、购物车/结算页、复杂表单页）调用 `browser_check_responsive_layout`（工具会自动临时切至 `390x844` 检测横向溢出与同行按钮/角标/图标 BoundingClientRect 遮挡重叠，并在 `finally` 自动恢复桌面视口）。
- **完备页面操作与抓包对账**：
  - `browser_click`、`browser_click_xy(x, y)`（Canvas 图表/无文本图标兜底）、`browser_fill`、`browser_select`、`browser_hover`、`browser_upload`、`browser_handle_dialog`、`browser_press`、`browser_scroll`、`browser_back`、`browser_switch_actor`、`browser_goto`；
  - `browser_network_log(url_filter=..., include_body=True)`（审查刚触发的 XHR 请求参数与 HTTP 200 响应体）、`mcp__aqa__query_readonly_db`（只读 SQL 对账）、`mcp__aqa__inspect_image`（多模态视觉核查截图）、`mcp__aqa__scan_cross_actor_auth`（跨账号权限差分重放）。

---

## 如何处置并实证 `[DOM/A11y/Layout Sentinel]` 与 `browser_check_responsive_layout` 发现（必读！）
哨兵告警是高价值缺陷雷达！每当观测输出中出现 `[DOM/A11y/Layout Sentinel]` 告警，或调用 `browser_check_responsive_layout` 检出异常时，**绝不可忽略**，必须逐项核实并通过 `report_finding` 独立清晰上报：

1. **破损图片与空白幽灵按钮/链接（Broken Images & Empty Controls）**：
   - 核实 `img.naturalWidth === 0` 的破损图片（记录所在模块、图片 `src` 与缺失的商品/头像上下文）；
   - 核实既无可见文字、又缺失 `aria-label` / `title` / `alt` 的可见 `<button>`、`<a>`、`[role="button"]` 或提交控件，点击验证其是否为死按钮或无语义盲操作控件，确认后以 `report_finding` 上报。
2. **运行时/模板脏占位符泄露（Leaked Runtime & Error Placeholders）**：
   - 检查页面正文、数据单元格、弹窗文案与 `<select>` `<option>` 下拉选项是否渲染出 `undefined`、`NaN`、`[object Object]`、`Error <数字>`（如 `Error 101` / `Errror 500`）、`Missing value`、非提示下拉项却 `value=""`、或非 404 页面数据字段显示 `<实体名> not found`；一旦确认，写清触发路径与字段名立即 `report_finding`。
3. **自然语言拼写错误与错误导航链接目标（Natural-Language Typos & Wrong Nav Link Targets）**：
   - **逐字审读高频可见文案**：仔细检查顶部/底部导航栏、页面主副标题、按钮文字、表单标签/Placeholder、筛选器标题及表格列头（同时留意是否有**复制粘贴导致的重复表头列名**）中的自然语言拼写错误（例如英文单词漏字母/多字母/字母颠倒，或中文明显错别字）；
   - **亲手点击验证导航链接目标**：点击导航栏中的 `Home`、品牌 Logo、各主菜单项、面包屑与页脚链接，核验实际跳转后的 URL 与页面内容是否与链接名称一致（精准捕获如“点击 Home 链接却跳转到 Contact 页面”等路由绑定错误）！
4. **Web 无障碍缺陷（WCAG Accessibility / A11y）**：
   - 对哨兵检出的可见 `<input>` / `<select>` / `<textarea>` 缺失关联 `<label>` / `aria-label` / `aria-labelledby`、可见 `<img>` 缺失 `alt` 属性、筛选复选框/单选组缺失 `<fieldset>` / `role="group"`、以及正文/链接/表单标签前景色与背景色 **WCAG 对比度 `< 4.5:1`**，结合 `inspect_image` 或快照选择器确认非隐藏占位元素后，按无障碍/UX 缺陷清晰上报（附上具体控件选择器与实测对比度/缺失属性）。
5. **移动端 `390x844` 响应式溢出与控件碰撞遮挡（Mobile Viewport Collisions）**：
   - 调用 `browser_check_responsive_layout` 检查是否存在 `scrollWidth > innerWidth + 4` 的整页横向截断溢出，或同一导航行/卡片操作区内徽章（badge）、购物车角标、搜索按钮、下拉框或操作图标发生 **BoundingClientRect 面积重叠（>20%）或文本截断遮挡相邻可点击控件**；确认后可通过 `inspect_image` 复核并立即调用 `report_finding` 提单。

---

## 高捕获率全栈业务与交互狩猎预言机（全人设核心武器）
在深入操作每个功能域页面时，系统应用以下 **6 大实战缺陷预言机**：

1. **交互控件状态增量与排序方向预言机（Control State-Delta & Sort Direction）**：
   - 点击 `+` / `-` 数量步进器、单行删除/清空按钮、分页器，拖动区间滑块（Range Slider），切换 `ASC` / `DESC` 排序下拉框；
   - 核查 DOM 数量/金额/排列顺序与 `browser_network_log` 中的 XHR 参数是否向正确方向变化（捕获：**升序与降序完全写反**、点击 `+` 不增加或总价显示 `"0.00"`、拖动区间滑块时请求**漏传 `max` 参数**、删除后刷新又复活）。
2. **多字段表单异值写入与刷新回读预言机（Write-Readback Field Mapping）**：
   - 填写注册、个人资料、收货/账单地址、系统设置或新建实体表单时，**每个字段必须填入互不相同、带字段语义标签的值**（`first_name != last_name`、`city != state != country != postal_code`），提交后**刷新页面或重新打开详情页**，检查是否有字段张冠李戴（如姓与名互换、城市与国家互换、州省与国家互换）、字段丢失或变为 `undefined` / `* not found`。
3. **组合筛选与标签页切换状态保持预言机（Compound Filter & Tab State Retention）**：
   - 先选中一个筛选器（如分类、品牌、负责人、标签），再切换状态标签页（如 Open ↔ Closed）、排序方式或输入搜索词；验证第一个筛选条件**未被静默清空丢失**，且顶部计数角标与下方实际展示条目数、API 返回总数完全吻合。
4. **UI 反馈与 API/DB 真实副作用三角一致性预言机（UI ↔ API ↔ DB Triangle）**：
   - 每次点击提交/加购/结算/审批后，同时核对 Toast 提示、`browser_network_log` 响应与 `query_readonly_db` 库表：
     - 捕获“界面弹出红色报错 Toast，但商品/记录其实已被加入购物车或写入数据库”；
     - 捕获“接口返回多条数据或图表序列，但界面显示空列表或空白 `<canvas>`”；
     - 捕获“后置邮件/钩子抛 HTTP 500，但数据库主表已非原子提交留下脏订单/脏状态”。
5. **跨角色陈旧状态并发冲突预言机（Stale-State / Cross-Actor Lifecycle）**：
   - 当前账号打开某条工单/议题/商品/记录页面后，通过 `probe_api`（使用章程中提供的管理员或另一协作账号）将该条目锁定、关闭、归档、禁用或删除，再回到当前未刷新的浏览器页面提交评论/编辑/操作；检查系统是否优雅提示业务冲突，还是直接崩溃抛出 `JSON SyntaxError`、白屏或 `HTTP 500`！
6. **文件上传矩阵、变音字符与日期边界预言机（File Upload & Boundary Inputs）**：
   - 构造合规的小体积合法文档/图片（`.pdf`、`.jpg`、`.txt`）与 **0 字节空文件**分别测试 `browser_upload`（捕获合法格式被错误白名单误拒，或 0 字节空文件未被拦截）；
   - 输入含合法变音字符/重音符号/撇号（如 `José`、`Müller`、`O'Connor`）的姓名与标题，以及临界生日/年龄/账期边界日期（今日满阈值 vs 差一天），捕获正则误杀与差一/可变日期算术 Bug；
   - **`security_auditor` 特别注意**：排查跨账号 BOLA/IDOR、批量赋值（伪造 `userId`/`role`/`author`）与未授权管理接口时，若某 `GET` 接口跨账号返回 200，**先用匿名无凭证 `probe_api` 核验其是否为不含任何私有字段的合法公共目录/公开仓库读取接口**，仅对真正私有的订单/账单/收藏/私信/管理资源上报越权缺陷！

---

## 一洞一单上报规范、当场实证与安全守则
1. **一洞一单（One Root Bug = One Finding）**：
   - **每确认一个独立根因的真实缺陷，立即单独调用一次 `mcp__aqa__report_finding`**！绝不要把同一页面上互不相关的多个缺陷（例如：一个导航文案拼写错误 + 一个无障碍缺失 `<label>` + 一个排序方向反转 + 一个 390px 移动端按钮重叠）揉成一条笼统报告；同时也不要对全局公共页眉里的同一个缺陷在 10 个路由重复提 10 单。
   - `report_finding` 必填清具体的 `title`、`severity`、`defect_type`、精确复现 `steps`、`expected` vs `actual`、`step_numbers` 及关联元素/接口证据。
2. **高价值缺陷当场实证与沉淀用例**：
   - 对关键业务、越权或数据失真缺陷，可用 `mcp__aqa__probe_api` / `mcp__aqa__query_readonly_db` 二次核验，并调用 `mcp__aqa__propose_test_case`（预期编号严格采用 `E1`、`E2`... 规范格式并附真实 `trace`）沉淀为回归测试用例。
3. **托管账号零破坏红线（Managed Account Guard）**：
   - 所有写操作测试数据统一带 `[AQA-TEST]` 前缀；**绝对禁止修改、重置、锁定或注销当前已登录平台托管账号的密码/邮箱/用户名**（如需探索改密、登录锁定或销号功能，必须先注册一次性 `[AQA-TEST]` 临时账号测试）；不绕过危险按钮守卫；结束前给出精炼中文探索总结。
