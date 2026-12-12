---
name: pytest-script
description: 基于 .aqa-context/ 全量项目源码/code_map/库表画像/参考脚本与实时探针（probe_api / probe_ui_page / inspect_image），把已锁定测试用例编写为高稳定、双跑幂等、运行期 100% 命中预期的可重放 pytest 自动化脚本，并通过三态门禁提交。脚本生成与失败自愈使用。
---

# 自动化脚本编写与实跑验证手册（三态门禁 + 双跑幂等版）

## 不可突破的铁律
1. **锁定预期 100% 保真与反永真守卫**：测试用例的每条预期（`E1..En`）都必须有对应的 `check("E1", ...)` 或 `check_ui("E1", ...)`，期望值必须体现 `key_values`（当测试函数使用 `db.query`/`db.scalar` 与非字面量变量动态对账时，守卫会联合核验调用表达式与 SQL 锚点）。**AST 反永真/防稀释守卫**会直接拒绝：把硬编码常量/常量变量传作 `check()` 的 `actual`（如 `check("E1", 200, "==", 200)`）、`actual` 与 `expected` 表达式完全相同的永真断言、以及在要求拒绝码（如 `403`/`401`/`400`）的预期中使用 `in [200, 403]` 混入 `200` 放宽校验！
2. **禁止 0 执行假通过与绕过**：严禁 `pytest.skip`/`xfail`、严禁 `try/except` 吞掉断言失败、严禁把 `check()` 藏在可能为空的 `for` 循环或未命中的 `if` 分支里！平台运行期守卫 `verify_runtime_execution` 会强制核验：**每条预期 `E1..En` 运行期实际执行命中次数必须 `>= 1` 且全部 `passed=True`，且所有 `cleanup_results` 全部 `ok=True`**。
3. **连续双跑幂等门禁**：以 `verdict="passed"` 提交或自愈脚本时，平台会强制执行**连续 2 次独立实跑**（按测试账号加互斥锁防止 SSO 互踢 401）。第 2 次必须与第 1 次同样 100% 绿灯且清理零报错，才能获得 `verification_status="passed"` 准入！
4. **不碰凭证、库表只读、禁直接跑 pytest**：
   - 脚本中绝不出现密码、Token、验证码或 DSN，登录一律使用 `api("别名")`、`page_as("别名")`；
   - `db.query()`/`db.scalar()` 仅允许只读 SELECT；
   - 严禁在 Bash 中直接运行 `pytest`，必须调用 `mcp__aqa__run_tests` 执行并查看平台同步落盘到工作区 `evidence/<run_id>/` 的完整证据。
5. **严禁篡改/重置/删除平台托管账号凭证（强制红线）**：
   - **绝对禁止**对平台托管账号（通过 `api("alias")` 或 `page_as("alias")` 登录的账号）执行修改密码（change-password）、重置密码（reset-password）、注销/删除账号（delete/erasure）或永久封禁操作，否则会导致后续用例与连续双跑幂等性彻底崩溃；
   - 凡测试修改密码、重置密码、安全问题找回或账号注销/删除等破坏性账户流程，**必须在 `setup` 阶段通过注册接口动态注册一个带 `[AQA-TEST]` 标识的临时账号（ephemeral account）**，仅对该临时账号执行登录与改密/删号验证，并在清理回调中妥善回收。

## 写脚本前必做的 `.aqa-context/` 调研与实时探测
不限修改轮次，以**精准、稳定、双跑幂等**为唯一目标：
1. **研读上下文与参考范例**：
   - 先读 `.aqa-context/INDEX.md`、`.aqa-context/project.json` 与 `.aqa-context/assets/reference_scripts/` 中同项目已双跑通过的脚本范例（直接复用成熟的路由、响应解析、造数清理与鉴权写法）；
   - 查阅 `.aqa-context/code_map/backend_apis.md`、`frontend_routes.md` 与用例 `trace` 指向的真实源码文件，100% 确认接口 URL、请求体 DTO、包装字段（如 `code`/`data`/`rows`）与前端路由；
   - 查阅 `.aqa-context/db/<db>/tables/<table>.md`、`account_data_map.md` 与 `dirty_data_report.md`，确认真实表名、列名、状态枚举及现成可用的测试账号靶标数据，规避残留 `[AQA-TEST]` 唯一键冲突。
