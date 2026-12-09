/**
 * @fileoverview 缺陷中心常量枚举、历史批量导入示例模板与 18 字段证据链解析工具
 * Defect Center Constants, Historical Batch Import Templates & 18-Field Evidence Normalizers.
 *
 * 将纯数据转换与大段示例模板从 `DefectsView.vue` 解耦，保持视图组件轻量聚焦交互：
 * 1. 全量流转状态、分诊写回状态、严重度与来源筛选选项定义；
 * 2. JSON / YAML 历史缺陷批量导入内置示例模板；
 * 3. API Trace、数据库 Before/After Diff、疑似源码定位、原始步骤与同类风险目标规范化提取器。
 */

import type {
  DefectItem,
  HomologousRiskTarget,
} from '@/types/domain';
import { safeJsonStringify } from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Normalized Evidence View Interfaces (证据链规范化展示模型)
// -----------------------------------------------------------------------------

/** 规范化后的 API 请求/响应链路追踪结构 */
export interface ParsedApiTrace {
  /** HTTP 请求方法 */
  method: string;
  /** 请求路径或完整 URL */
  url: string;
  /** 响应 HTTP 状态码 */
  status: string;
  /** 请求耗时（毫秒） */
  durationMs?: number;
  /** 请求头快照 */
  requestHeaders?: unknown;
  /** 请求体载荷 */
  requestBody?: unknown;
  /** 响应头快照 */
  responseHeaders?: unknown;
  /** 响应体载荷 */
  responseBody?: unknown;
}

/** 规范化后的数据库行级变更对比项 */
export interface ParsedDbDiffRow {
  /** 发生变更的数据表名 */
  table: string;
  /** 记录主键或唯一业务标识 */
  key: string;
  /** 变更字段列名 */
  field: string;
  /** 变更动作 (`ADDED` | `REMOVED` | `CHANGED`) */
  changeType: string;
  /** 变更前序列化值 */
  before: string;
  /** 变更后序列化值 */
  after: string;
}

/** 规范化后的知识图谱疑似源码定位项 */
export interface ParsedSuspectedCode {
  /** 疑似源码文件路径 */
  filePath: string;
  /** 关联类/方法符号名 */
  symbol?: string;
  /** 命中的源码行号 */
  line?: number | string;
  /** 归因相关度分值 */
  score?: number;
  /** 关联因果说明 */
  reason?: string;
}

// -----------------------------------------------------------------------------
// 2. Select Options & Batch Import Templates (筛选项与批量导入模板)
// -----------------------------------------------------------------------------

/** 缺陷列表筛选器支持的全量状态选项 */
export const DEFECT_STATUS_OPTIONS = [
  { value: 'OPEN', label: '待处理 (OPEN)' },
  { value: 'CONFIRMED', label: '已确认 (CONFIRMED)' },
  { value: 'IN_PROGRESS', label: '修复中 (IN_PROGRESS)' },
  { value: 'FIXED', label: '已修复 (FIXED)' },
  { value: 'FALSE_POSITIVE', label: '误报 (FALSE_POSITIVE)' },
  { value: 'WONT_FIX', label: '暂不修复 (WONT_FIX)' },
  { value: 'DUPLICATE', label: '重复 (DUPLICATE)' },
  { value: 'TRIAGED', label: '已分拣 (TRIAGED)' },
  { value: 'REGRESSION_ADDED', label: '已沉淀回归' },
];

/** 缺陷分诊面板支持写回的核心流转状态（与 `PATCH /api/v1/defects/:defectId` 校验集对齐） */
export const TRIAGE_STATUS_OPTIONS = [
  { value: 'OPEN', label: 'OPEN · 待处理' },
  { value: 'CONFIRMED', label: 'CONFIRMED · 已确认' },
  { value: 'IN_PROGRESS', label: 'IN_PROGRESS · 修复中' },
  { value: 'FIXED', label: 'FIXED · 已修复' },
  { value: 'FALSE_POSITIVE', label: 'FALSE_POSITIVE · 误报' },
  { value: 'WONT_FIX', label: 'WONT_FIX · 暂不修复' },
  { value: 'DUPLICATE', label: 'DUPLICATE · 重复缺陷' },
];

