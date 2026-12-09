import { describe, expect, it } from 'vitest';
import {
  COVERAGE_METRIC_KEYS,
  DEFECT_CATEGORIES,
  DEFECT_PATTERN_SOURCES,
  DEFECT_SOURCES,
  DefectPatternSource,
  DefectSource,
  EXPLORATION_PERSONAS,
  GENERATION_STRATEGIES,
  ManualDefectBatchImportSchema,
  ManualDefectInputSchema,
  ManualDefectPatternInputSchema,
  ORACLE_LAYERS,
  SECURITY_AUDIT_VERDICTS,
  SECURITY_CHECK_KINDS,
  SECURITY_DOMAINS,
  SECURITY_SEVERITIES,
  SecurityAuditSummarySchema,
  SecurityAuditTriggerInputSchema,
  SecurityAuditVerdict,
  SecurityCheckKind,
  SecurityComplianceRuleInputSchema,
  SecurityDomain,
  SecurityFindingSchema,
  SecuritySeverity,
  TEST_VERDICTS,
  TestVerdict,
  createErrorEnvelope,
  createSuccessEnvelope,
  parseTargetProfile,
  serializeTargetProfileToYaml,
  type ManualDefectInput,
  type ManualDefectPatternInput,
  type SecurityAuditSummary,
  type SecurityComplianceRuleInput,
  type SecurityFinding,
} from './index';

