---
name: triage
description: 对失败的测试做分诊——产品缺陷 / 脚本问题（并自愈）/ 环境问题 / 预期疑似过期；读取证据、给出可复核的依据。W3 执行与分诊使用。
---

# 失败分诊手册（W3）

## 四类结论
| 分类 | 判断依据 | 你要做的 |
| --- | --- | --- |
| `script_issue` 脚本问题 | 失败发生在“到达断言之前”：定位器找不到、页面结构/文案调整、接口路径或参数结构变化、等待不足；而业务行为本身没有违背预期 | 按 pytest-script 手册修脚本 → `mcp__aqa__run_tests` 验证通过 → `mcp__aqa__submit_heal` 提交（守卫会检查断言没变）→ `mcp__aqa__record_triage(category="script_issue")` |
| `product_defect` 产品缺陷 | 脚本正确到达断言，系统实际行为与**已锁定的预期**不符，且证据清楚（状态码、响应数据、页面显示、库内数据） | `mcp__aqa__record_triage(category="product_defect", defect=...)`，写清最短复现步骤、预期、实际、**根因分析**与**缺陷类型**（`参数校验未生效`/`接口直抛500`/`越权放行`/`数据不一致`/`状态流转异常`/`页面布局调整`/`操作交互优化`/`性能超时`/`其他`）。平台会自动重跑两次确认复现 |
| `env_issue` 环境问题 | 连接拒绝/超时、5xx 网关错误、登录服务不可用、测试数据缺失或被他人改动 | `mcp__aqa__record_triage(category="env_issue")`，说明证据 |
| `expectation_outdated` 预期疑似过期 | 系统行为与预期不符，但有迹象表明是**需求变了**（文档/代码近期改动、行为明显是有意设计、要通过测试就必须改断言） | `mcp__aqa__record_triage(category="expectation_outdated")`，引用文档或代码依据。由 QA 重新审核测试点 |

## 工具对照（以本次任务实际挂载的工具为准）
| 动作 | CLI 文件模式（`aqa run`） | Web 控制台平台工作流 |
| --- | --- | --- |
| 记录分诊结论 | `mcp__aqa__record_triage(category=..., defect=...)` | `mcp__aqa__submit_diagnosis(category, root_cause, defect_type, severity)`；`severity` 取 `critical`(致命) / `major`(严重) / `minor`(一般) / `trivial`(提示) |
| 提交自愈脚本 | `mcp__aqa__run_tests` 验证后 `mcp__aqa__submit_heal` | 同一次 `submit_diagnosis` 中填写 `healed_source_code`（平台做断言防篡改比对；该模式不提供 `run_tests`） |

平台工作流里，每个失败用例同样必须且只能提交一次 `submit_diagnosis`；失败输出、预期结果与当前脚本已写在任务提示词中。

## 工作步骤
1. 读失败输出：哪条预期（E 编号）失败、actual 与 expected 是什么、报错发生在哪一行。
2. 读证据：`http.jsonl`（请求与响应）、`screenshot-*.png`、`dom-*.html`、`db.jsonl`。截图可以直接 Read。
3. 必要时读被测代码确认接口/页面现状（只读）。
4. 下结论前自问：
   - 如果是产品缺陷，开发看到证据能否认同？证据是否只来自一次偶发？
   - 如果判脚本问题，修改后的脚本是否仍然在验证同一件事？
5. 每个失败的测试点必须且只能调用一次 `mcp__aqa__record_triage`。

## 误报控制
- 误报（把脚本/环境问题报成缺陷）会直接伤害平台可信度。证据不足时宁可判 `env_issue` 或 `expectation_outdated` 并说明原因，也不要硬报缺陷。
- 权限类“拒绝”可能以 HTTP 403、401 或业务码表达：如果系统确实拒绝了，只是表达方式与预期不同，这属于 `expectation_outdated`（预期需要 QA 调整口径），不是产品缺陷，也不要改断言。