/** 五级严重度下拉选项 */
export const SEVERITY_OPTIONS = [
  { value: 'CRITICAL', label: 'CRITICAL · P0 致命' },
  { value: 'HIGH', label: 'HIGH · P1 严重' },
  { value: 'MEDIUM', label: 'MEDIUM · P2 中等' },
  { value: 'LOW', label: 'LOW · P3 较低' },
  { value: 'INFO', label: 'INFO · 提示' },
];

/** 缺陷来源下拉筛选项 (`AUTO` / `MANUAL` / `IMPORTED`) */
export const SOURCE_FILTER_OPTIONS = [
  { value: 'ALL', label: '全部来源' },
  { value: 'AUTO', label: 'AI 自动发现' },
  { value: 'MANUAL', label: '人工录入' },
  { value: 'IMPORTED', label: '批量导入' },
];

/** 人工录入历史缺陷的初始状态选项 */
export const MANUAL_DEFECT_STATUS_OPTIONS = [
  { value: 'FIXED', label: '已修复 · 沉淀防复发 (FIXED)' },
  { value: 'OPEN', label: '待修复 · 持续跟踪 (OPEN)' },
  { value: 'CONFIRMED', label: '已确认 · 排期修复 (CONFIRMED)' },
];

/**
 * 历史缺陷批量导入 JSON 示例模板：
 * 展示完整必填字段（标题、分类、严重度、预期/实际、根因与防复发规则），供用户一键填入调试。
 */
export const BATCH_IMPORT_JSON_TEMPLATE = JSON.stringify(
  [
    {
      title: '合同跨部门重复创建同编号漏洞（历史缺陷防复发）',
      category: 'BUSINESS_RULE_VIOLATION',
      severity: 'HIGH',
      status: 'FIXED',
      affectedModule: '合同管理',
      affectedEndpoint: 'POST /api/v1/contracts',
      reportedBy: 'qa-lead',
      occurredAt: '2026-09-18',
      expectedBehavior: '相同合同编号在跨部门或并发提交时应返回 409/400 唯一性冲突并阻止落库',
      actualBehavior: '不同部门并发提交相同合同编号导致出现两条重复主记录，破坏收入核算唯一约束',
      rootCause: '唯一校验仅按当前部门条件查询，未覆盖全局租户级合同编号索引与并发幂等锁',
      preventionRule: '所有单据编号类写接口必须校验租户级全局唯一性并纳入永久回归测试与同类单据扫描',
    },
    {
      title: '未授权只读角色访问人员原始日单价明细（脱敏红线）',
      category: 'SECURITY_PERMISSION',
      severity: 'CRITICAL',
      status: 'FIXED',
      affectedModule: '成本核算',
      affectedEndpoint: 'GET /api/v1/finops/person-rates',
      reportedBy: 'sec-owner',
      occurredAt: '2026-10-05',
      expectedBehavior: '普通查看角色禁止查看原始人员日单价，仅允许查看脱敏或汇总指标',
      actualBehavior: '接口响应直接返回 rawDailyRate 明文字段，越权暴露敏感人力成本',
      rootCause: '列表 DTO 缺少角色字段级脱敏策略，未校验 FINOPS_RATE_VIEW 细粒度权限',
      preventionRule: '涉及日单价与薪资成本接口必须强制开启脱敏红线回归断言与 RBAC 矩阵核验',
    },
  ],
  null,
  2
);

/**
 * 历史缺陷批量导入 YAML 示例模板：
 * 适用于从事故复盘文档或 Git 仓库历史缺陷清单批量迁移。
 */
