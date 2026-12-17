"""AQA v2 数据库驱动工作流引擎子包。

按职责拆分原单体 `workflows_db.py`：
- `runtime_bridge`：SSE 事件总线、任务事件广播、DB↔Runtime 配置转换、预期归一化与 pytest 执行封装；
- `defects`：跨阶段 3-in-1 缺陷去重、冲突直报、越权差分沉淀与 Trace 不变量抽取；
- `rules`：业务规则与跨端契约提炼（`rule_extraction`）；
- `design`：五维测试用例设计 + 内嵌红蓝对抗评审（`case_design`）；
- `kb_sharding`：知识库文档分片全量生成、去重合并、覆盖率台账与自动补漏（供 `rules` 与 `design` 复用）；
- `case_import`：历史测试用例导入与分片 AI 转化（`case_import`）；
- `review`：自定义检查清单 AI 用例评审与自动修订（`case_review`）；
- `scripting`：自动化脚本生成与双跑幂等门禁（`script_generation`）；
- `execution`：测试执行、多次隔离复现与失败根因诊断自愈（`test_execution` / `failure_triage`）；
- `exploration`：AI 深度灰盒自主探索与硬哨兵保底沉淀（`exploration`）；
- `autopilot`：一键全自动 7 阶段主控流水线（`full_auto`）。
"""

from aqa.workflows.autopilot import run_full_auto_pipeline, run_project_autopilot
from aqa.workflows.case_import import run_imported_case_design
from aqa.workflows.design import run_case_design
from aqa.workflows.execution import run_test_execution
from aqa.workflows.exploration import PERSONA_PROMPTS, run_exploration
from aqa.workflows.review import run_case_review
from aqa.workflows.rules import run_rule_extraction
from aqa.workflows.runtime_bridge import (
    ALL_BUILTIN_TOOLS,
    EventBus,
    db_to_project_config,
    emit_task_event,
    event_bus,
    expectation_hash,
    finish_task,
    match_case_trace,
)
from aqa.workflows.scripting import run_script_generation

__all__ = [
    "ALL_BUILTIN_TOOLS",
    "PERSONA_PROMPTS",
    "EventBus",
    "db_to_project_config",
    "emit_task_event",
    "event_bus",
    "expectation_hash",
    "finish_task",
    "match_case_trace",
    "run_case_design",
    "run_case_review",
    "run_exploration",
    "run_full_auto_pipeline",
    "run_imported_case_design",
    "run_project_autopilot",
    "run_rule_extraction",
    "run_script_generation",
    "run_test_execution",
]