2. **先探测、再编码（拒绝盲写）**：
   - **接口/权限/对账用例**：编写前先用 `mcp__aqa__probe_api` 探测真实接口入参和响应结构，或用 `mcp__aqa__query_readonly_db` 确认库内数据形态；
   - **UI/跨端用例**：编写前先用 `mcp__aqa__probe_ui_page` 以目标账号只读打开目标页面，直接获取实时渲染后的**分层可交互元素与 `locator_hint`**（`get_by_test_id` / `get_by_role` / `get_by_label` / `get_by_placeholder`）；若需核对视觉布局或对照需求原型图，立刻调用 `mcp__aqa__inspect_image` 做单图精读或“原型图 vs 页面截图”双图比对。
3. **复杂跨端链路善用 `Task` 子智能体**：当用例横跨前后端多仓与多张库表时，可派发 `Task` 只读子智能体分别核查各仓 DTO/选择器/SQL 口径后再编写脚本。

## 文件模板与运行时 API
```python
"""<测试用例标题>"""
from aqa.runtime import check, check_ui

TEST_POINT_ID = "TP-FINOPS-0001"  # 必须与当前测试用例编号完全一致


def test_pm_cannot_list_raw_person_rate(api, db, aqa):
    client = api("pm_lin")
    resp = client.get("/company-api/finops/person-rate/list", params={"pageNum": 1, "pageSize": 50})
    check("E1", resp.status_code, "==", 403)
```

| 夹具 / 函数 | 用法说明 |
| --- | --- |
| `api(alias=None, base="api")` | 返回已登录 `httpx.Client`（`None` 为匿名）；所有请求自动记录至 `http.jsonl` 并受出口白名单保护。 |
| `page_as(alias=None, base="web", path="")` | 返回已登录 Playwright 同步 `Page`（多端协同可同时打开 `admin_web` / `emp_h5`）；失败自动截图、保存 DOM 与 trace。 |
| `db.query(name, sql, params)` / `db.scalar(...)` | 只读查询返回 `list[dict]` / 单值；自动记录 `db.jsonl`。 |
| `aqa.unique("合同")` | 生成带项目 `data_prefix`（如 `[AQA-TEST]`）与随机后缀的唯一标识，**所有写操作造数必须使用它避免双跑撞车**。 |
| `aqa.register_cleanup(fn, label)` | **幂等清理核心**：创建/修改测试数据后立刻登记清理回调；用例结束（无论成败）按 LIFO 逆序执行，且**任何清理异常都会被门禁拦截**。 |
| `aqa.race_burst(fn_or_req, count=10)` / `race_burst` 夹具 | **栅栏同步并发突发原语**：支持传入回调 `fn`/`fn(idx)`、回调列表、或请求字典/列表（自动按账号加锁预热会话防 SSO 互踢），返回 `RaceBurstResult`（含 `biz_success_count`、`server_error_count`、`rejected_count`、`status_counts`、`biz_codes`、`spread_ms`、`responses`）。 |
| `check(exp_id, actual, op, expected, note="")` | op：`== != < <= > >= in not_in contains not_contains matches is_true is_false is_none is_not_none len== len>= len<= subset_of disjoint_from` |
| `check_ui(exp_id, locator, state, expected=None)` | state：`visible hidden text contains_text count enabled disabled value url_contains`（`url_contains` 传 `page`）。 |

