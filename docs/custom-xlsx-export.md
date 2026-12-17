# 缺陷中心与测试用例自定义批量导出（xlsx）

> 支持按预设标准模板列（BUG 列表 / 测试用例）导出，也可按需自定义勾选附加内部字段。

## 1. 功能入口

- **缺陷中心**：右上角「批量导出 xlsx」按钮；
- **测试用例工作台**：右上角「批量导出 xlsx」按钮。

导出弹窗支持：

1. **导出范围**：选中项 / 当前筛选结果 / 全部；
2. **自定义列**：默认勾选模板列，可勾选附加内部字段（如缺陷编号、缺陷类型、用例编号、关联需求、知识库依据等），支持恢复模板列 / 全选 / 清空；
3. **自定义文件名**：不填则默认为 `{版本名}-BUG列表.xlsx` / `{版本名}-测试用例.xlsx`；
4. 未勾选任何列时，后端自动使用模板默认列。

## 2. 模板与字段映射

### 2.1 缺陷导出（sheet：`BUG列表`）

默认列与模板一致：

| 列 | 来源 |
| :--- | :--- |
| BUG归属 | 缺陷所属版本名 |
| BUG模块 | 绑定用例模块 → 关联需求标题 → 缺陷类型 |
| 环境 | 固定「测试环境」 |
| 严重程度 | critical→P1、major→P2、minor→P3、trivial→P4 |
| 概率 | `必现` 或 `偶现（复现次数/总次数）` |
| 发现时间 | 缺陷创建时间（单元格格式 `yyyy年m月d日`） |
| 问题描述 | 缺陷标题 + 复现步骤 + 预期 + 实际 + 根因分析 |
| bug发现者 | confirmed_by / created_by.user / AQA平台 |
| BUG修复责任人 | 预留（created_by.fixer / assignee，当前为空） |
| 处理结果 | closed→已验证通过、open→待修复、pending_confirm→待确认、rejected_fp→不予处理 |

样式：表头填充 `#FFEEAD`、Arial 10 加粗、居中换行、细边框；数据 微软雅黑 10、自动换行；列宽与模板一致。

### 2.2 测试用例导出（sheet：`测试用例`）

默认列与模板一致：

`一级模块 / 二级模块 / 三级模块 / 四级模块 / 用例名称 / 优先级 / 用例类型 / 测试层级 / 前置条件 / 步骤描述 / 预期结果 / 第一轮测试 / 第二轮测试 / 备注 / 是否回归用例 / 是否导入系统`

- 模块路径按 `-` / `/` / `>` 拆分为最多 4 级；
- 用例类型按维度映射（functional→功能测试、ux→UI 测试、unit→单元测试、security→安全测试、integration→集成测试）；
- 测试层级按维度映射（功能/场景/边界/安全/组合）；
- 第一轮/第二轮测试读取该用例最近两次执行结果（通过/不通过/异常/跳过）；
- 备注包含关联需求、设计依据、清理步骤；
- 是否回归用例：命中 `baseline_regression` / `in_regression` 为「是」；是否导入系统默认「是」。

样式：表头填充 `#D9E1F2`、宋体 11 加粗、居中换行、细边框；数据 宋体 11、自动换行；列宽与模板一致。

## 3. 后端接口

```text
GET  /api/v1/projects/{project_id}/versions/{version_id}/defects/export-options
POST /api/v1/projects/{project_id}/versions/{version_id}/defects/export

GET  /api/v1/projects/{project_id}/versions/{version_id}/test-cases/export-options
POST /api/v1/projects/{project_id}/versions/{version_id}/test-cases/export
```

POST 请求体（均可选）：

```json
{
  "defect_ids": ["..."],
  "severity": "critical",
  "defect_type": "参数校验未生效",
  "status": "open",
  "keyword": "...",
  "columns": ["bug_owner", "bug_module", "..."],
  "filename": "S.2.42.1-BUG列表.xlsx"
}
```

测试用例导出对应使用 `case_ids`、`requirement_id`、`dimension`、`priority`、`status`、`keyword`、`columns`、`filename`。

- 基线版本聚合导出全部子版本数据；子版本仅导出本版本；
- 响应头 `X-Export-Count` 返回导出行数，`Content-Disposition` 带 UTF-8 文件名。

## 4. 实现位置

```text
src/aqa/export_xlsx.py                  # xlsx 生成、模板样式、字段映射
src/aqa/api/routers/runs_defects.py     # 缺陷导出接口
src/aqa/api/routers/test_cases.py       # 用例导出接口
web/src/api/client.ts                   # postDownload 下载封装
web/src/api/index.ts                    # exportOptions / exportXlsx API
web/src/views/DefectsView.vue           # 缺陷导出弹窗与勾选
web/src/views/TestCasesView.vue         # 用例导出弹窗与勾选
```