describe('@aqa/shared-types', () => {
  it('exposes exact canonical enum cardinalities', () => {
    expect(TEST_VERDICTS).toHaveLength(6);
    expect(TestVerdict.PASSED).toBe('PASSED');
    expect(ORACLE_LAYERS).toHaveLength(8);
    expect(GENERATION_STRATEGIES).toHaveLength(9);
    expect(EXPLORATION_PERSONAS).toHaveLength(8);
    expect(DEFECT_CATEGORIES).toHaveLength(10);
    expect(COVERAGE_METRIC_KEYS).toHaveLength(14);
  });

  it('creates standard API envelopes', () => {
    expect(createSuccessEnvelope({ id: 'p1' })).toEqual({
      success: true,
      data: { id: 'p1' },
    });
    expect(createErrorEnvelope('not found', { code: 404 })).toEqual({
      success: false,
      error: 'not found',
      meta: { code: 404 },
    });
  });

  it('parses and round-trips TargetProfile YAML with pluggable auth strategies and read-only DB oracles', () => {
    const yaml = `
version: "1.0"
project:
  name: FinOps Billing
  slug: finops-billing
  domain: finops
endpoints:
  - id: web-portal
    name: Web Portal
    kind: web
    baseUrl: http://127.0.0.1:5173
    healthPath: /
  - id: gateway-api
    name: Gateway API
    kind: api
    baseUrl: http://127.0.0.1:9000
actors:
  - id: admin
    name: Admin Operator
    role: ADMIN
    tenantId: t-001
    permissions: [billing:read, billing:export]
    authStrategy:
      type: finops-aes-sms
      loginUrl: http://127.0.0.1:9000/auth/login
      phone: "13800138000"
      aesKey: "1234567890abcdef"
      fixedSmsCode: "888888"
  - id: viewer
    name: Cookie Viewer
    role: VIEWER
    authStrategy:
      type: cookie
      loginUrl: http://127.0.0.1:9000/session
  - id: api-client
    name: Bearer Client
    role: SERVICE
    authStrategy:
      type: bearer
      staticToken: tok_abc
databases:
  - id: finops-ro
    name: FinOps ReadOnly MySQL
    dialect: mysql
    host: 127.0.0.1
    port: 3308
    database: finops
    readOnly: true
repositories:
  - name: finops-monorepo
    localPath: /tmp/finops
    scanPaths: [src/backend, src/frontend]
    excludePaths: [node_modules, dist]
`;
    const parsed = parseTargetProfile(yaml);
    expect(parsed.project.slug).toBe('finops-billing');
    expect(parsed.actors).toHaveLength(3);
    expect(parsed.actors[0].authStrategy.type).toBe('finops-aes-sms');
    expect(parsed.databases[0].readOnly).toBe(true);
    expect(parsed.releaseGates.maxCriticalDefects).toBe(0);

    const roundTrip = parseTargetProfile(serializeTargetProfileToYaml(parsed));
    expect(roundTrip).toEqual(parsed);
  });

  it('exposes canonical defect provenance and security compliance enums', () => {
    expect(DEFECT_SOURCES).toEqual(['AUTO', 'MANUAL', 'IMPORTED']);
    expect(DefectSource.MANUAL).toBe('MANUAL');
    expect(DEFECT_PATTERN_SOURCES).toEqual(['CANONICAL', 'MANUAL', 'LEARNED']);
    expect(DefectPatternSource.LEARNED).toBe('LEARNED');
    expect(SECURITY_DOMAINS).toHaveLength(6);
    expect(SecurityDomain.CRYPTO_STANDARD).toBe('CRYPTO_STANDARD');
    expect(SECURITY_CHECK_KINDS).toHaveLength(8);
    expect(SecurityCheckKind.RBAC_MATRIX).toBe('RBAC_MATRIX');
    expect(SECURITY_AUDIT_VERDICTS).toEqual(['PASS', 'WARN', 'FAIL']);
    expect(SecurityAuditVerdict.FAIL).toBe('FAIL');
    expect(SECURITY_SEVERITIES).toEqual(['CRITICAL', 'HIGH', 'MEDIUM', 'LOW']);
    expect(SecuritySeverity.CRITICAL).toBe('CRITICAL');
  });

  it('validates manual defect entry, batch import, and custom defect pattern contracts', () => {
    const rawDefect: ManualDefectInput = {
      title: 'Cross-department person-rate export leaked raw daily cost',
      category: 'SECURITY_PERMISSION',
      severity: 'CRITICAL',
      reportedBy: 'qa-lead',
      affectedModule: 'finops/person-rate',
      preventionRule: 'Require dept scope predicate + role check on export endpoints',
      occurredAt: '2026-11-12T10:00:00Z',
      reproSteps: ['Login as DEPT_USER', 'Call GET /api/v1/person-rate/list?deptId=other'],
      affectedActors: ['DEPT_USER'],
    };
    const parsedDefect = ManualDefectInputSchema.parse(rawDefect);
    expect(parsedDefect.source).toBe('MANUAL');
    expect(parsedDefect.status).toBe('OPEN');
    expect(parsedDefect.autoLearnPattern).toBe(true);
    expect(parsedDefect.autoGenerateRegression).toBe(true);

    const batch = ManualDefectBatchImportSchema.parse({
      items: [{ title: 'Historical Jira import item', externalIssueId: 'FIN-402' }],
      defaultReportedBy: 'jira-sync',
    });
    expect(batch.defaultSource).toBe('IMPORTED');
    expect(batch.items).toHaveLength(1);

    const rawPattern: ManualDefectPatternInput = {
      name: 'Department Scope Leakage',
      category: 'SECURITY_PERMISSION',
      preventionRule: 'Enforce server-side tenant/department filter injection',
      keywords: ['deptId', 'person-rate', 'cross-department'],
    };
    const parsedPattern = ManualDefectPatternInputSchema.parse(rawPattern);
    expect(parsedPattern.source).toBe('MANUAL');
    expect(parsedPattern.enabled).toBe(true);

    expect(() => ManualDefectInputSchema.parse({ title: '   ' })).toThrow();
  });

  it('validates security compliance rules, findings, and audit summary contracts', () => {
    const ruleInput: SecurityComplianceRuleInput = {
      code: 'CORP-CRYPTO-001',
      name: 'Forbid AES-ECB in authentication and PII storage',
      domain: 'CRYPTO_STANDARD',
      checkKind: 'CRYPTO_STATIC',
      standardRef: '公司数据安全加解密规范 §3.2',
      configJson: { forbiddenPatterns: ['AES/ECB', 'createCipheriv\\(.*ecb'] },
      remediation: 'Switch to AES-256-GCM or SM4-GCM with per-record random IV.',
    };
    const parsedRule = SecurityComplianceRuleInputSchema.parse(ruleInput);
    expect(parsedRule.severity).toBe('HIGH');
    expect(parsedRule.builtIn).toBe(false);
    expect(parsedRule.enabled).toBe(true);

    const finding: SecurityFinding = {
      id: 'finding-001',
      ruleCode: 'CORP-CRYPTO-001',
      ruleName: ruleInput.name,
      domain: 'CRYPTO_STANDARD',
      checkKind: 'CRYPTO_STATIC',
      severity: 'CRITICAL',
      status: 'FAIL',
      standardRef: '公司数据安全加解密规范 §3.2',
      title: 'Forbidden AES-ECB cipher usage detected',
      description: 'Auth controller uses AES/ECB/PKCS5Padding for credential transport.',
      filePath: 'fs-backend/src/main/java/com/corp/AesUtil.java',
      lineNumber: 42,
      evidence: 'Cipher.getInstance("AES/ECB/PKCS5Padding")',
      remediation: ruleInput.remediation,
    };
    expect(SecurityFindingSchema.parse(finding)).toEqual(finding);

    const summary: SecurityAuditSummary = {
      auditRunId: 'audit-001',
      projectId: 'proj-001',
      testRunId: null,
      verdict: 'FAIL',
      complianceScore: 75,
      totalChecks: 4,
      passedChecks: 3,
      warningChecks: 0,
      failedChecks: 1,
      severityBreakdown: { CRITICAL: 1, HIGH: 0, MEDIUM: 0, LOW: 0 },
      domainBreakdown: [
        {
          domain: 'CRYPTO_STANDARD',
          totalChecks: 2,
          passedChecks: 1,
          warningChecks: 0,
          failedChecks: 1,
          complianceScore: 50,
          verdict: 'FAIL',
        },
        {
          domain: 'PRIVILEGE_ESCALATION',
          totalChecks: 2,
          passedChecks: 2,
          warningChecks: 0,
          failedChecks: 0,
          complianceScore: 100,
          verdict: 'PASS',
        },
      ],
      auditedDomains: ['CRYPTO_STANDARD', 'PRIVILEGE_ESCALATION'],
      topRisks: ['CORP-CRYPTO-001: AES-ECB cipher detected'],
    };
    expect(SecurityAuditSummarySchema.parse(summary)).toEqual(summary);

    const trigger = SecurityAuditTriggerInputSchema.parse({
      domains: ['PRIVILEGE_ESCALATION', 'CRYPTO_STANDARD'],
    });
    expect(trigger.includeRuntimeChecks).toBe(true);
    expect(trigger.syncDefects).toBe(false);
  });
});
