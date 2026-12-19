-- MySQL 8.0，先执行建表迁移。用独立连接串行执行，遇错立即回滚。
-- 在已安装 AQA 的可信终端生成哈希，交互输入独立的强密码：
-- python -c "from getpass import getpass; from aqa.db.auth_hash import hash_password; print(hash_password(getpass()))"
-- 若不存在 admin，先在同一连接 SET @aqa_admin_hash = '由 hash_password 生成的完整 Argon2id 哈希';
-- 已有账号、全局默认清单、报告模板和配额保持原样。本文件不创建演示账号。
SET NAMES utf8mb4;
SET @aqa_old_mode = @@SESSION.sql_mode;
SET SESSION sql_mode = CONCAT_WS(',', NULLIF(@aqa_old_mode, ''), 'STRICT_ALL_TABLES');
START TRANSACTION;

-- 缺少合法格式的哈希时让 password_hash 的 NOT NULL 约束终止初始化。
INSERT INTO users (id, username, display_name, role, password_hash, is_active, created_at)
SELECT UUID(), 'admin', '平台管理员', 'admin',
       IF(REGEXP_LIKE(@aqa_admin_hash,
           '^[$]argon2id[$]v=19[$]m=[0-9]+,t=[0-9]+,p=[0-9]+[$][a-zA-Z0-9+/]+[$][a-zA-Z0-9+/]+$', 'c'),
          @aqa_admin_hash, NULL), 1, UTC_TIMESTAMP(6)
FROM (SELECT 1) AS seed LEFT JOIN users AS u ON u.username = 'admin'
WHERE u.id IS NULL;

-- 迁移 0009 正常情况下已创建此行。补缺时使用迁移中的默认容量。
INSERT INTO resource_quotas (scope, capacity)
SELECT 'global', 4
FROM (SELECT 1) AS seed LEFT JOIN resource_quotas AS q ON q.scope = 'global'
WHERE q.scope IS NULL;

INSERT INTO review_checklists
    (id, project_id, name, description, prompt_instructions, items, is_default, updated_at)
SELECT UUID(), NULL, '标准六维用例评审检查清单（默认）',
    '检查需求完整性、业务规则一致性、预期可判定性、权限越权、数据清理与 P0/P1 优先级合理性。',
    '请逐条对照检查清单与项目业务规则严格评审；凡存在阻断项问题的用例必须标记为 needs_revision 并给出可直接替换的修订建议。',
    '[
    {"id": "CK-1", "title": "需求与原型覆盖完整", "rule": "文档与原型中的每个主流程、分支、按钮、异常提示都应有对应用例", "severity": "blocking", "enabled": true},
    {"id": "CK-2", "title": "与业务规则中心一致", "rule": "用例前置条件和预期不得与已启用的业务规则矛盾", "severity": "blocking", "enabled": true},
    {"id": "CK-3", "title": "预期结果客观可判定", "rule": "禁止出现“页面正常”“提示友好”等模糊描述，必须有明确状态码、数值、字段或文案及 key_values", "severity": "blocking", "enabled": true},
    {"id": "CK-4", "title": "权限与多账号隔离覆盖", "rule": "敏感接口和跨部门/跨端功能必须包含无权限、越权或跨账号验证用例", "severity": "blocking", "enabled": true},
    {"id": "CK-5", "title": "写操作数据准备与清理明确", "rule": "所有新增/修改/删除用例必须写明 setup_steps 和 teardown_steps，且命名含统一前缀", "severity": "blocking", "enabled": true},
    {"id": "CK-6", "title": "P0/P1 回归优先级合理", "rule": "P0/P1 将自动纳入接口自动化回归池，确保核心业务与安全红线不漏标、纯样式细节不误标 P0", "severity": "advisory", "enabled": true}
    ]', 1, UTC_TIMESTAMP(6)
FROM (SELECT 1) AS seed
LEFT JOIN review_checklists AS c ON c.project_id IS NULL AND c.is_default = 1
WHERE c.id IS NULL;

INSERT INTO report_templates
    (id, project_id, name, description, template_md, is_default, updated_at)
SELECT UUID(), NULL, '标准版本测试报告模板（默认）',
    '按版本汇总发布门禁、KPI、需求覆盖、P0/P1 回归率、缺陷级别/类型分布及明细。',
    '# {{ project.name }} · {{ version.name }} 版本测试报告

> 生成时间：{{ generated_at }} | 上线质量评估：**{{ gate.decision_cn }}**（{% if gate.quality_score is not none %}质量评分 {{ gate.quality_score }} / 100{% else %}质量评分：未评估{% endif %}{% if gate.scope_level == "partial" %} · 局部范围结论{% endif %}）

