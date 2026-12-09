/**
 * @fileoverview 安全与合规中心领域数据规范化、三大支柱聚合与规则配置助手
 * Domain Normalizers, 3-Pillar Aggregators & Custom Rule Config Helpers
 * for the Security & Corporate Compliance Module (`SecurityComplianceView.vue`).
 *
 * 职责划分：
 * 1. 兼容解析后端 `SecurityAuditRun.summaryJson`（`domainSummaries` / `domainBreakdown` / `matrix` / `cryptoSummary`）
 *    及 `findingsJson` 兜底聚合，确保不同扫描子集下 4 大标签页均能稳定渲染；
 * 2. 提供越权矩阵行归一化、正向合规算法徽章提取、弱加密/硬编码密钥告警整合与运行时 PII 暴露提取；
 * 3. 提供可视化配置助手到 `configJson` 的双向序列化及 3 类企业自定义规范快捷模板。
 */

import type {
  SecurityAuditRunRecord,
  SecurityCheckKind,
  SecurityCryptoHit,
  SecurityDomain,
  SecurityDomainSummaryItem,
  SecurityFindingRecord,
  SecurityPiiLeakItem,
  SecurityRbacMatrixRow,
  SecuritySeverity,
} from '@/types/domain';
import {
  getAttackTypeLabel,
  SECURITY_DOMAIN_DEFINITIONS,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Constants & Normalized View Interfaces (三大安全支柱定义与归一化展示模型)
// -----------------------------------------------------------------------------

/**
 * 三大企业安全与合规支柱选项定义（映射到 6 个后端 `SecurityDomain` 枚举）：
 * - `PRIVILEGE`：越权访问防护（垂直越权、水平跨部门/租户隔离、请求头篡改、未鉴权）
 * - `CRYPTO_PRIVACY`：数据加解密与脱敏规范（弱算法/静态密钥、合规 SM4/PBKDF2、Cookie/DB 口令、PII 脱敏）
 * - `CORPORATE_AI`：企业内部研发规范与 AI 安全红线（零物理外键、金额 DECIMAL、MyBatis 注入、OpenAPI、AI 安全）
 */
export const SECURITY_PILLAR_OPTIONS: Array<{
  key: 'PRIVILEGE' | 'CRYPTO_PRIVACY' | 'CORPORATE_AI';
  label: string;
  desc: string;
  domains: SecurityDomain[];
}> = [
  {
    key: 'PRIVILEGE',
    label: '越权测试',
    desc: '垂直越权、水平跨部门/跨租户隔离、请求头篡改与匿名访问拦截',
    domains: ['PRIVILEGE_ESCALATION'],
  },
  {
    key: 'CRYPTO_PRIVACY',
    label: '数据加解密与脱敏规范',
    desc: '弱算法/硬编码密钥、合规 SM4/PBKDF2 识别、Cookie HttpOnly、只读库口令与 PII 脱敏',
    domains: ['CRYPTO_STANDARD', 'DATA_PRIVACY'],
  },
  {
    key: 'CORPORATE_AI',
    label: '企业内部规范与AI安全',
    desc: '零物理外键、金额 DECIMAL、MyBatis 注入扫描、OpenAPI 安全与 AI 安全红线',
    domains: ['CORPORATE_GOVERNANCE', 'API_SECURITY', 'AI_SECURITY'],
  },
];

/** 安全合规规则四级严重度下拉选项（用于新建/编辑规范表单） */
export const SECURITY_SEVERITY_OPTIONS: Array<{ value: SecuritySeverity; label: string }> = [
  { value: 'CRITICAL', label: 'CRITICAL · P0 致命红线' },
  { value: 'HIGH', label: 'HIGH · P1 高危规范' },
  { value: 'MEDIUM', label: 'MEDIUM · P2 中等规范' },
  { value: 'LOW', label: 'LOW · P3 低危建议' },
];

/**
 * 归一化后的越权测试矩阵单行模型 (`角色 × 接口`)。
 * Normalized RBAC privilege-escalation probe row displayed in Tab 2.
 */
export interface NormalizedMatrixRow {
  /** 测试角色或账号 ID */
  actorId: string;
  /** HTTP 请求方法（GET / POST / PUT / DELETE） */
  method: string;
  /** 目标接口路径 */
  url: string;
  /** 原始攻击类型标识 */
  attackType: string;
  /** 中文化攻击类型标签（垂直越权 / 水平隔离 / 参数篡改 / 未鉴权） */
  attackLabel: string;
  /** 预期 HTTP 状态码或期望拒绝策略 */
  expectedStatus: string;
  /** 实测 HTTP 状态码 */
  actualStatus: string;
  /** 拦截是否生效（true = 拦截生效，false = 越权告警） */
  passed: boolean;
  /** 关联安全规范编码 */
  ruleCode: string;
  /** 实测证据与判定原因 */
  reason: string;
}

/**
 * 归一化后的正向合规加密算法徽章模型。
 * Positive compliance badge item (e.g. SM4, PBKDF2, HMAC-SHA256, BouncyCastle).
 */
export interface NormalizedCompliantAlgo {
  /** 算法或安全密码库名称 */
  name: string;
  /** 源码检出次数（可选） */
  count?: number;
  /** 文件路径或佐证摘要（可选） */
  detail?: string;
}

/**
 * 归一化后的静态弱加密/硬编码静态密钥告警行。
 * Unified alert row for weak symmetric/hash algorithms and hardcoded secrets in Tab 3.
 */
export interface NormalizedCryptoAlertRow {
  /** 告警大类：弱加密算法 | 硬编码密钥 */
  alertType: '弱加密算法' | '硬编码密钥';
  /** 检出的不安全算法或密钥类型 */
  algorithm: string;
  /** 严重度等级 */
  severity: string;
  /** 命中的源码相对路径 */
  filePath: string;
  /** 1-based 行号文本 */
  line: string;
  /** 脱敏后的代码证据片段（不含明文秘钥） */
  snippet: string;
  /** 关联规则编码 */
  ruleCode: string;
}

/**
 * 归一化后的运行时 PII 与原始单价脱敏红线扫描行。
 * Runtime PII / unmasked raw daily rate finding row for Tab 3.
 */
export interface NormalizedPiiRow {
  /** 受检 HTTP 接口路径 */
  endpoint: string;
  /** 访问接口所使用的角色/账号 */
  actorRole: string;
  /** 敏感字段名或 PII 类别 */
  fieldType: string;
  /** 严重度等级 */
  severity: string;
  /** 单项结论 (`PASS | WARN | FAIL`) */
  status: string;
  /** 脱敏后的响应证据片段 */
  snippet: string;
}

/**
 * 可视化规则配置助手表单状态契约。
 * Friendly helper input fields synced into `SecurityComplianceRule.configJson`.
 */
export interface RuleConfigHelperState {
  regexPattern: string;
  fileExtensions: string;
  regexMode: 'FORBID_MATCH' | 'REQUIRE_MATCH';
  sqlPattern: string;
  httpMethod: string;
  httpEndpoint: string;
  expectedStatuses: string;
  requiredHeaders: string;
  forbiddenBodyPattern: string;
  piiFields: string;
  weakCryptoPatterns: string;
  rbacRoles: string;
  rbacEndpoints: string;
}

/**
 * 企业自定义规范快捷模板结构。
 * Ready-to-use corporate compliance rule preset for one-click form autofill.
 */
export interface SecurityRulePreset {
  code: string;
  name: string;
  domain: SecurityDomain;
  checkKind: SecurityCheckKind;
  severity: SecuritySeverity;
  standardRef: string;
  description: string;
  remediation: string;
  helperPatch: Partial<RuleConfigHelperState>;
}

// -----------------------------------------------------------------------------
// 2. Domain Summary & Pillar Rate Aggregators (分领域汇总与三大支柱通过率计算)
// -----------------------------------------------------------------------------

/**
 * 格式化单条安全审计发现的文件/行号或接口定位文本。
 * Formats static file location or live runtime endpoint for table display.
 */
export function formatFindingLocation(f: SecurityFindingRecord): string {
  if (f.location) return f.location;
  if (f.filePath) {
    const line = f.lineNumber ?? f.line;
    return line ? `${f.filePath}:${line}` : f.filePath;
  }
  if (f.endpoint) {
    return f.httpStatus ? `${f.endpoint} (HTTP ${f.httpStatus})` : f.endpoint;
  }
  if (f.target) return f.target;
  return '-';
}

/**
 * 归一化 6 大安全与合规领域的评分拆解。
 * 优先读取 `summaryJson.domainSummaries` / `summaryJson.domainBreakdown`，
 * 缺失时根据 `findingsJson` 按域实时聚合，确保图表与 KPI 永不空白。
 *
 * Normalizes per-domain scorecards across all 6 canonical `SecurityDomain` values.
 */
export function normalizeDomainSummaries(
  run: SecurityAuditRunRecord | null,
  findings: SecurityFindingRecord[]
): SecurityDomainSummaryItem[] {
  const summary = run?.summaryJson;
  const rawList = Array.isArray(summary?.domainSummaries)
    ? summary.domainSummaries
    : Array.isArray(summary?.domainBreakdown)
      ? summary.domainBreakdown
      : [];

  const byDomain = new Map<string, SecurityDomainSummaryItem>();
  for (const item of rawList) {
    if (!item || !item.domain) continue;
    const key = String(item.domain).toUpperCase();
    const scoreRaw = Number(item.complianceScore ?? 0);
    const score = scoreRaw > 0 && scoreRaw <= 1 ? Math.round(scoreRaw * 100) : Math.round(scoreRaw);
    byDomain.set(key, {
      domain: key,
      totalChecks: Number(item.totalChecks ?? 0),
      passedChecks: Number(item.passedChecks ?? 0),
      warningChecks: Number(item.warningChecks ?? 0),
      failedChecks: Number(item.failedChecks ?? 0),
      complianceScore: score,
      verdict: String(item.verdict ?? (Number(item.failedChecks ?? 0) > 0 ? 'FAIL' : 'PASS')),
    });
  }

  // 若 summaryJson 未携带领域拆解，按 findingsJson 即时聚合每个领域的通过/告警/违规数
  if (byDomain.size === 0 && findings.length > 0) {
    for (const def of SECURITY_DOMAIN_DEFINITIONS) {
      const matched = findings.filter(
        (f) => String(f.domain || '').toUpperCase() === def.value
      );
      if (matched.length === 0) continue;
      const passed = matched.filter((f) => String(f.status).toUpperCase() === 'PASS').length;
      const warn = matched.filter((f) => String(f.status).toUpperCase() === 'WARN').length;
      const failed = matched.filter((f) => String(f.status).toUpperCase() === 'FAIL').length;
      const score = Math.round(((passed + warn * 0.5) / matched.length) * 100);
      byDomain.set(def.value, {
        domain: def.value,
        totalChecks: matched.length,
        passedChecks: passed,
        warningChecks: warn,
        failedChecks: failed,
        complianceScore: score,
        verdict: failed > 0 ? 'FAIL' : warn > 0 ? 'WARN' : 'PASS',
      });
    }
  }

  return SECURITY_DOMAIN_DEFINITIONS.map((def) => {
    const existing = byDomain.get(def.value);
    if (existing) return existing;
    return {
      domain: def.value,
      totalChecks: 0,
      passedChecks: 0,
      warningChecks: 0,
      failedChecks: 0,
      complianceScore: 0,
      verdict: 'PASS',
    };
  });
}

/**
 * 计算指定安全支柱下所包含领域的综合通过率 KPI。
 * Computes pass-rate percentage and check counts for a pillar domain subset.
 */
export function computePillarRate(
  summaries: SecurityDomainSummaryItem[],
  domains: SecurityDomain[]
): { rate: number; passed: number; total: number; failed: number } {
  const rows = summaries.filter((d) =>
    domains.includes(String(d.domain).toUpperCase() as SecurityDomain)
  );
  const total = rows.reduce((acc, r) => acc + r.totalChecks, 0);
  const passed = rows.reduce((acc, r) => acc + r.passedChecks, 0);
  const failed = rows.reduce((acc, r) => acc + r.failedChecks, 0);
  if (total === 0) {
    return { rate: 0, passed: 0, total: 0, failed: 0 };
  }
  return {
    rate: Math.round((passed / total) * 100),
    passed,
    total,
    failed,
  };
}

// -----------------------------------------------------------------------------
// 3. Matrix, Crypto & Privacy Payload Extractors (越权矩阵与加解密专项数据提取)
// -----------------------------------------------------------------------------

/**
 * 提取并归一化「角色 × 接口」越权测试矩阵行。
 * 优先读取 `summaryJson.matrix`，不足时兼容提取 `PRIVILEGE_ESCALATION` 发现的 `metadata.matrix` 或单条接口证据。
 *
 * Extracts normalized RBAC authorization matrix rows for Tab 2.
 */
export function extractRbacMatrixRows(
  run: SecurityAuditRunRecord | null,
  findings: SecurityFindingRecord[]
): NormalizedMatrixRow[] {
  const rows: NormalizedMatrixRow[] = [];
  const rawMatrix = run?.summaryJson?.matrix;

  const pushMatrixRow = (raw: SecurityRbacMatrixRow, fallbackRule = 'SEC-PRIV-001') => {
    const actorId = String(raw.actorId ?? raw.actorRole ?? raw.role ?? 'anonymous');
    const method = String(raw.method ?? 'GET').toUpperCase();
    const url = String(raw.url ?? raw.endpoint ?? '-');
    const attackType = String(raw.attackType ?? 'VERTICAL_ESCALATION');
    const expectedStatus = Array.isArray(raw.expectedStatus)
      ? raw.expectedStatus.join(' / ')
      : raw.expectedStatus !== undefined
        ? String(raw.expectedStatus)
        : raw.expectedDenied === false
          ? '200 (允许)'
          : '401 / 403 (拒绝)';
    const actualNum = raw.actualStatus ?? raw.statusCode ?? raw.httpStatus;
    const actualStatus = actualNum !== undefined && actualNum !== null ? String(actualNum) : '-';
    const passed =
      typeof raw.passed === 'boolean'
        ? raw.passed
        : String(raw.status ?? 'PASS').toUpperCase() !== 'FAIL';

    rows.push({
      actorId,
      method,
      url,
      attackType,
      attackLabel: getAttackTypeLabel(attackType),
      expectedStatus,
      actualStatus,
      passed,
      ruleCode: String(raw.ruleCode ?? fallbackRule),
      reason: String(
        raw.reason ?? raw.evidence ?? (passed ? '越权访问已按预期拦截' : '存在越权放行风险')
      ),
    });
  };

  if (Array.isArray(rawMatrix) && rawMatrix.length > 0) {
    for (const item of rawMatrix) {
      if (item && typeof item === 'object') pushMatrixRow(item);
    }
    return rows;
  }

  // 兜底提取：从 PRIVILEGE_ESCALATION 发现的嵌套矩阵或单条接口证据构造矩阵行
  for (const f of findings) {
    if (String(f.domain || '').toUpperCase() !== 'PRIVILEGE_ESCALATION') continue;
    const metaMatrix = f.metadata?.matrix ?? f.metadata?.cells;
    if (Array.isArray(metaMatrix) && metaMatrix.length > 0) {
      for (const item of metaMatrix) {
        if (item && typeof item === 'object') {
          pushMatrixRow(item as SecurityRbacMatrixRow, f.ruleCode);
        }
      }
      continue;
    }
    if (f.endpoint || f.actorRole || f.httpStatus !== undefined) {
      const epParts = String(f.endpoint || f.location || '-').trim().split(/\s+/);
      const method = epParts.length > 1 ? epParts[0] : 'GET';
      const url = epParts.length > 1 ? epParts.slice(1).join(' ') : epParts[0] || '-';
      const inferredAttack =
        f.ruleCode === 'SEC-PRIV-002'
          ? 'HORIZONTAL_ISOLATION'
          : f.ruleCode === 'SEC-PRIV-003'
            ? 'PARAM_TAMPER'
            : f.ruleCode === 'SEC-PRIV-004'
              ? 'UNAUTHENTICATED'
              : 'VERTICAL_ESCALATION';
      pushMatrixRow(
        {
          actorId: f.actorRole || (inferredAttack === 'UNAUTHENTICATED' ? 'anonymous' : 'low-privilege'),
          method,
          url,
          attackType: inferredAttack,
          actualStatus: f.httpStatus,
          passed: String(f.status).toUpperCase() !== 'FAIL',
          ruleCode: f.ruleCode,
          reason: f.evidence || f.title,
        },
        f.ruleCode
      );
    }
  }
  return rows;
}

/**
 * 提取正向识别的合规加密算法徽章（如 `SM4`、`PBKDF2`、`HMAC-SHA256`、`BouncyCastle`）。
 * Extracts positive compliant cryptographic algorithms found during static/runtime scans.
 */
export function extractCompliantAlgorithms(
  run: SecurityAuditRunRecord | null,
  findings: SecurityFindingRecord[]
): NormalizedCompliantAlgo[] {
  const cs = run?.summaryJson?.cryptoSummary;
  const raw = cs?.compliantAlgorithmsFound;
  const list: NormalizedCompliantAlgo[] = [];

  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (typeof item === 'string') {
        list.push({ name: item });
      } else if (item && typeof item === 'object') {
        list.push({
          name: String(item.algorithm ?? item.name ?? 'COMPLIANT_CRYPTO'),
          count: typeof item.count === 'number' ? item.count : undefined,
          detail: item.filePath || item.evidence,
        });
      }
    }
  }

  // 若 summaryJson 未提供顶层列表，则兼容扫描 findings metadata 中的正向算法字段
  if (list.length === 0) {
    for (const f of findings) {
      const found = f.metadata?.compliantAlgorithmsFound ?? f.metadata?.compliantAlgorithms;
      if (Array.isArray(found)) {
        for (const alg of found) {
          const name =
            typeof alg === 'string' ? alg : String((alg as Record<string, unknown>)?.name ?? '');
          if (name && !list.some((x) => x.name === name)) {
            list.push({ name });
          }
        }
      }
    }
  }
  return list;
}

