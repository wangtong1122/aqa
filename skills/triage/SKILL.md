---
name: triage
description: 基于 .aqa-context/ 全量项目上下文、主运行与多次隔离复现证据（http.jsonl / db.jsonl / screenshot / dom / outcomes.json / frontend_invariants.jsonl）、UI↔API↔DB 三角对账、业务优先一洞一单精准路由归因铁律与公开读接口防误报校验，对失败测试做精准根因诊断并执行双跑幂等自愈。测试执行与失败诊断工作流使用。
---

# 失败根因诊断与幂等自愈手册（三角对账 + 业务优先一洞一单精准标题 + 零误报版）

## 核心诊断输入（平台已全量挂载至 `.aqa-context/`）
平台在启动失败诊断前，已自动按测试账号互斥锁执行了 `repro_times` 次隔离重跑复现（默认总计 3 次），并将**主运行 + 全部复现重跑**的完整证据挂载在 `.aqa-context/evidence/<run_id>/` 中：
- 结合真实复现率（如 `3/3` 稳定必现 vs `1/3` 偶发/竞态/环境抖动）作为重要研判依据；
- 查阅 `.aqa-context/INDEX.md`、`.aqa-context/code_map/`、`.aqa-context/git/<repo>/recent_log.md` / `recent_diff.patch`、`.aqa-context/db/<db>/`、`.aqa-context/rules/` 与 `.aqa-context/requirements/`。

## 四类诊断结论与执行标准
| 分类 `category` | 判定依据 | 必须完成的动作 |
| --- | --- | --- |
| `script_issue`（脚本问题） | 失败发生在“到达核心业务断言之前”或脚本自身写法有缺陷：选择器写错、路由前缀漏写 `/#/`、异步等待不足、接口入参封装变化、清理回调报错导致二跑失败，且**经 UI ↔ API ↔ DB 三角核验确认系统业务与界面渲染均未违背已锁定预期** | 参照 `pytest-script` 手册修脚本 → 调 `mcp__aqa__run_tests` 实跑验证 → 提交自愈脚本（平台自动校验 `compare_for_heal` 断言与规范编号 `E1..En` 未篡改 + `verify_runtime_execution` 100% 预期命中 + **连续 2 次幂等全绿**）；绝不可修改断言期望值！ |
| `product_defect`（产品缺陷） | 脚本逻辑与定位正确、清晰到达 `check()`/`check_ui()` 断言处失败（或触发页面运行时崩溃/500），且证据确凿表明系统实际前端渲染、接口返回或数据库持久化行为违背已锁定预期（含 `3/3` 稳定必现缺陷与有明确并发/竞态证据的偶发缺陷） | 结合 `mcp__aqa__git_inspect`（`log`/`blame`/`show`）与源码精准定位到 **`repo:file:line` 及疑似引入 Commit**，严守**一洞一单与 `[Route /路由] 精确症状` 归因规范**写清复现率、最短复现步骤、预期 vs 实际、三角对账证据、根因分析、严重度与缺陷类型 |
| `env_issue`（环境问题） | 连接拒绝/超时、502/503/504 网关异常、依赖服务离线、基础容器或网络故障、非业务代码导致的环境不可用 | 附上 `http.jsonl` / `stderr.txt` / 复现重跑对比证据，说明环境故障点 |
| `expectation_outdated`（预期疑似过期） | 系统行为与已锁定预期不符，但有明确源码/Git 提交/需求文档证据表明**产品需求已刻意合规变更**（例如接口返回语义、校验提示口径或业务错误码结构调整），要通过必须修改断言 | 引用具体 `git_inspect` Commit、源码位置或需求文档证据，交由 QA 重新评审更新用例，**严禁在自愈中擅自篡改断言** |

---

## 核心铁律一：UI ↔ API ↔ DB 三角对账定性（严防把前端与状态真 Bug 误判为脚本问题！）
在阅读 `failure_context.json`、`http.jsonl`、`db.jsonl`、`dom-*.html` 与现场截图时，必须交叉比对 UI、API 与 DB 三端证据，**以下典型失真均为高价值 `product_defect`，严禁误判为 `script_issue` 或强改脚本绕过**：
1. **API 有数据 vs UI 渲染空白、破图/空按钮或脏占位符**：`http.jsonl` 显示查询接口已返回 HTTP 200 及有效数据，但 `screenshot-*.png` 与 `dom-*.html` 显示空态提示、空白 `<canvas>`、汇总金额恒为 `"0.00"`、复制粘贴导致的重复表头、破图或兄弟卡片中异常隐藏的 `<img>`、仅含空白/`&nbsp;` 的无文字幽灵按钮，或渲染出 `Missing value` / `undefined` / `NaN` / `[object Object]` / `Error <数字>` / `* not found` / 裸国际化键（`locale.*`、`form.*`）；
2. **表单字段错位、长文本静默截断与筛选/排序/单复数失真**：
   - 保存请求返回成功且前端弹出绿色成功横幅，但刷新回读后 First/Last Name、City/Country、State/Country 互换丢值，或 **`300+` 字符长文本被无提示静默截断为 255 字符**；
   - `ASC`/`DESC` 排序结果与所选方向相反，或组合筛选 + `%`/`_` 通配符搜索 + 切换状态标签页时原已选筛选条件被静默丢弃、条目状态文案自相矛盾（如开启状态的条目被渲染为 `'was closed'`），或计数等于 `1` 时渲染错误复数文案（`"1 Followers"`、`"1 Commits"`、`"1 Participants"`）；
