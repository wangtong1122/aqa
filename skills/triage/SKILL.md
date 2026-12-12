---
name: triage
description: 基于 .aqa-context/ 全量项目上下文、主运行与多次隔离复现证据（http.jsonl / db.jsonl / screenshot / dom / outcomes.json）、inspect_image 多模态截图核验与 git_inspect 提交溯源，对失败测试做精准根因诊断（product_defect / script_issue / env_issue / expectation_outdated）并执行双跑幂等自愈。测试执行与失败诊断工作流使用。
---

# 失败根因诊断与幂等自愈手册

## 核心诊断输入（平台已全量挂载至 `.aqa-context/`）
平台在启动失败诊断前，已自动按测试账号互斥锁执行了 `repro_times` 次隔离重跑复现（默认总计 3 次），并将**主运行 + 全部复现重跑**的完整证据挂载在 `.aqa-context/evidence/<run_id>/` 中：
- 结合真实复现率（如 `3/3` 稳定必现 vs `1/3` 偶发/竞态/环境抖动）作为重要研判依据；
- 查阅 `.aqa-context/INDEX.md`、`.aqa-context/code_map/`、`.aqa-context/git/<repo>/recent_log.md` / `recent_diff.patch`、`.aqa-context/db/<db>/`、`.aqa-context/rules/` 与 `.aqa-context/requirements/`。

## 四类诊断结论与执行标准
| 分类 `category` | 判定依据 | 必须完成的动作 |
| --- | --- | --- |
| `script_issue`（脚本问题） | 失败发生在“到达核心业务断言之前”或脚本自身写法有缺陷：定位器失效、等待不足、接口路径/参数封装变化、清理回调报错导致二跑失败，而**系统业务行为并未违背已锁定预期** | 参照 `pytest-script` 手册修脚本 → 调 `mcp__aqa__run_tests` 实跑验证 → 提交自愈脚本（平台自动校验 `compare_for_heal` 断言未篡改 + `verify_runtime_execution` 100% 预期命中 + **连续 2 次幂等全绿**）；绝不可修改断言期望值！ |
| `product_defect`（产品缺陷） | 脚本逻辑正确、清晰到达 `check()`/`check_ui()` 断言处失败，且证据确凿表明系统实际行为违背已锁定预期（含 `3/3` 稳定必现缺陷与有明确并发/竞态证据的偶发缺陷） | 结合 `mcp__aqa__git_inspect`（`log`/`blame`/`show`）与源码精准定位到 **`repo:file:line` 及疑似引入 Commit**，写清复现率、最短复现步骤、预期 vs 实际、根因分析、严重度与缺陷类型 |
| `env_issue`（环境问题） | 连接拒绝/超时、502/503/504 网关异常、依赖服务离线、测试数据或基础配置损坏、账号被锁或非业务代码导致的环境抖动 | 附上 `http.jsonl` / `stderr.txt` / 复现重跑对比证据，说明环境故障点 |
| `expectation_outdated`（预期疑似过期） | 系统行为与已锁定预期不符，但有明确源码/Git 提交/需求文档证据表明**产品需求已刻意变更**（例如接口返回语义、校验规则或业务码口径调整），要通过必须修改断言 | 引用具体 `git_inspect` Commit、源码位置或需求文档证据，交由 QA 重新评审更新用例，**严禁在自愈中擅自篡改断言** |

## 深度根因调查步骤
1. **首读 `failure_context.json` 中的 `trace_dissection` 与 `frontend_invariants`（最快定性）**：
   - 平台在启动诊断前已自动解析首个 `trace-*.zip` 并聚合 `outcomes.json`/`frontend_invariants.jsonl`，直接写入 `.aqa-context/failure_context.json` 的 `trace_dissection`（含 `failed_action`、动作时间线与可操作性日志 `logs`、`failed_requests`、`business_errors`、`page_errors`、`dom_alerts` 及 `triage_hint`）和 `frontend_invariants`（破图/卡死 loading/H5 溢出/白屏/Console 异常）；
   - 如需检查 `.aqa-context/evidence/` 中其他复现轮次的 `trace-*.zip` 或提取失败前后关键帧图片，立即调用 `mcp__aqa__dissect_playwright_trace(trace_path=...)`；
   - 据此确定性区分三类根因：动作超时/严格模式冲突/遮挡且同刻网络与控制台全干净 → 倾向 `script_issue`；出现 HTTP 500、HTTP 200 业务错误码、`page_errors` 或断言值违背业务预期 → 倾向 `product_defect`；出现 502/503/504、`ERR_CONNECTION_REFUSED` / 域名不可达 → 倾向 `env_issue`。