/**
 * 汇总弱对称/弱哈希算法与硬编码静态密钥告警表行。
 * Merges `weakCryptoHits` and `hardcodedSecretHits` with fallback to `CRYPTO_STATIC` findings.
 */
export function extractCryptoAlertRows(
  run: SecurityAuditRunRecord | null,
  findings: SecurityFindingRecord[]
): NormalizedCryptoAlertRow[] {
  const cs = run?.summaryJson?.cryptoSummary;
  const rows: NormalizedCryptoAlertRow[] = [];

  const pushHit = (
    hit: SecurityCryptoHit,
    alertType: '弱加密算法' | '硬编码密钥',
    fallbackRule: string
  ) => {
    const lineNum = hit.line ?? hit.lineNumber;
    rows.push({
      alertType,
      algorithm: String(hit.algorithm ?? hit.kind ?? hit.type ?? hit.pattern ?? alertType),
      severity: String(hit.severity ?? 'HIGH').toUpperCase(),
      filePath: String(hit.filePath ?? hit.file ?? '-'),
      line: lineNum !== undefined && lineNum !== null ? String(lineNum) : '-',
      snippet: String(hit.snippet ?? hit.evidence ?? '-'),
      ruleCode: String(hit.ruleCode ?? fallbackRule),
    });
  };

  if (Array.isArray(cs?.weakCryptoHits)) {
    cs.weakCryptoHits.forEach((h) => pushHit(h, '弱加密算法', 'SEC-CRYPTO-001'));
  }
  if (Array.isArray(cs?.hardcodedSecretHits)) {
    cs.hardcodedSecretHits.forEach((h) => pushHit(h, '硬编码密钥', 'SEC-CRYPTO-002'));
  }

  // 兜底提取：从非 PASS 的 CRYPTO_STATIC 发现补充告警
  if (rows.length === 0) {
    for (const f of findings) {
      if (
        String(f.checkKind || '').toUpperCase() === 'CRYPTO_STATIC' &&
        String(f.status || '').toUpperCase() !== 'PASS'
      ) {
        const isSecret =
          f.ruleCode === 'SEC-CRYPTO-002' &&
          /密钥|secret|aksk|私钥|md5/i.test(`${f.title} ${f.evidence ?? ''}`);
        pushHit(
          {
            filePath: f.filePath || f.location || '-',
            line: f.lineNumber ?? f.line,
            algorithm: f.title,
            severity: f.severity,
            snippet: f.evidence || f.description || '-',
            ruleCode: f.ruleCode,
          },
          isSecret ? '硬编码密钥' : '弱加密算法',
          f.ruleCode
        );
      }
    }
  }
  return rows;
}