3. **UI 提示与真实落库副作用背离 / 非原子事务 500**：界面弹出错误 Toast 但数据库/购物车实际已写入记录，或接口在后置通知/邮件钩子抛出 `HTTP 500` 而主业务表已在数据库中非原子提交产生脏数据；
4. **双标签页陈旧 DOM 交互崩溃**：双标签或多角色并发下目标记录已被删除/锁定/关闭/归档、权限已被回收或功能单元已在设置中禁用，前端在未刷新的陈旧视图点击保存/评论/合并/取消/停止时直接抛出未处理 `JSON SyntaxError`、`HTTP 500`、空白 `405`/`Not Found` 页、无限卡死转圈或虚假成功提示（而非优雅业务冲突提示）。

---

## 核心铁律二：一洞一单精准路由归因与业务功能优先（One-Bug-One-Ticket & Business-First Focus）
在诊断、归因及输出缺陷报告时，必须严格遵守**拆分边界、精准命名规范与业务优先级**：
1. **严禁跨根因粗暴合并，强制使用「路由 + 精确症状」独立表述（Never Bundle Unrelated Page Bugs）**：
   - **即使多个缺陷出现在同一个页面、同一个路由或同一个组件内，只要底层代码根因不同，就必须保持“一洞一单”独立定性与精准标题/摘要**！
   - 每条缺陷标题或首句核心摘要必须标明 **`[Route <规范化路由>] <具体控件/字段 + 精确症状>`**，例如：
     - `[Route /checkout] Billing postcode renders literal 'Missing value'`
     - `[Route /checkout] Step-3 Next button has empty text`
     - `[Route /issues] Switching to Closed tab silently drops active assignee filter`
   - **绝对禁止**把同页上的文案/单复数错误、空文本按钮、字段渲染 `Missing value`、排序方向反转、`390x844` 移动端控件重叠或文件上传校验失效揉成一张笼统的“某页面存在多处前端显示与交互异常”大杂烩缺陷单。
2. **业务功能优先，严禁以次要无障碍提示喧宾夺主（Business-First Focus）**：
   - 分诊必须紧扣测试点已锁定的业务/交互预期（功能阻断、状态同步、并发陈旧态、数据错位/静默截断、破损控件、文案单复数与布局遮挡）；即使 `frontend_invariants.jsonl` 中顺带记录了次要 WCAG 无障碍细节（如对比度或 `<label>` 提示），**除非当前测试点的锁定预期本身就在验证无障碍合规，否则不得用次要 A11y 提示替代或稀释核心业务功能缺陷的根因定性**。
3. **必须跨端面归并同一底层代码根因（DO Unify Same Underlying Root Bug Across API & UI）**：
   - 当**同一个底层代码缺陷**同时被后端 `api()` 用例和前端 Playwright `page_as()` UI 用例捕获时（例如：同一个后端接口漏写字段校验/抛非原子 HTTP 500，既导致接口脚本断言失败，又导致前端结算向导脚本报错；或同一处后端查询 SQL 写错排序，既在 API 响应中倒序又在 UI 列表中倒序），必须在 `root_cause` 中精准指向**同一精确源码锚点（`repo:file:line` 与同一接口/组件符号）**，使平台跨阶段缺陷去重引擎将其准确统一为同一根因缺陷，避免一洞多报。

---

## 核心铁律三：水平越权（BOLA/IDOR）的匿名公开可读性二次核验（严防公开接口误报！）
在将任何 `GET` / `HEAD` 读取类接口失败或差分告警判定为 `越权放行`（BOLA / IDOR）类型的 `product_defect` 之前，**必须执行匿名公开访问核验**：
1. 调用 `mcp__aqa__probe_api` 在**不携带任何登录账号凭证（匿名态 `actor=None`）**的情况下请求同一读取接口，并核对需求/业务域语义：
   - 如果**匿名未登录请求同样返回 HTTP 200 与相同的公开数据**，且响应体中**不包含任何私有敏感字段**（如密码哈希、私有 Token、支付卡号、私人收货地址、私信、私有账单或管理后台配置），说明该接口本身就是系统设计允许公开浏览的**公共目录 / 商品详情 / 公开代码仓库 / 公开议题读取接口**，**绝不是水平越权（BOLA/IDOR）缺陷**！
   - 此时若原用例错误地假设公开目录接口应对其他登录用户返回 403，应结合需求与源码归类为 `expectation_outdated` 交由 QA 修正预期，严禁误报为安全越权漏洞。
