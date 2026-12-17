# 知识库文档分片全量生成 + 覆盖率台账 + 未覆盖自动补漏

> 同时覆盖两个工作流：
> 1. **测试用例生成**（`case_design`）：分片生成 → 去重合并 → 逐分片红蓝评审 → 覆盖率台账 → 未覆盖自动补漏；
> 2. **业务规则提炼**（`rule_extraction`）：分片提取规则 → 合并去重 → 文档覆盖率台账 → 未覆盖文档自动补漏。

## 测试用例生成：触发条件

- 任务为 `case_design`（AI 生成测试用例）；
- **未指定关联需求**（`requirement_id=None`）；
- 项目知识库文档数量达到阈值 `_KB_SHARD_TRIGGER_DOCS = 12`；
- `enable_kb_sharding=True`（默认开启；全自动流水线中按代码模块分片时显式关闭，避免嵌套分片）。

## 处理流程

1. **分片规划**（`_plan_knowledge_doc_shards`）
   - 77 份文档自动拆为 **8 个分片**（10/10/10/10/10/9/9/9 份），满足 6–10 片、8–12 份/片；
   - 按文档分类（历史需求 / 历史用例 / 历史缺陷 / 代码扫描）均衡轮询分配，避免某个分片只有单类文档；
   - 文档路径与 `.aqa-context/knowledge/` 物化文件名严格一致：`.aqa-context/knowledge/001_xxx.md`。
2. **分片并发生成**（并发 4）
   - 每个分片独立派发 `case_design` 子智能体（`test-design` 技能），提示词列出本分片全部文档完整路径，强制逐份阅读；
   - 每条用例 `trace.doc_refs` 至少包含本分片一份文档完整路径，`rule_codes` 引用相关业务规则编号；
   - 不设固定生成条数；
   - 保存工具返回 `uncovered_docs`，模型继续补齐本分片未覆盖文档。
3. **去重合并**
   - 保存时按标准化标题 + 内容签名（模块 + 步骤 + 预期）去重；
   - 分片间重复用例不重复落库，已落库用例的 `trace.doc_refs` / `rule_ids` 合并补全；
   - 与版本已有用例重复的会跳过并记录。
4. **逐分片红蓝对抗评审**
   - 每个分片单独跑 `case_review` 智能体，审查 `trace.doc_refs` 真实性、白盒顺从、规范与漏测场景；
   - 评审 `missing_scenarios` 自动实例化并计入 `supplemented_case_ids`；
   - 多个评审结果聚合进 `critic_review`（`review_ids`、`per_shard`）。
5. **覆盖率台账**
   - 统计对象：本任务生成的有效用例（不含 rejected/deprecated）；
   - 文档覆盖：`trace.doc_refs` 归一化后匹配知识库文档（支持完整路径、文件名、标题等写法）；
   - 规则覆盖：`rule_ids` 匹配 active 业务规则；
   - 输出 `docs_total/docs_covered/uncovered_docs`、`rules_total/rules_covered/uncovered_rules`、覆盖百分比、未识别引用等。
6. **未覆盖自动补漏**
   - 最大补漏轮次 `_KB_GAP_FILL_MAX_ROUNDS = 2`，无新增用例立即停止，避免无限循环；
   - 未覆盖文档按每批最多 10 份、未覆盖规则按每批最多 15 条组合为补漏子任务（并发 4）；
   - 补漏工具强制每条用例至少覆盖本批一个待补漏文档或一条待补漏规则；
   - 补漏用例 ID 单独记录在 `gap_fill_case_ids`。
7. **结果落库**
   - 保留 `created_case_ids`、`stage1_case_ids`、`supplemented_case_ids`、`count`、`turns`、`critic_review`、`agent_telemetry`；
   - 新增 `gap_fill_case_ids`、`coverage`、`coverage_before_gap_fill`、`sharding`、`shard_errors`；
   - 单任务模式（文档不足阈值或指定需求以外的全量生成）也会输出 `coverage`。

## 任务结果 `coverage` 示例

