# AI 用例生成与基线核心回归

> 本次优化包含四部分：
> 1. AI 生成测试用例不再要求填写固定条数；
> 2. 核心回归测试改为绑定项目基线版本，不再跟子版本关联；
> 3. 核心回归模块支持 AI 生成 P0 候选；
> 4. AQA `test-design` 技能融合 Test-Master 1.4.0 的方法学与反哺机制。

---

## 1. AI 生成测试用例不设固定条数

### 行为

- 「测试用例 → AI 生成用例」弹窗不再显示“目标生成条数”输入；
- 「全自动 AI 测试」弹窗不再显示“目标条数”输入；
- 后端 `GenerateReq.target` 改为可选，`0` / 空表示**按需求复杂度自动决定**；
- 全自动流水线 `target_cases=0` 时，按需求/模块复杂度、接口与页面覆盖、风险密度生成，不强行凑数；
- 历史用例导入的“扩展目标”仍保留（它是导入转化比例，不是需求用例生成上限）。

### 给模型的提示词

```
覆盖维度：functional / ux / unit / security / integration；
不设固定生成条数，请按需求复杂度、业务规则数量、接口/页面覆盖范围、
状态组合与风险密度自行决定用例数量，覆盖完整与高捕获率优先。
```

---

## 2. 核心回归测试改为基线版本

### 数据模型

- `test_cases` 新增 `baseline_regression` 字段；
- 基线核心回归池 = 项目下所有 `baseline_regression=True` 的用例；
- 用例仍属于各自子版本，但回归池属于项目基线；
- 执行记录的 `TestRunRow.version_id` 指向基线版本。

### 加入方式

P0 用例评审通过后，有两种手动加入方式：

1. **测试用例列表**：P0 用例行 →「加入基线回归」；
2. **核心回归测试 → 从子版本 P0 加入**：勾选候选 P0 →「加入基线回归池」。

只允许**已评审通过**的 **P0** 用例加入；P1/P2 不可加入基线核心回归池。

### 执行

核心回归测试页面始终使用基线版本：

- 顶部切换子版本不影响该模块；
- 「一键执行基线回归」创建 `version_id=基线版本` 的回归运行；
- 「按代码改动圈选」也基于基线回归池；
- 「批量生成接口脚本」对基线回归池中的用例生成脚本。

### 与旧数据的关系

- 旧 `in_regression` 字段保留用于子版本历史兼容；
- 新核心回归模块只认 `baseline_regression`；
- 基线驾驶舱/报告的“回归通过率”使用 `baseline_regression` 统计。

---

## 3. 核心回归 AI 生成

入口：**核心回归测试 → AI 生成核心回归用例**。

流程：

1. 选择生成目标子版本（不能选基线，基线只读聚合）；
2. 可填写补充生成目标（如支付回调、审批流、越权、金额守恒）；
3. 后端创建 `case_design` 任务，调用 `test-design` 技能；
4. 生成结果落在所选子版本，状态为待评审；
5. 人工评审通过 P0 后，再手动加入基线核心回归池。

后端接口：

```text
POST /api/v1/projects/{project_id}/baseline-regression/generate
```

请求：

```json
{
  "version_id": "子版本 ID",
  "requirement_id": null,
  "custom_prompt": "重点补支付回调、审批状态流转、跨部门越权",
  "model": null
}
```

---

## 4. 技能融合（Test-Master 1.4.0）

已更新：

```text
skills/test-design/SKILL.md
skills/test-design/references/test-master-fusion.md
skills/test-design/references/ux-test-case-knowledge.md
skills/test-design/references/golden-case-writing-logic.md
skills/triage/SKILL.md
```

融合要点：

- 需求可测性评审与测试点清单先于用例；
- 业务场景 / 边界 / 异常 / 用户使用习惯四分类；
- 等价类、边界值、场景法、状态迁移、判定表、错误推测、Pairwise；
- 步骤与预期一一对应、前置条件写具体数据、命名与优先级规范；
- 正常/边界/异常/脏数据四类测试数据与依赖链清理；
- UX 体验检查点（首屏、危险操作、控件一致、筛选、对比度、技术文本、格式、输入保护、幂等、断网恢复、统计口径）；
- 缺陷反哺：五维分类、5Why、漏测三问、防再漏用例/规则/检查清单双写；
- 探索/评审/线上反馈反哺到缺陷模式、业务规则、评审清单与技能文件。

---

## 5. 验证

- `pytest tests/test_mvp_api.py`：3 passed；
- 前端 `npm run typecheck` / `npm run build`：通过；
- 基线回归 API 已验证：P0 加入成功、P1 加入返回 400、基线池为空执行返回 400；
- Playwright 已验证：
  - AI 生成弹窗无固定条数输入；
  - 全自动弹窗无目标条数输入；
  - 核心回归页面显示“基线版 P0”、候选 P0 弹窗与 AI 生成弹窗正常。