2. **核对多轮运行证据与复现率**：
   - 读取 `.aqa-context/evidence/` 下主运行与各次复现重跑的 `outcomes.json`、`stdout.txt`、`stderr.txt`、`http.jsonl`、`db.jsonl`、`dom-*.html`；
   - 核查具体失败的 `expectation_id`（`E1..En`）、`actual` vs `expected`、以及 `cleanup_results` 是否有清理异常。
3. **多模态截图与原型图比对**：
   - 若存在 `screenshot-*.png` 或 `dissect_playwright_trace` 提取的 `pre_failure.jpg` / `at_failure.jpg` 关键帧，务必调用 `mcp__aqa__inspect_image` 精读失败现场截图（检查是否出现白屏、Toast 报错、弹窗遮挡、表单校验提示、错位或未登录跳转）；
   - 如涉及 UI/交互差异，把需求原型图（`.aqa-context/requirements/*/images/`）与失败截图一起传入 `mcp__aqa__inspect_image` 做双图逐项比对。
4. **代码与 Git 提交精准归因**：
   - 使用 `Read`/`Grep` 与 `mcp__aqa__git_inspect`（`log` / `diff` / `blame` / `show`）追踪关联接口/组件近期变更，定位根因代码行（`repo:file:line`）及疑似引入的 Commit Hash 与提交说明；
   - 必要时派发 `Task` 只读子智能体并行核查前后端源码与数据库状态（`mcp__aqa__query_readonly_db` / `mcp__aqa__probe_api` / `mcp__aqa__probe_ui_page`）。
5. **严谨自愈验证（仅限 `script_issue`）**：
   - 先把修复后的脚本写入工作区并调用 `mcp__aqa__run_tests` 实跑确认全部预期命中且清理无报错；
   - 记住：平台收到自愈脚本后会自动执行 `compare_for_heal` + **连续 2 次幂等实跑**，任何一次失败或断言变动都会被拒收并返回详细诊断信息，收到拒收后请继续修复直至彻底通过。

## 提交工具对照（以当前任务实际挂载工具为准）
- **Web 平台工作流**：调用 `mcp__aqa__submit_diagnosis(category, root_cause, defect_type, severity, ...)`；
  - `category == "script_issue"` 时同时提交 `healed_source_code`（经 `run_tests` 确认过，平台自动跑双跑幂等门禁）；
  - `category == "product_defect"` 时在 `root_cause` 中写明 `repo:file:line`、疑似引入 Commit、复现率与关键请求/响应/库表证据，`defect_type` 从 `参数校验未生效` / `接口直抛500` / `越权放行` / `数据不一致` / `状态流转异常` / `页面布局调整` / `操作交互优化` / `性能超时` / `其他` 中选取，`severity` 取 `critical` / `major` / `minor` / `trivial`。
- **CLI 文件模式**：`script_issue` 先调 `mcp__aqa__submit_heal` 再调 `mcp__aqa__record_triage`；其他分类直接调用 `mcp__aqa__record_triage`。

## 误报控制底线
- 绝不把脚本定位问题或一次性网络抖动硬报成 `product_defect`；
- 权限类“拒绝”可能以 HTTP 403、401 或业务错误码表达：若系统确实拒绝了越权操作，只是表达形式与原锁定预期不同，应归类为 `expectation_outdated`（交由 QA 调整预期口径），而非误报缺陷或篡改断言。
