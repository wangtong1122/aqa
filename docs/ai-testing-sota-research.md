# AQA AI 测试前沿对标与精简零配置落地报告

> **产品铁律**：**「用户零配置、零新增依赖、零新增按钮，使用简单、效果显著」**。  
> **技术基线**：基于 AQA v2 `bf3fcad`（已完成 [native-context-plan.md](native-context-plan.md) 的原生上下文挂载、红蓝对抗设计、双跑幂等门禁与多模态代理），围绕企业内部业务系统最致命的四类真实缺陷——**跨账号越权、并发竞态超卖、UI 静默异常与失败误分诊**——落地 4 项开箱即用的零配置升级。  
> **安全与边界红线**：不改 [pyproject.toml](../pyproject.toml)（零新增第三方依赖）、不改 [runs_defects.py](../src/aqa/api/routers/runs_defects.py)（保持缺陷人工确认与避坑模式库流转不变）、代码仓与数据库严格只读、账号凭证永不暴露给 Agent。

---

## 1. 调研结论与“反过度设计”收敛原则

### 1.1 四条工程收敛原则

对标 Meta、Google、Microsoft、PortSwigger、OWASP 等大厂与安全社区 2023–2026 年一手实践后，我们发现大量前沿方案虽然在学术评测上指标亮眼，但引入重型外部组件、额外配置表单或高误报噪声，直接违背「使用简单、效果显著」的产品原则。因此本次演进严格执行四条收敛红线：

1. **零新增用户配置与界面按钮**：全部能力寄生在既有一键全自动流水线（`full_auto`）、脚本执行与灰盒探索闭环中自动激活，用户无需理解或填写任何新开关、新令牌。
2. **零新增第三方依赖**：100% 复用现有运行栈（Python 标准库 `zipfile` / `threading` / `ast` + 已安装的 `httpx` / `playwright` / `Pillow`），保持构建体积与环境稳定性不变。
3. **优先盘活平台沉睡金矿**：直接消费平台原本已在录制和托管的高价值资产——`trace-*.zip`、`http.jsonl`、加密多账号池与只读库 `account_data_map`——以最小代码量换取最大真 Bug 检出收益。
4. **确定性防误报优先于盲目扩召回**：自动化越权扫描与前端异常采集均内建多层确定性滤网（HTTP 200 业务错误码感知、空载荷隔离、良性噪声白名单、3/3 连续复现），宁可少报绝不污染缺陷中心。

### 1.2 已主动砍掉的过度设计清单

| 被砍方案 | 原设想内容 | 主动砍掉的工程理由 |
| :--- | :--- | :--- |
| **Proxy-ACH 变异子进程** | 为每条脚本起独立内存篡改变异子进程验证杀虫率 | 执行耗时成倍膨胀，且等价变异体易导致误拦截；改用轻量静态 AST 反永真守卫直击绝大多数假断言，零运行耗时 |
| **多语言 Tree-sitter / SCIP / sqlglot 静态编译器** | 引入多语言解析器 Wheel 与 CI `index.scip` 构建跨文件调用图与 SQL 污点流 | 引入大量原生依赖与跨语言维护包袱，且依赖项目 CI 配合；仅修复现有 `code_map_collector.py` 脏工作区缓存键即可满足需求 |
| **Schemathesis / Hypothesis 有状态模糊器** | 接入第三方 Fuzzer 基于 OpenAPI 暴力生成状态机请求 | 需新增重依赖，面对国内企业 HTTP 200 业务码与强业务前置极易卡死在 400 校验墙或制造测试环境脏数据 |
| **外接 Loki / Jaeger / JaCoCo 遥测与覆盖率连接器** | 要求用户配置日志平台密钥、OTel 网关与后端覆盖率端口 | 强违背“零配置”铁律，运维接入与权限审批成本高，且非隔离网段开放 JaCoCo 端口存在安全风险 |
| **Two-Tier LLM Defect Assessor** | 缺陷入库前再增设双层独立 LLM 反证裁决代理 | 叠床架屋增加额外 Token 与延迟；已有 3 次隔离复现 + 确定性 `trace.zip` 解剖 + 人工确认队列已足以控牢误报 |
| **Diffy 黄金基线存储库** | 持久化维护双跑全量响应快照与噪声掩码表做跨版本全字段比对 | 存储膨胀、接口演进维护成本高，微小非破坏性字段变动即产生大量回归噪音 |
| **AGORA / Daikon 动态不变量挖掘器** | 离线聚合历史 HTTP 流量拟合统计不变量自动生成断言 | 需大量历史洁净流量冷启动，统计拟合出的偶然约束极易在业务演进后演变为持续误报 |
| **独立 Docker 故障注入评测靶场** | 另建多服务容器化靶场与独立评测 CLI | 维护一套独立业务应用成本过高；用纯本地 `ThreadingHTTPServer` + 临时文件集成测试即可在秒级完成全链路确定性回归 |