/**
 * 提取运行时 API 响应 PII（手机号/身份证/银行卡/口令）与无权限原始单价暴露列表。
 * Extracts runtime PII exposure records from `cryptoSummary.piiLeaks` or `DATA_PRIVACY` findings.
 */
export function extractPiiLeakRows(
  run: SecurityAuditRunRecord | null,
  findings: SecurityFindingRecord[]
): NormalizedPiiRow[] {
  const raw = run?.summaryJson?.cryptoSummary?.piiLeaks;
  const rows: NormalizedPiiRow[] = [];

  if (Array.isArray(raw)) {
    for (const item of raw as SecurityPiiLeakItem[]) {
      rows.push({
        endpoint: String(item.endpoint ?? item.url ?? '-'),
        actorRole: String(item.actorRole ?? item.actorId ?? '-'),
        fieldType: String(item.field ?? item.piiType ?? item.fieldType ?? item.kind ?? '敏感字段'),
        severity: String(item.severity ?? 'CRITICAL').toUpperCase(),
        status: String(item.status ?? 'FAIL').toUpperCase(),
        snippet: String(item.snippet ?? item.sample ?? item.evidence ?? '-'),
      });
    }
  }

  // 兜底提取：从 DATA_PRIVACY / PII_SCAN 发现补充运行时扫描行
  if (rows.length === 0) {
    for (const f of findings) {
      if (
        String(f.domain || '').toUpperCase() === 'DATA_PRIVACY' ||
        String(f.checkKind || '').toUpperCase() === 'PII_SCAN'
      ) {
        rows.push({
          endpoint: f.endpoint || f.location || f.target || '运行时响应扫描',
          actorRole: f.actorRole || '-',
          fieldType: f.title || f.ruleName,
          severity: String(f.severity || 'CRITICAL').toUpperCase(),
          status: String(f.status || 'PASS').toUpperCase(),
          snippet: f.evidence || f.description || '-',
        });
      }
    }
  }
  return rows;
}