```json
{
  "mode": "kb_sharded",
  "docs_total": 77,
  "docs_covered": 77,
  "docs_coverage_percent": 100.0,
  "uncovered_docs": [],
  "rules_total": 115,
  "rules_covered": 115,
  "rules_coverage_percent": 100.0,
  "uncovered_rules": [],
  "gap_fill_rounds": 1,
  "gap_fill_added_cases": 12,
  "shards_total": 8,
  "dedupe_merged": 5,
  "dedupe_skipped": 2
}
```

## 任务工作台 UI

- 顶部摘要行显示：`文档覆盖 35/77 · 规则覆盖 44/115`；
- 「产出结果与统计摘要」Tab 展示：
  - 分片全量模式 / 分片完成数 / 去重合并数；
  - 文档覆盖进度条、业务规则覆盖进度条；
  - 自动补漏轮次与新增条数；
  - 可展开的未覆盖文档清单、未覆盖规则清单；
  - 全部覆盖时显示成功提示。

## 业务规则提炼：分片、覆盖率与自动补漏

`run_rule_extraction` 同样按知识库文档分片（复用 `_plan_knowledge_doc_shards`，阈值 12 份文档）：

1. 扫描代码库后刷新知识库文档清单；若用户选择「仅使用已勾选资料」，则范围限定为所选文档 + 本次代码扫描文档；
2. 文档数 ≥ 12 时拆为 6–10 个分片，每个分片独立派发 `rule_extraction` 智能体：
   - 提示词列出本分片全部文档完整路径，要求逐份精读；
   - 规则 `trace.doc_refs` 优先引用本分片文档路径；
   - 通过 `save_business_rules` 批量保存，工具返回 `uncovered_docs`；
   - 并行写库使用锁保护，同名规则自动合并 `trace.doc_refs` / `code_refs` / `api_endpoints` / `db_tables`，不丢失溯源；
3. 分片完成后统计规则提炼覆盖率台账：
   - `docs_total/docs_covered/docs_coverage_percent/uncovered_docs`（本任务新增/更新规则的 `trace.doc_refs` 对文档的覆盖）；
   - `rules_created`、`rules_updated`、`rules_touched`、`rules_total`（项目当前生效规则总数）；
   - `gap_fill_rounds`、`gap_fill_added_rules`；
4. 对未被任何规则 doc_refs 覆盖的文档自动补漏：按每批最多 10 份拆分子任务，强制每条补漏规则 `trace.doc_refs` 至少包含本批一份文档，最多 2 轮、无新增规则立即停止；
5. 任务结果写入 `coverage`、`coverage_before_gap_fill`、`sharding`、`rules_created`、`rules_updated`、`contracts_saved` 等字段；单任务模式（文档 < 12）也会输出 `coverage`（`mode="rules_single"`）。

任务工作台对规则提炼任务会展示：
- 顶部：`文档覆盖 X/Y · 规则新增 N 条`；
- 摘要 Tab：`文档覆盖（规则 doc_refs）` 进度条、`规则提炼产出（新增/更新）`、当前项目生效规则总数、未覆盖文档清单、自动补漏轮次与新增规则数。

## 代码位置

```text
src/aqa/context/hub.py            # knowledge_doc_filename 统一知识库文档路径命名
src/aqa/workflows/kb_sharding.py  # 分片规划、覆盖率台账、去重保存、分片评审、规则分片提炼与自动补漏
src/aqa/workflows/rules.py        # rule_extraction 接入知识库分片与单任务覆盖率
src/aqa/workflows/design.py       # case_design 接入知识库分片、自动条数与单任务覆盖率
src/aqa/workflows/autopilot.py    # 模块分片关闭嵌套 KB 分片并透传覆盖率统计
src/aqa/sandbox_driver/dispatcher.py # case_design 任务读取 enable_kb_sharding 参数
web/src/components/PageTaskWorkbench.vue # 覆盖率台账展示（用例生成 / 规则提炼）
tests/test_kb_doc_sharding.py     # 用例分片与规则分片、去重、覆盖率与补漏端到端（mock LLM）测试
```