---

## 2. 主流大厂前沿方案精华对标（一手来源）

| 领域与代表方案 | 一手来源（机构 / 论文 / 官方文档） | 精华机制提炼 | 本次 AQA 落地取舍 |
| :--- | :--- | :--- | :--- |
| **Assured LLMSE / 语义变异 / 即时抓虫** | Meta **TestGen-LLM** (FSE 2024, [arXiv:2402.09171](https://arxiv.org/abs/2402.09171))；**ACH** ([arXiv:2501.12862](https://arxiv.org/abs/2501.12862) \| [Meta Eng Blog](https://engineering.fb.com/2025/02/05/developer-tools/automated-compliance-hardening-ach-mutation-guided-llm-test-generation/))；**JiTTest** ([arXiv:2504.16472](https://arxiv.org/abs/2504.16472), [arXiv:2601.22832](https://arxiv.org/abs/2601.22832)) | 揭示“高通过率 ≠ 高抓虫力”，必须通过确定性漏斗阻断永真/弱断言并防止误报压垮人工评审 | 保留确定性 AST 反永真与 200 放宽拦截；砍掉重型变异子进程与二层 LLM 裁判 |
| **高产变异原则 & 误报抑制** | Google **Mutation Testing** (IEEE TSE 2021, [DOI](https://doi.org/10.1109/TSE.2021.3107634) \| [Testing Blog](https://testing.googleblog.com/2021/04/mutation-testing.html))；**FalseCrashReducer** ([arXiv:2510.02185](https://arxiv.org/abs/2510.02185))；**De-Flake** ([DOI](https://doi.org/10.1109/ICSME46990.2020.00075)) | 过滤“贫瘠/噪点信号”是控误报核心；需基于确定性执行上下文与复现稳定性区分真缺陷与偶发抖动 | 融入 5 层越权防误报过滤、动态噪点键剥离与 `repro_times=2`（3/3 连续复现） |
| **API 越权标准与跨账号差分回放** | **OWASP API Top 10 2023** ([API1 BOLA](https://owasp.org/API-Security/editions/2023/en/0xa1-broken-object-level-authorization/), [API3 BOPLA](https://owasp.org/API-Security/editions/2023/en/0xa3-broken-object-property-level-authorization/), [API5 BFLA](https://owasp.org/API-Security/editions/2023/en/0xa5-broken-function-level-authorization/))；Burp **Autorize** ([GitHub](https://github.com/Quitten/Autorize))；**Akto** ([GitHub](https://github.com/akto-api-security/akto))；**DB-BOLA** (CCS 2024, [DOI](https://doi.org/10.1145/3658644.3670355)) | 捕获高权/租户 A 正常流量后自动替换匿名/低权/跨租户凭证只读重放，结合对象归属与敏感字段差分定位越权 | **全量零配置落地**：直接消费实测 `http.jsonl` + 密文多账号池 + `account_data_map.json` |
| **并发状态机竞态攻击** | PortSwigger **Smashing the State Machine** (Black Hat 2023, [Research](https://portswigger.net/research/smashing-the-state-machine)) | 揭示超限、单点碰撞与 TOCTOU 三类竞态需极低到达离散度才能稳定击穿无锁读写窗口 | **精简落地**：以标准库 `threading.Barrier` 栅栏同步 + 锁内会话预热实现 `aqa.race_burst()` |
| **无障碍树与确定性 Trace 取证** | Microsoft **`@playwright/mcp`** ([GitHub](https://github.com/microsoft/playwright-mcp))；**ARIA Snapshots** ([Docs](https://playwright.dev/python/docs/aria-snapshots))；**Trace Viewer** ([Docs](https://playwright.dev/docs/trace-viewer)) | YAML 无障碍树天然免疫 CSS/DOM 包装改动并穿透 Shadow DOM；`trace.zip` 标准 ZIP 内含动作日志、HAR 与关键帧 | **全量零配置落地**：纯 Python `zipfile` 毫秒级解剖 `trace.zip`，并全量接入 `aria_snapshot()` |
| **视觉-DOM 融合与非侵入 SoM** | **Set-of-Mark** (MSR 2023, [arXiv:2310.11441](https://arxiv.org/abs/2310.11441))；**WebVoyager** (ACL 2024, [arXiv:2401.13919](https://arxiv.org/abs/2401.13919))；**Browser-Use** ([GitHub](https://github.com/browser-use/browser-use)) | 在截图副本而非真实 DOM 上绘制 `[idx]` 编号框（防干扰 SUT 水合或 MutationObserver），显著提升空间定位精度 | **全量零配置落地**：复用已装 Pillow 离线渲染 `*-som.jpg`，原 PNG 字节零修改 |
| **前端静默异常与水合规范** | **React Hydration Errors** ([#418](https://react.dev/errors/418)/[#423](https://react.dev/errors/423)/[#425](https://react.dev/errors/425))；**Vue 3 SSR & ErrorHandler** ([Hydration](https://vuejs.org/guide/scaling-up/ssr.html#hydration-mismatch) \| [API](https://vuejs.org/api/application.html#app-config-errorhandler)) | 水合失配与 ErrorBoundary 常输出至 `console.warn` 而非 `error`，需白名单捕获并结合在途请求计数识别死转圈 | **全量零配置落地**：常驻被动监听器覆盖全部 3 个浏览器入口，以 Advisory 模式零误杀采集 |

---

## 3. 已落地的 4 项零配置高收益能力（附精确代码落点）

```mermaid
flowchart LR
    subgraph Flows["既有一键流程（0 新配置 / 0 新按钮）"]
        F1["用例设计与脚本生成"]
        F2["测试执行与失败分诊"]
        F3["灰盒探索与页面探针"]
    end

    C1["能力 1: 跨账号越权差分检测<br/>diff_replay.py + scan_cross_actor_auth"]
    C2["能力 2: 并发防重与超卖原语<br/>aqa.race_burst()"]
    C3["能力 3: trace.zip 精准分诊 +<br/>AST 反永真 + 脱敏/缓存修复"]
    C4["能力 4: 常驻静默报错监听 +<br/>ARIA / PIL SoM 视觉标号"]

    F1 --> C2 & C3
    F2 --> C3 & C4 & C1
    F3 --> C4 & C1
    C1 & C3 & C4 --> Q["既有缺陷中心 pending_confirm /<br/>failure_context.json（不改 runs_defects.py）"]
```

### 3.1 自动跨账号越权差分检测（BOLA / BFLA / BOPLA / 未鉴权访问）

充分利用 AQA 已托管的多账号密文池与实测 `http.jsonl` 流量，在测试执行与灰盒探索结束后自动执行只读安全差分重放，无需手写越权脚本即可系统检出 4 类高危授权漏洞：

- **只读安全护栏**：仅筛选 `GET`/`HEAD` 及显式只读查询后缀 `POST`（`/list`、`/page`、`/query`、`/search`、`/detail`、`/info`、`/get` 等），**严禁重放 `PUT`/`PATCH`/`DELETE` 或普通写 `POST`**；强制出口域名白名单校验；自动跳过静态资源与公共字典/健康检查路径；对 `/me`、`/profile`、`/menus` 等个人端点跳过已登录挑战者、仅测匿名访问。
- **5 层确定性防误报**：
  1. **HTTP 与业务码过滤**：非 2xx、非 JSON 或 HTTP 200 业务错误码（`code` 非 `0/200/OK/SUCCESS`、`success=false`、`errCode` 非空）直接判安全；
  2. **空载荷过滤**：空数组 `[]`、空对象 `{}`、`total == 0` 判为行级隔离生效；
  3. **动态噪点剥离**：递归移除 `timestamp` / `traceId` / `requestId` / `nonce` / `elapsed_ms` 等动态键；
  4. **4 类正向越权证据**：`unauthenticated_access`（匿名结构匹配）、`bfla_privilege_escalation`（低权访问高权管理路径返回非空同构数据）、`bola_idor`（跨作用域/对象 ID 重叠或返回完全一致的非空记录）、`bopla_sensitive_exposure`（低权/跨界返回未脱敏薪资/身份证/银行卡/成本价/他人联系方式）；
  5. **连续复现与脱敏落库**：默认连续 **3/3 次一致命中**（`1 + repro_times`）才产出缺陷，证据自动脱敏令牌/密码同时保留业务 `code`。
- **精确代码落点**：
  - 核心引擎：[src/aqa/security/diff_replay.py](../src/aqa/security/diff_replay.py)（`run_cross_actor_replay`）
  - 越权靶标机读导出：[src/aqa/context/db_schema_collector.py](../src/aqa/context/db_schema_collector.py#L980-L993)（同步写入 `account_data_map.json`）
  - 自动落库挂钩：[src/aqa/workflows_db.py](../src/aqa/workflows_db.py#L2472-L2600)（`_auto_record_auth_replay_defects`，自动挂接于 `run_test_execution` [L2938](../src/aqa/workflows_db.py#L2938) 与 `run_exploration` [L3914](../src/aqa/workflows_db.py#L3914)）
  - MCP 主动扫描工具：[src/aqa/agent/tools.py](../src/aqa/agent/tools.py#L1006-L1100)（`scan_cross_actor_auth`，已同步至 [skills/exploration/SKILL.md](../skills/exploration/SKILL.md)）

### 3.2 极简并发防重与超卖检测 `aqa.race_burst()`

攻克单线程自动化测试 100% 盲区的库存超卖、重复提交、优惠券复领、余额并发超扣与未捕获并发 500 死锁问题：

- **核心机制**：纯标准库 `threading.Barrier` + `ThreadPoolExecutor` + 已安装 `httpx` 实现（`count` 安全限幅 `2..30`），支持单回调 `fn`/`fn(idx)`、异构回调列表、以及请求字典/列表 3 种目标形态；请求字典模式在起跑前按唯一 `actor` 在 `actor_session_lock` 内预热会话一次（防并发登录触发 SSO 互踢），随后通过栅栏同步齐射，内置 HTTP 200 业务码识别并返回 `RaceBurstResult`，全程线程安全写入 `http.jsonl`。

```python
burst = aqa.race_burst(
    {"actor": "emp_a", "method": "POST", "path": "/api/coupons/claim", "json": {"coupon_id": cid}},
    count=10,
)
check("E1", burst.biz_success_count, "==", 1)       # 仅允许 1 次业务成功，防超领/超卖
check("E2", burst.server_error_count, "==", 0)      # 并发下不允许未捕获 500 / 死锁异常
```

- **精确代码落点**：
  - 并发原语模块：[src/aqa/runtime/race.py](../src/aqa/runtime/race.py)（`race_burst`、`RaceBurstResult`）
  - 运行时转发与并发写锁：[src/aqa/runtime/context.py](../src/aqa/runtime/context.py#L58,L140-L154)（`RunContext._io_lock = threading.RLock()`、`RunContext.race_burst()`）
  - Pytest 夹具与导出：[src/aqa/runtime/plugin.py](../src/aqa/runtime/plugin.py#L69-L72)（`race_burst` fixture）、[src/aqa/runtime/__init__.py](../src/aqa/runtime/__init__.py#L15-L17)（已同步至 [skills/pytest-script/SKILL.md](../skills/pytest-script/SKILL.md) 与 [skills/test-design/SKILL.md](../skills/test-design/SKILL.md)）

### 3.3 盘活现成 `trace.zip` 精准分诊 + 堵住假断言与脱敏小缺陷

立即盘活每次 UI 运行早已录制的 `trace-*.zip`，并一并修复代码审计定位的 4 处高杠杆地基缺陷：

- **`trace.zip` 确定性毫秒级解剖**：纯 Python `zipfile` 安全读取（防 Zip Bomb：单包 ≤ 150MB、单成员 ≤ 5MB、总解压 ≤ 35MB，硬拦截 `..` 与绝对路径穿越）；自动聚合 `*.trace` 动作时间线/可操作性日志（如 `intercepts pointer events`）/`console`/`pageerror`/`frame-snapshot` 弹窗与 Toast、`*.network` HAR + `resources/<sha1>` 脱敏响应体（保留 `code` 识别 HTTP 200 业务异常）、抽取最接近失败时刻的最多 2 张关键帧 JPEG，并输出 `likely_product_defect` / `likely_script_issue` / `likely_env_issue` / `needs_investigation` 分诊提示。
- **AST 反永真断言加固**：静态阻断字面量 `actual`（`check("E1", 200, "==", 200)`）、同函数常量变量 `actual`（`x = 403; check("E1", x, "==", 403)`）、自反永真（`check("E1", r.status_code, "==", r.status_code)`）以及拒绝态预期混入 `200` 放宽（`key_values=["403"]` 时禁写 `in [200, 403]`）；同时完整兼容 `aqa.race_burst()` 动态结果与 `in [401, 403]` 合法断言。
- **高杠杆地基修复**：① 移除 `SENSITIVE_KEYS` 末尾误杀业务字段的 `|code)$`，恢复 `http.jsonl` 业务码取证；② `page_as` 开启 `sources=True` 且 `http.jsonl` 补齐 `actor` 与 `surface`；③ `code_map_collector.py` 脏工作区缓存键追加 `_dirty_<fingerprint[:8]>`，杜绝本地未提交改动读到过期图谱。
- **精确代码落点**：
  - Trace 解剖器：[src/aqa/runtime/trace_dissector.py](../src/aqa/runtime/trace_dissector.py)（`dissect_trace_zip`）
  - AST 守卫加固：[src/aqa/guard/assertions.py](../src/aqa/guard/assertions.py#L120-L395)
  - 脱敏修复与线程安全：[src/aqa/runtime/context.py](../src/aqa/runtime/context.py#L16-L19,L58,L122-L149)
  - 脏仓缓存失效修复：[src/aqa/context/code_map_collector.py](../src/aqa/context/code_map_collector.py#L1172-L1178)
  - 自动分诊注入与 MCP 工具：[src/aqa/workflows_db.py](../src/aqa/workflows_db.py#L3006)、[src/aqa/agent/tools.py](../src/aqa/agent/tools.py#L962-L1005)（`dissect_playwright_trace`）、[src/aqa/runtime/plugin.py](../src/aqa/runtime/plugin.py#L105-L119,L171)（已同步至 [skills/triage/SKILL.md](../skills/triage/SKILL.md)）

| `trace_dissector.py` 分诊信号 | 确定性触发条件 | 对分诊与自愈的价值 |
| :--- | :--- | :--- |
| `likely_product_defect` | 命中断言失败、`pageerror`、非网关 5xx 或 HTTP 200 业务错误码 | 阻止盲目自愈脚本，直接导向产品缺陷复现与取证 |
| `likely_env_issue` | 命中 `502/503/504` 或 `ECONNREFUSED` / DNS / 网络中断（且无业务/断言失败） | 快速识别环境抖动，避免误报污染缺陷中心 |
| `likely_script_issue` | 命中 `TimeoutError` / `strict mode violation` / `intercepts pointer events` 且网络全绿 | 明确引导在 `compare_for_heal` 断言锁下修复定位器 |
| `needs_investigation` | 不满足上述强确定性规则 | 完整保留动作链、DOM 弹窗与关键帧供 Agent 综合研判 |

### 3.4 UI 常驻静默报错监听 + ARIA/截图编号框 SoM

统一多入口页面感知并让每一次 UI 执行、探针与灰盒探索自动成为“前端静默异常雷达”：

- **非侵入视觉-DOM 融合**：统一 `ENHANCED_SNAPSHOT_JS`（弹窗优先 + Open Shadow DOM 与同源 `iframe` 递归穿透 + `<canvas>`/`svg`/可点击叶节点识别 + 精确 `rect` 坐标与 `locator_hint`）；接入 Playwright 原生 `aria_snapshot()`；复用已装 Pillow 在干净 PNG 副本上离线绘制红（弹窗）/青（页面）编号框输出 `*-som.jpg`（宽 ≤ 1280px，原 PNG 字节零改动、零 DOM 污染）；探索器新增坐标点击兜底 `click_xy` / `browser_click_xy`。
- **常驻被动前端不变量监听**：在 `page_as`、`exploration`、`probe_ui_page` 全部 3 个浏览器入口自动挂载 `PassivePageObserver`（监听 `pageerror`、剔除 `ResizeObserver`/`favicon` 噪声的 `console.error`、白名单准入 React `#418/#423/#425`/Hydration/ErrorBoundary 与 Vue Hydration 的 `console.warn`、非出口拦截/非 `ERR_ABORTED` 的 `requestfailed`、以及 XHR/Fetch 4xx/5xx 与 HTTP 200 业务异常）+ `collect_dom_anomalies`（破图、`in_flight === 0` 且持续 > 10s 的卡死 loading、H5 横向溢出 > 24px、白屏）。`page_as` 默认以 Advisory 证据落盘 `frontend_invariants.jsonl` 与 `outcomes.json`，绝不导致存量绿灯脚本误挂。
- **精确代码落点**：
  - 统一感知与被动探针：[src/aqa/runtime/ui_perception.py](../src/aqa/runtime/ui_perception.py)
  - 灰盒探索升级：[src/aqa/exploration.py](../src/aqa/exploration.py#L251-L485)
  - Pytest UI 常驻监听：[src/aqa/runtime/plugin.py](../src/aqa/runtime/plugin.py#L175-L228)
  - 页面探针与日志防爆：[src/aqa/agent/tools.py](../src/aqa/agent/tools.py#L644-L718)（`probe_ui_page`）、[src/aqa/agent/runner.py](../src/aqa/agent/runner.py#L294-L318)（`_extract_tool_result_preview` 对图片块返回 `"[image]"` 杜绝 Base64 撑爆日志）

| 被动信号类别 | 确定性降噪与防误报规则 | 采集方式 |
| :--- | :--- | :--- |
| `console.error` | 自动忽略 `ResizeObserver loop` 与 `favicon.ico` 良性噪声 | `PassivePageObserver` 常驻监听 |
| `console.warn` | 严格白名单准入，仅采集 React `#418/#423/#425`/Hydration/ErrorBoundary 与 Vue Hydration/Unhandled error | `PassivePageObserver` 常驻监听 |
| `requestfailed` | 仅限出口白名单内域名，忽略 `/favicon.ico`、`ERR_ABORTED`、`ERR_BLOCKED_BY_CLIENT` | `PassivePageObserver` 常驻监听 |
| `stuck_loading` | 须同时满足可见 spinner 持续 `> 10s` **且** `window.__aqaInFlight === 0`（无在途请求） | `add_init_script` + `collect_dom_anomalies` |
| `broken_image` / `h5_horizontal_overflow` / `blank_screen` | 忽略 `data:` 内联图与隐藏元素；H5 溢出阈值 `> 24px`；白屏要求 `readyState=complete` 且无可见正文与交互/媒体元素 | `collect_dom_anomalies` 一次性只读快照 |

---

## 4. 用户侧使用方式与验收基线

### 4.1 零感知开箱即用体验

- **0 新配置、0 新按钮、0 新第三方依赖**：前端控制台、项目配置结构与 `pyproject.toml` 均保持不变，现有用户零学习成本。
- **全流程自动激活**：
  - **一键全自动（`full_auto`）与测试执行**：UI 脚本自动录制 `sources=True` Trace 并常驻监听前端静默异常；用例失败时自动解剖 `trace-*.zip` 写入 `failure_context.json`；执行结束后自动消费 `http.jsonl` 跑跨账号只读越权扫描并去重写入既有 `pending_confirm` 队列；
  - **用例设计与脚本生成**：识别并发/防重/超卖/余额业务规则时自动生成 `aqa.race_burst()` 并发断言，静态 AST 守卫自动拦截假断言与 `200` 放宽；
  - **灰盒探索与实时探针**：每步快照自动携带 `aria_snapshot`、PIL 伴生 `som_screenshot` 与 `ui_anomalies`，支持 `browser_click_xy` 与主动调用 `scan_cross_actor_auth`，探索结束自动补扫越权。

### 4.2 工程验收基线

| 验收维度 | 验证命令 / 测试资产 | 验收标准 |
| :--- | :--- | :--- |
| **全量 Python 单测与集成测试** | `uv run pytest -q`（含 [test_lean_sota_upgrades.py](../tests/test_lean_sota_upgrades.py)） | 全部通过、0 失败、纯本地零外网依赖（覆盖脱敏与 15 线程并发写、AST 反永真、`race_burst` 超卖/加锁对比、`trace.zip` 解剖与路径穿越拦截、SoM 原图无损与图片预览脱敏、脏仓缓存、越权 5 层防误报 0 误报与 3/3 复现） |
| **Python 静态规范检查** | `uv run ruff check src tests` | `All checks passed!` |
| **多模态代理层回归** | `cd services/provider-proxy && npm test` | 全部用例通过（51/51） |
| **前端类型检查** | `cd web && npm run typecheck` | 0 TypeScript 错误 |
| **硬边界核验** | `git diff --name-only` | `pyproject.toml` 与 `src/aqa/api/routers/runs_defects.py` 完全未修改 |

### 4.3 演进原则备忘

后续若需继续扩展新能力，仍须坚持“**先在既有零配置闭环内提纯信号，再讨论是否引入新依赖或配置项**”的工程纪律：任何新能力只有在不增加用户认知负担、且可通过纯本地确定性回归测试证明低误报与高抓虫收益时，才允许进入主干。

---

## 附录：核心一手参考资料

1. Meta — *TestGen-LLM* (FSE 2024): https://arxiv.org/abs/2402.09171 | *ACH* (2025): https://arxiv.org/abs/2501.12862 | *Harden & Catch / JiTTest* (2025–2026): https://arxiv.org/abs/2504.16472 , https://arxiv.org/abs/2601.22832
2. Google — *Practical Mutation Testing at Scale* (IEEE TSE 2021): https://doi.org/10.1109/TSE.2021.3107634 | *FalseCrashReducer* (2025): https://arxiv.org/abs/2510.02185 | *De-Flake* (ICSME 2020): https://doi.org/10.1109/ICSME46990.2020.00075
3. OWASP API Security Top 10 (2023): https://owasp.org/API-Security/ | Burp Autorize: https://github.com/Quitten/Autorize | Akto: https://github.com/akto-api-security/akto | DB-BOLA (ACM CCS 2024): https://doi.org/10.1145/3658644.3670355
4. PortSwigger (James Kettle) — *Smashing the State Machine* (Black Hat USA 2023): https://portswigger.net/research/smashing-the-state-machine
5. Microsoft Playwright — `@playwright/mcp`: https://github.com/microsoft/playwright-mcp | ARIA Snapshots: https://playwright.dev/python/docs/aria-snapshots | Trace Viewer: https://playwright.dev/docs/trace-viewer
6. Visual Grounding & Web Agents — *Set-of-Mark* (MSR 2023): https://arxiv.org/abs/2310.11441 | *WebVoyager* (ACL 2024): https://arxiv.org/abs/2401.13919 | Browser-Use: https://github.com/browser-use/browser-use
7. Frontend Hydration & Error Specs — React Errors #418/#423/#425: https://react.dev/errors/418 | Vue 3 SSR Hydration & `errorHandler`: https://vuejs.org/guide/scaling-up/ssr.html#hydration-mismatch , https://vuejs.org/api/application.html#app-config-errorhandler