export const BATCH_IMPORT_YAML_TEMPLATE = `- title: "合同跨部门重复创建同编号漏洞（历史缺陷防复发）"
  category: BUSINESS_RULE_VIOLATION
  severity: HIGH
  status: FIXED
  affectedModule: "合同管理"
  affectedEndpoint: "POST /api/v1/contracts"
  reportedBy: "qa-lead"
  occurredAt: "2026-09-18"
  expectedBehavior: "相同合同编号在跨部门或并发提交时应返回唯一性冲突并阻止落库"
  actualBehavior: "不同部门并发提交相同合同编号导致出现重复记录"
  rootCause: "唯一校验仅按单部门过滤，未覆盖租户级全局唯一约束"
  preventionRule: "所有单据编号写接口必须校验租户级全局唯一性并沉淀永久回归用例"
- title: "报销单审批退回后金额汇总未重新计算"
  category: DATA_INTEGRITY
  severity: MEDIUM
  status: FIXED
  affectedModule: "费用审批"
  affectedEndpoint: "POST /api/v1/expenses/reject"
  reportedBy: "finops-qa"
  occurredAt: "2026-10-12"
  expectedBehavior: "审批退回后项目已占用预算应立即回滚，前后端及数据库金额保持一致"
  actualBehavior: "状态流转为 REJECTED 但预算汇总表仍保留已扣减金额"
  rootCause: "状态机回退分支遗漏预算汇总重算事务调用"
  preventionRule: "所有审批状态回退接口必须增加前后端与只读 DB 金额恒等式回归校验"
`;

// -----------------------------------------------------------------------------
// 3. 18-Field Evidence Chain Parsers (18 字段证据链安全解析函数)
// -----------------------------------------------------------------------------

/**
 * 解析缺陷记录的原始失败操作步骤序列 (`rawStepsJson`)。
 * Parses raw reproduction step arrays into indexed display entries.
 */
export function parseDefectRawSteps(
  defect: DefectItem | null
): Array<{ index: number; summary: string; raw: string }> {
  const raw = defect?.rawStepsJson;
  if (!raw) return [];
  const arr = Array.isArray(raw) ? raw : [raw];
  return arr.map((step, idx) => {
    if (typeof step === 'string') {
      return { index: idx + 1, summary: step, raw: step };
    }
    const obj = step as Record<string, unknown>;
    const action = obj.action ?? obj.type ?? obj.step ?? `step-${idx + 1}`;
    const target = obj.target ?? obj.url ?? obj.selector ?? '';
    return {
      index: idx + 1,
      summary: `${String(action)}${target ? ` -> ${String(target)}` : ''}`,
      raw: safeJsonStringify(obj, 0),
    };
  });
}

/**
 * 解析 API 请求/响应链路追踪列表 (`apiTraceJson`)。
 * Normalizes raw HTTP trace records into typed request/response pairs.
 */
export function parseDefectApiTraces(defect: DefectItem | null): ParsedApiTrace[] {
  const raw = defect?.apiTraceJson;
  if (!raw) return [];
  const list = Array.isArray(raw) ? raw : [raw];
  return list
    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
    .map((item) => {
      const req = (item.request as Record<string, unknown> | undefined) ?? item;
      const res = (item.response as Record<string, unknown> | undefined) ?? item;
      return {
        method: String(req.method ?? item.method ?? 'GET').toUpperCase(),
        url: String(req.url ?? req.path ?? item.url ?? '-'),
        status: String(res.status ?? res.statusCode ?? item.statusCode ?? '-'),
        durationMs: typeof item.durationMs === 'number' ? item.durationMs : undefined,
        requestHeaders: req.headers ?? item.requestHeaders,
        requestBody: req.body ?? item.requestBody,
        responseHeaders: res.headers ?? item.responseHeaders,
        responseBody: res.body ?? item.responseBody,
      };
    });
}

/**
 * 解析只读 DB Oracle 捕获的行级 Before/After 变更差异 (`dbDiffJson`)。
 * Normalizes both flat arrays and `{ added, removed, changed }` diff payloads.
 */