## 1. 版本测试结论与上线建议

{{ gate.summary }}

### 上线前检查清单
| 检查项 | 结果 | 说明 |
| :--- | :---: | :--- |
{% for item in gate.checklist -%}
| {{ item.label }} | {{ "通过" if item.passed else "未通过" }} | {{ item.detail }} |
{% endfor %}

## 2. 版本测试概览

| 指标 | 数值 |
| :--- | :---: |
| 纳入版本需求数 | {{ stats.requirements }} |
| 生效业务规则数 | {{ stats.active_rules }} |
| 测试用例总数（已通过生效 / 待评审） | {{ stats.cases_total }}（{{ stats.cases_approved }} / {{ stats.cases_in_review }}） |
| 回归用例数（P0 / P1 接口自动化） | {{ stats.regression_total }} |
| P0 必测用例（已执行 / 总数，通过） | {{ stats.p0_summary.executed }} / {{ stats.p0_summary.total }}（通过 {{ stats.p0_summary.passed }}） |
| 最新可执行用例执行覆盖 / 通过率 | {{ stats.exec_coverage }} · {{ stats.exec_pass_rate }} |
| 最新回归用例执行覆盖 / 通过率 | {{ stats.reg_coverage }} · {{ stats.reg_pass_rate }} |
| 缺陷总数（致命 / 严重 / 一般 / 提示） | {{ stats.defects_total }}（{{ stats.sev.critical }} / {{ stats.sev.major }} / {{ stats.sev.minor }} / {{ stats.sev.trivial }}） |
| 未修复缺陷 / 已关闭缺陷 / 误报率 | {{ stats.defects_open }} / {{ stats.defects_closed }} / {{ stats.fp_rate }} |

{% if stats.layered_coverage is defined and stats.layered_coverage %}
### 接口分层覆盖率（{{ stats.layered_coverage.api.total }} 个接口）
{% if stats.layered_coverage.is_unbounded_scope %}
> **范围边界提示**：{{ stats.layered_coverage.unknown_scope_note }}
{% endif %}
| 覆盖层级 | 已覆盖 / 总数 | 占比 |
| :--- | :---: | :---: |
| 设计提及（用例声明） | {{ stats.layered_coverage.api.design_mentioned }} / {{ stats.layered_coverage.api.total }} | {{ stats.layered_coverage.api.design_pct }}% |
| 真实访问（运行流量） | {{ stats.layered_coverage.api.runtime_visited }} / {{ stats.layered_coverage.api.total }} | {{ stats.layered_coverage.api.runtime_pct }}% |
| 断言命中（有效结果） | {{ stats.layered_coverage.api.assertion_hit }} / {{ stats.layered_coverage.api.total }} | {{ stats.layered_coverage.api.assertion_hit_pct }}% |
| 断言通过（未过期且通过） | {{ stats.layered_coverage.api.assertion_passed }} / {{ stats.layered_coverage.api.total }} | {{ stats.layered_coverage.api.assertion_passed_pct }}% |
{% endif %}

## 3. 需求测试覆盖明细

| 需求名称 | 用例总数 | 已生效 | 回归 P0/P1 | 关联未修复缺陷 |
| :--- | :---: | :---: | :---: | :---: |
{% for r in requirements -%}
| {{ r.title }} | {{ r.total_cases }} | {{ r.approved_cases }} | {{ r.regression_cases }} | {{ r.open_defects }} |
{% endfor %}

## 4. 缺陷分布（按类型）

| 缺陷类型 | 数量 |
| :--- | :---: |
{% for dtype, cnt in stats.by_type.items() -%}
| {{ dtype }} | {{ cnt }} |
{% else -%}
| 无 | 0 |
{% endfor %}

## 5. 缺陷明细

{% if defects %}
| 编号 | 级别 | 类型 | 状态 | 标题 | 关联用例 | 原因分析 |
| :--- | :---: | :---: | :---: | :--- | :---: | :--- |
{% for d in defects -%}
| {{ d.code }} | {{ d.severity_cn }} | {{ d.defect_type }} | {{ d.status_cn }} | {{ d.title }} | {{ d.test_case_code or "-" }} | {{ (d.root_cause or "-") | replace("
", " ") }} |
{% endfor %}
{% else %}
本版本暂无记录缺陷。
{% endif %}
', 1, UTC_TIMESTAMP(6)
FROM (SELECT 1) AS seed
LEFT JOIN report_templates AS t ON t.project_id IS NULL AND t.is_default = 1
WHERE t.id IS NULL;

COMMIT;
SET SESSION sql_mode = @aqa_old_mode;
SET @aqa_admin_hash = NULL;