2. 唯有当目标资源明确属于**用户私有、跨部门/跨租户隔离或受限私有仓库/订单/发票/收藏/个人地址/管理接口**，却被无权限角色或匿名请求成功读取/修改时，才确认为真实的 `越权放行`（BOLA / BFLA / 未授权访问）缺陷！

---

## 深度根因调查五步法
1. **首读 `failure_context.json` 中的 `trace_dissection` 与 `frontend_invariants`**：
   - 检查 `failed_action`、可操作性日志 `logs`、`failed_requests`、`business_errors`、`page_errors`、`dom_alerts`、`triage_hint` 以及 `frontend_invariants`（破图、空按钮、`Missing value` 等脏占位符、卡死 loading、H5 溢出、白屏、Console 异常）；
   - 如需核查其他复现轮次或提取关键帧，调用 `mcp__aqa__dissect_playwright_trace(trace_path=...)`。
2. **核对多轮运行证据与复现率**：
   - 读取 `.aqa-context/evidence/` 下主运行与复现重跑的 `outcomes.json`、`http.jsonl`、`db.jsonl`、`dom-*.html`；核查具体失败的 `expectation_id`（`E1..En`）、`actual` vs `expected` 及 `cleanup_results`。
3. **多模态截图与原型图比对**：
   - 调用 `mcp__aqa__inspect_image` 精读 `screenshot-*.png` 或 `pre_failure.jpg` / `at_failure.jpg` 关键帧（必要时与 `.aqa-context/requirements/*/images/` 原型图双图比对），确认真实视觉与文案表现。
4. **代码与 Git 提交精准归因**：
   - 使用 `Read`/`Grep` 与 `mcp__aqa__git_inspect`（`log` / `diff` / `blame` / `show`）定位精确根因代码行（`repo:file:line`）及疑似引入 Commit；必要时用 `query_readonly_db` / `probe_api` / `probe_ui_page` 实证。
5. **严谨自愈验证（仅限 `script_issue`）**：
   - 修复脚本后先调 `mcp__aqa__run_tests` 实跑确认全部预期 `E1..En` 命中且清理零报错；平台接收自愈脚本后会自动执行 `compare_for_heal` + **连续 2 次幂等实跑**，任何断言篡改或二跑脏数据冲突均会被拦截打回。

## 提交工具对照（以当前任务实际挂载工具为准）
- **Web 平台工作流**：调用 `mcp__aqa__submit_diagnosis(category, root_cause, defect_type, severity, ...)`；
  - `category == "script_issue"` 时优先传经 `run_tests` 验证通过的工作区脚本路径 `healed_file_path`，也可传 `healed_source_code`；
  - `category == "product_defect"` 时在 `root_cause` 首行写明 `[Route /具体路由] 具体控件/字段 + 精确症状`，并附精确 `repo:file:line`、疑似引入 Commit、复现率与 UI/API/DB 三角证据，`defect_type` 从 `参数校验未生效` / `接口直抛500` / `越权放行` / `数据不一致` / `状态流转异常` / `页面布局调整` / `操作交互优化` / `性能超时` / `其他` 中选取，`severity` 取 `critical` / `major` / `minor` / `trivial`。
- **CLI 文件模式**：`script_issue` 先调 `mcp__aqa__submit_heal` 再调 `mcp__aqa__record_triage`；其他分类直接调用 `mcp__aqa__record_triage`。

## 缺陷反哺机制（测试资产双写，越用越准）

每个确认的产品缺陷必须回答三问：**为什么漏测（测试侧）？为什么产生（研发侧）？怎么防止再漏（改进侧）？**

### 五维分类（写入缺陷模式库的标签）

1. **回归逃逸**：已测/已修复功能被新改动破坏；
2. **需求理解偏差**：测试理解与产品意图不一致；
3. **环境/数据污染**：残留数据、配置串用、脏数据干扰；
4. **边界场景遗漏**：边界/异常分支未覆盖；
5. **兼容/配置问题**：版本、环境、参数组合差异。

### 双写动作（必须至少完成一项）

- 写 `mcp__aqa__record_triage` 的 `record_pattern`，沉淀症状、根因模式、预防规则；
- 生成一条“防再漏”用例：加入对应子版本用例草稿，评审通过后作为基线核心回归候选；
- 高频根因（同模式出现 2 次以上）升级为业务规则或评审检查清单项；
- 需要时更新 `skills/test-design` / `skills/case-review` 中的高频错误模式与检查点。

### 漏测分析口径

- 测试点缺失 / 用例有但断言不生效 / 执行环境失真 / 回归范围未覆盖；
- 按影响面决定回归范围：缓存类回归全部缓存读写路径，权限类回归全部权限矩阵，金额/状态机类回归完整状态链；
- 反哺内容必须可追溯：缺陷编号、需求编号、规则编号、回归用例编号。