// -----------------------------------------------------------------------------
// 4. Custom Rule Config Serializer & Presets (可视化配置序列化与企业规范模板)
// -----------------------------------------------------------------------------

/** 将逗号或换行分隔的文本拆分为去重非空字符串数组 */
function splitCommaList(val: string): string[] {
  return val
    .split(/[,，\n]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/**
 * 按当前选定的 `checkKind` 将可视化助手表单字段序列化为标准 `configJson` 对象。
 * Builds structured `configJson` payload from user-friendly helper inputs.
 */
export function buildRuleConfigFromHelper(
  checkKind: SecurityCheckKind,
  helper: RuleConfigHelperState
): Record<string, unknown> {
  switch (checkKind) {
    case 'CODE_REGEX':
      return {
        pattern: helper.regexPattern || 'System\\.out\\.println\\(',
        fileExtensions: splitCommaList(helper.fileExtensions),
        mode: helper.regexMode,
      };
    case 'SQL_SCHEMA':
      return {
        forbiddenPattern: helper.sqlPattern || 'FOREIGN\\s+KEY',
        fileExtensions: ['.sql'],
      };
    case 'HTTP_HEADER_RUNTIME':
      return {
        method: helper.httpMethod || 'GET',
        endpoint: helper.httpEndpoint || '/api/v1/health',
        expectedStatuses: splitCommaList(helper.expectedStatuses)
          .map((n) => Number(n))
          .filter((n) => Number.isFinite(n)),
        requiredHeaders: splitCommaList(helper.requiredHeaders),
        forbiddenBodyPattern: helper.forbiddenBodyPattern || undefined,
      };
    case 'PII_SCAN':
      return {
        sensitiveFields: splitCommaList(helper.piiFields),
        detectPlainPhone: true,
        detectIdCard: true,
        detectBankCard: true,
      };
    case 'CRYPTO_STATIC':
      return {
        forbiddenPattern: helper.weakCryptoPatterns,
        compliantAlgorithms: ['SM4', 'PBKDF2', 'HMAC-SHA256', 'AES-256-GCM'],
      };
    case 'CRYPTO_RUNTIME':
      return {
        requireHttpOnlyCookie: true,
        checkDbPasswordHash: true,
      };
    case 'RBAC_MATRIX':
      return {
        restrictedRoles: splitCommaList(helper.rbacRoles),
        endpoints: splitCommaList(helper.rbacEndpoints),
        expectedDenyStatuses: [401, 403],
      };
    default:
      return {
        pattern: helper.regexPattern || '',
        note: '自定义企业规范配置',
      };
  }
}

/**
 * 生成 3 类常见公司内部规范的一键填充示例模板（源码正则 / DDL 规范 / 运行时接口安全头）。
 * Returns an opinionated preset rule definition for rapid custom rule authoring.
 */
export function getSecurityRulePreset(
  preset: 'CODE_REGEX' | 'SQL_SCHEMA' | 'HTTP_HEADER_RUNTIME'
): SecurityRulePreset {
  const suffix = String(Date.now()).slice(-4);
  if (preset === 'CODE_REGEX') {
    return {
      code: `CORP-CODE-${suffix}`,
      name: '禁止生产源码遗留 console.log 或明文打印敏感凭据',
      domain: 'CORPORATE_GOVERNANCE',
      checkKind: 'CODE_REGEX',
      severity: 'MEDIUM',
      standardRef: '公司研发安全编码规范 §5.3',
      description: '扫描业务源码，禁止在日志或控制台输出 password、secret、token 明文',
      remediation: '使用统一脱敏日志工具替代原始日志打印，并在 DTO 上添加 @ToString.Exclude / @JsonIgnore',
      helperPatch: {
        regexPattern: '(console\\.log|System\\.out\\.println)\\s*\\([^)]*(password|secret|token)',
        fileExtensions: '.java,.ts,.tsx,.vue,.js',
        regexMode: 'FORBID_MATCH',
      },
    };
  }
  if (preset === 'SQL_SCHEMA') {
    return {
      code: `CORP-SQL-${suffix}`,
      name: '核心业务表金额列必须采用 DECIMAL 强约束',
      domain: 'CORPORATE_GOVERNANCE',
      checkKind: 'SQL_SCHEMA',
      severity: 'HIGH',
      standardRef: '公司数据库开发规范 §2.4',
      description: '禁止在生产 DDL 中使用 FLOAT / DOUBLE 存储金额、单价、预算或薪资字段',
      remediation: '将财务金额列统一修改为 DECIMAL(18,2) 或 DECIMAL(18,4) 避免浮点精度丢失',
      helperPatch: {
        sqlPattern: '(amount|price|cost|budget|salary)\\s+(FLOAT|DOUBLE)',
      },
    };
  }
  return {
    code: `CORP-API-${suffix}`,
    name: 'API 响应必须包含 X-Content-Type-Options 且禁止泄露堆栈',
    domain: 'API_SECURITY',
    checkKind: 'HTTP_HEADER_RUNTIME',
    severity: 'HIGH',
    standardRef: '公司接口安全基线 §3.1',
    description: '校验目标接口返回安全响应头并拦截内部 Java/Node 异常堆栈',
    remediation: '在网关与全局异常处理器中统一注入安全响应头并屏蔽内部异常堆栈详情',
    helperPatch: {
      httpMethod: 'GET',
      httpEndpoint: '/api/v1/health',
      expectedStatuses: '200,401,403',
      requiredHeaders: 'X-Content-Type-Options',
      forbiddenBodyPattern: 'SQLException|NullPointerException|stackTrace',
    },
  };
}