export function parseDefectDbDiffRows(defect: DefectItem | null): ParsedDbDiffRow[] {
  const raw = defect?.dbDiffJson;
  if (!raw) return [];
  const rows: ParsedDbDiffRow[] = [];

  const pushEntry = (entry: Record<string, unknown>, fallbackType: string) => {
    rows.push({
      table: String(entry.table ?? entry.tableName ?? entry.entity ?? '-'),
      key: String(entry.key ?? entry.primaryKey ?? entry.id ?? '-'),
      field: String(entry.field ?? entry.column ?? '*'),
      changeType: String(entry.changeType ?? entry.type ?? fallbackType).toUpperCase(),
      before: safeJsonStringify(entry.before ?? entry.oldValue ?? '-', 0) || '-',
      after: safeJsonStringify(entry.after ?? entry.newValue ?? '-', 0) || '-',
    });
  };

  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (item && typeof item === 'object') pushEntry(item as Record<string, unknown>, 'CHANGED');
    }
    return rows;
  }

  if (typeof raw === 'object') {
    const obj = raw as Record<string, unknown>;
    if (Array.isArray(obj.added)) {
      obj.added.forEach((x) => {
        if (x && typeof x === 'object') {
          pushEntry({ ...(x as Record<string, unknown>), after: x, before: null }, 'ADDED');
        }
      });
    }
    if (Array.isArray(obj.removed)) {
      obj.removed.forEach((x) => {
        if (x && typeof x === 'object') {
          pushEntry({ ...(x as Record<string, unknown>), before: x, after: null }, 'REMOVED');
        }
      });
    }
    if (Array.isArray(obj.changed)) {
      obj.changed.forEach((x) => {
        if (x && typeof x === 'object') pushEntry(x as Record<string, unknown>, 'CHANGED');
      });
    }
    if (rows.length === 0 && Object.keys(obj).length > 0) {
      pushEntry(obj, 'CHANGED');
    }
  }
  return rows;
}

/**
 * 解析知识图谱归因产出的疑似源码文件与符号列表 (`suspectedCodeJson`)。
 * Extracts suspected file paths, line numbers, symbols, and correlation scores.
 */
export function parseDefectSuspectedCode(defect: DefectItem | null): ParsedSuspectedCode[] {
  const raw = defect?.suspectedCodeJson;
  if (!raw) return [];
  const list = Array.isArray(raw) ? raw : [raw];
  return list
    .map((item) => {
      if (typeof item === 'string') return { filePath: item };
      if (!item || typeof item !== 'object') return null;
      const obj = item as Record<string, unknown>;
      return {
        filePath: String(obj.filePath ?? obj.file ?? obj.path ?? 'unknown'),
        symbol: obj.symbolName
          ? String(obj.symbolName)
          : obj.symbol
            ? String(obj.symbol)
            : undefined,
        line: typeof obj.line === 'number' || typeof obj.line === 'string' ? obj.line : undefined,
        score:
          typeof obj.score === 'number'
            ? obj.score
            : typeof obj.confidence === 'number'
              ? obj.confidence
              : undefined,
        reason: obj.reason ? String(obj.reason) : undefined,
      };
    })
    .filter((x): x is ParsedSuspectedCode => Boolean(x));
}

/**
 * 规范化全项目同类风险扫描命中的潜在相似目标节点。
 * Normalizes homologous risk targets returned by `scanHomologousDefects`.
 */
export function normalizeHomologousTargets(
  raw: Array<HomologousRiskTarget | string> | undefined
): HomologousRiskTarget[] {
  if (!Array.isArray(raw)) return [];
  return raw.map((item, idx) => {
    if (typeof item === 'string') {
      return { id: `target-${idx}`, name: item, key: item, type: 'NODE' };
    }
    return {
      id: item.id || `target-${idx}`,
      name: item.name || item.key || `目标 #${idx + 1}`,
      key: item.key || item.filePath || '-',
      type: item.type || item.nodeType || 'TARGET',
      filePath: item.filePath,
      reason: item.reason,
      riskScore: item.riskScore,
    };
  });
}