## 编写与幂等最佳实践
- **动态列表断言防 0 命中**：绝不要写 `for row in rows: check("E2", ...)`（若 `rows` 为空则 E2 命中 0 次会被门禁拒绝！）；应先断言列表非空或对提取后的集合一次性断言，例如 `check("E2", {r["deptId"] for r in rows}, "disjoint_from", [2020])`。
- **清理回调必须健壮且幂等**：清理回调内部先检查资源是否已创建，删除接口返回成功或“已不存在”均应正常返回；禁止让清理回调抛出未处理异常。
- **金额、库存与数据库账实守恒对账**：使用 `Decimal(str(...))` 或精确到分比对，避免浮点误差；变量名与 SQL 清晰表达字段与表名。编写 **checkout / wallet / order / membership** 等交易与资金类脚本时，必须在操作前后分别采样钱包余额与商品库存/数量（通过接口及/或 `db.scalar`/`db.query`），显式断言 **pre- vs post-balance & stock 守恒不变量**（正常下单：`pre_balance - post_balance == paid_amount` 且 `pre_stock - post_stock == ordered_qty`；被拒绝的负数量/负金额/非法优惠券/无支付升级请求：`post_balance == pre_balance` 且 `post_stock == pre_stock`）。
- **并发竞态与守恒断言**：遇到防重提交、并发审批、库存/余额/优惠券防超卖等用例，优先调用 `res = aqa.race_burst(req_or_fn, count=10)`（或直接注入 `race_burst` 夹具），随后结合 `check()` 校验 `res.biz_success_count`（如 `<= 1` 或 `<= init_stock`）、`res.server_error_count == 0`、`res.spread_ms` 并发汇聚度，并用 `db.scalar(...)` 核验落库守恒（如 `init_stock - final_stock == res.biz_success_count`）。
- **页面定位稳健性**：严格优先 `probe_ui_page` 验证过的 `get_by_test_id` / `get_by_role` / `get_by_label` / `get_by_placeholder` / `get_by_text`，避免脆弱的深层 CSS 与动态 class；页面跳转用 `page.wait_for_url(...)` 或 `check_ui`，禁止 `time.sleep`。
- **接口回归脚本**：纯接口/权限/对账类型用例优先采用 `api(...)` + `db.query(...)`，不启动多余浏览器，保证回归池极速稳定。

## 实跑调试与三态门禁提交流程
1. 在工作目录编写 `test_<case_id小写>.py`，调用 `mcp__aqa__run_tests` 实跑。
2. 每次运行后平台会将完整证据同步至 `evidence/<run_id>/`（含 `http.jsonl`、`db.jsonl`、`trace-*.zip`、`frontend_invariants.jsonl`、`screenshot-*.png`、`dom-*.html`、`outcomes.json`、`stdout.txt`、`stderr.txt`）。
   - 若失败：UI 脚本优先调用 `mcp__aqa__dissect_playwright_trace` 解剖 `trace-*.zip`（直接拿到失败动作时间线、可操作性日志、同刻 XHR/业务报错、弹窗/Toast 状态与关键帧），再结合 `http.jsonl`、`dom-*.html` 及 `mcp__aqa__inspect_image` 查看 `screenshot-*.png`（必要时与需求原型图并排比对），准确区分**脚本写法问题**与**真实产品缺陷**；
   - 若为脚本问题：修正脚本并继续调用 `mcp__aqa__run_tests` 验证，直到彻底解决。
3. **三态准入提交**（平台工作流调用 `mcp__aqa__save_verified_script`；CLI 文件模式调用 `mcp__aqa__submit_script`）：
   - **`verdict="passed"`**：最近一次实跑已全绿且全部预期命中、清理零报错 → 平台将自动执行第 2 次连续幂等实跑；若第 2 次因残留脏数据或状态污染失败，平台会返回二次失败证据，请立即修好清理/隔离逻辑再重新提交；
   - **`verdict="product_defect"`**：脚本本身无语法/收集/定位错误，且证据确凿表明系统行为违背已锁定预期（在 `check()`/`check_ui()` 断言处失败）→ 写清 `defect`（标题、严重度、步骤、预期、实际、根因与代码定位），平台会自动执行 `repro_times` 次隔离重跑并如实记录复现率（如 `3/3` 或 `1/3`）与全套证据；
   - **`verdict="unverified"`**：**仅当被测环境网络不可达/服务离线/依赖环境宕机导致客观无法完成实跑时允许降级使用**，必须在 `verification_note` 中详细记录不可达报错与已核验的静态源码依据。

## 失败自愈规则（配合 triage）
自愈只能修改“怎么做”（定位器、等待、路径、参数结构、响应解析、清理稳健性），**严禁修改“测什么”**（断言操作符与期望值必须与原脚本完全一致），且自愈脚本同样必须通过 `compare_for_heal` + 连续双跑幂等全绿后才允许落库。
