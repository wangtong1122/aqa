---
name: pytest-script
description: 把已锁定的测试点转成可重放的 pytest 脚本（httpx 接口 / Playwright 页面 / 只读库对账），使用 AQA 运行时的 check()/check_ui() 断言。W2 脚本生成与 W3 自愈使用。
---

# 脚本编写手册（W2 / W3）

## 铁律
1. **预期不可改**：测试点里的每条预期（E1、E2…）都必须有对应的 `check("E1", ...)` 或 `check_ui("E1", ...)`，期望值必须体现预期的 `key_values`。守卫会静态检查，不满足就拒收。
2. **不许绕过**：禁止 `pytest.skip`/`xfail`、禁止 `try/except` 吞掉断言失败、禁止用 `if` 跳过断言。
3. **不碰凭证**：只用 `api("别名")`、`page_as("别名")` 登录，脚本里不出现任何密码、token、验证码。
4. **只读库只读**：`db.query(...)` 只能 SELECT，平台会拦截写操作。
5. **不能直接跑 pytest**：用 `mcp__aqa__run_tests` 执行，结果里有逐条预期的 PASS/FAIL、错误信息和证据路径（截图、DOM、HTTP 日志、Playwright trace）。

## 工具对照（以本次任务实际挂载的工具为准）
| 场景 | CLI 文件模式（`aqa script` / `aqa run`） | Web 控制台平台工作流 |
| --- | --- | --- |
| 读取锁定的测试点 | `mcp__aqa__get_test_point` | 预期已写在任务提示词里 |
| 执行脚本 | `mcp__aqa__run_tests` | 无（由平台在脚本落库后统一执行） |
| W2 提交脚本 | `mcp__aqa__submit_script(verdict=...)` | `mcp__aqa__save_verified_script(source_code, change_reason)`：未通过断言守卫会返回原因，修正后重新提交 |
| W3 提交自愈脚本 | `mcp__aqa__submit_heal` | 放在 `mcp__aqa__submit_diagnosis` 的 `healed_source_code` 字段 |

下文提到的工具如果在本次任务中不存在，按上表换成对应工具；铁律不变。

## 文件模板
```python
"""<测试点标题>"""
from aqa.runtime import check, check_ui

TEST_POINT_ID = "TP-FINOPS-0001"   # 必须与测试点编号一致


def test_pm_cannot_list_raw_person_rate(api, db, aqa):
    client = api("pm_lin")                       # 已登录的 httpx.Client，base_url 为 environment.base_urls["api"]
    resp = client.get("/company-api/finops/person-rate/list", params={"pageNum": 1, "pageSize": 50})
    check("E1", resp.status_code, "==", 403)
```

## 运行时 API
| 夹具 / 函数 | 用法 |
| --- | --- |
| `api(alias=None, base="api")` | 返回已登录的 `httpx.Client`；`alias=None` 为匿名。所有请求自动记录到证据，非白名单主机会被拒绝。 |
| `page_as(alias=None, base="web", path="")` | 返回已登录的 Playwright `Page`（同步 API）；`base` 可选 web / h5 等（见项目配置）。失败时自动截图、保存 DOM 和 trace。 |
| `db.query(name, sql, params)` / `db.scalar(...)` | 只读查询，返回 `list[dict]` / 单值；参数用 `%s` 占位（MySQL）。 |
| `aqa.unique("合同")` | 生成带统一前缀（如 `[AQA-TEST]`）的测试数据名称，写操作必须用它命名，便于清理。 |
| `aqa.register_cleanup(fn, label)` | **强制数据清理登记器**：通过业务接口造数后立刻登记删除/回滚回调；用例结束（无论成功失败）会在 `finally` 按逆序自动清理并记录结果。 |
| `aqa.project.environment.base_urls` | 各端地址（多端交互时用 `page_as("admin_a", base="admin_web")`、`page_as("emp_b", base="emp_h5")` 同时操作多个端）。 |
| `check(exp_id, actual, op, expected, note="")` | op: `== != < <= > >= in not_in contains not_contains matches is_true is_false is_none is_not_none len== len>= len<= subset_of disjoint_from` |
| `check_ui(exp_id, locator, state, expected=None)` | state: `visible hidden text contains_text count enabled disabled value url_contains`（`url_contains` 时 locator 传 page）。带自动等待。 |

## 写法建议
- **接口**：先看测试点步骤里的路径；不确定参数时去被测代码库 Grep Controller/DTO 确认。响应体用 `resp.json()`，注意包装结构（如 `{"code":..,"data":{"rows":[..]}}`），取值前可以先 `check` 状态码。
- **权限/越权**：403/401 或业务码（如 `code != 200`）都可能是“拒绝”的实现方式——以测试点预期为准，不要擅自换判定口径；若系统用业务码表达拒绝而预期写的是 403，这是预期与实现不一致，交给分诊判断，不要改断言。
- **数据隔离**：从响应里提取部门/人员字段，用 `disjoint_from` / `not_in` 断言不包含越权数据，例如 `check("E2", {r["deptId"] for r in rows}, "disjoint_from", [2020, 2021])`。
- **对账**：接口值与 `db.scalar(...)` 比较；金额用 `Decimal` 或四舍五入到分后比较，避免浮点误差。
- **页面定位**：优先 `get_by_role` / `get_by_label` / `get_by_placeholder` / `get_by_text`，其次稳定的 `data-testid`；避免依赖层级很深的 CSS 和动态 class。Element Plus 下拉框通常需要先点输入框再点 `.el-select-dropdown__item` 文本。页面跳转后用 `page.wait_for_url(...)` 或等待关键元素出现，不要 `time.sleep`。
- **写操作与数据生命周期**：数据准备放在测试开头，名称用 `aqa.unique(...)`，创建成功后立刻 `aqa.register_cleanup(lambda: client.post("/delete", json={"id": created_id}), "删除测试记录")`；严禁跳过清理。
- **P0/P1 回归自动化接口用例**：当生成 `regression_api` 类型脚本时，全部采用 `pytest + httpx`（`api("别名")` + `db.query(...)`），不依赖浏览器启动，保证回归快速、稳定、可重复执行。
- **一个测试点一个文件**，可以有多个 `test_` 函数，但每条预期至少被断言一次。

## 调试流程（W2）
1. 读测试点（`mcp__aqa__get_test_point`）→ 必要时读被测代码确认接口/页面。
2. 在工作目录写 `test_<编号小写>.py`。
3. `mcp__aqa__run_tests` 执行；失败就读输出和证据（Read 截图路径、`http.jsonl`、`dom-*.html`），区分是**脚本问题**（路径/参数/定位器/等待）还是**系统真的不符合预期**。
4. 脚本问题 → 修脚本再跑（最多 3 轮修改）。
5. 结论：全部通过 → `mcp__aqa__submit_script(verdict="passed")`；脚本确认无误但系统行为与预期不符 → `mcp__aqa__submit_script(verdict="product_defect", ...)` 并写清实际结果。平台会自动重跑复现两次。

## 自愈（W3）
只允许改“怎么做”：定位器、等待、导航路径、请求参数结构、响应字段的取值路径。**不允许改“测什么”**：断言的操作符和期望值必须与原脚本完全一致，守卫会逐条比对。如果要通过测试就必须改断言，说明需求可能变了——请归类为“预期疑似过期”。
