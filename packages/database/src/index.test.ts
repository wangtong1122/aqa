import { afterAll, describe, expect, it } from 'vitest';
import { checkDatabaseHealth, disconnectDatabase, prisma } from './index';

describe('@aqa/database', () => {
  afterAll(async () => {
    await disconnectDatabase();
  });

  it('connects to PostgreSQL on port 5438 and verifies health', async () => {
    const health = await checkDatabaseHealth();
    expect(health.ok).toBe(true);
    expect(health.latencyMs).toBeGreaterThanOrEqual(0);
    expect(health.pgvectorEnabled).toBe(true);
  });

  it('supports CRUD across core versioned tables (Project, BusinessRule, TestCase, Defect, CoverageSnapshot)', async () => {
    const slug = `foundation-smoke-${Date.now()}`;
    const project = await prisma.project.create({
      data: {
        slug,
        name: 'Foundation Smoke Project',
        domain: 'qa-foundation',
      },
    });

    try {
      const rule = await prisma.businessRule.create({
        data: {
          projectId: project.id,
          code: 'RULE-001',
          name: 'Refund cannot exceed paid amount',
          sourceType: 'REQUIREMENT_DOC',
          trustLevel: 'AUTHORITATIVE',
          modelSide: 'EXPECTED',
          approvalStatus: 'APPROVED',
          driftStatus: 'IN_SYNC',
        },
      });
      expect(rule.modelSide).toBe('EXPECTED');
      expect(rule.version).toBe(1);

      const node = await prisma.knowledgeNode.create({
        data: {
          projectId: project.id,
          nodeType: 'API_ENDPOINT',
          key: 'POST:/api/refunds',
          label: 'Create Refund',
          embedding: [0.1, 0.2, 0.3],
        },
      });
      expect(node.embedding).toEqual([0.1, 0.2, 0.3]);

      const testCase = await prisma.testCase.create({
        data: {
          projectId: project.id,
          code: 'TC-001',
          name: 'Refund boundary check',
          dslYaml: 'id: tc-001\nname: Refund boundary\nsteps: []\n',
          dslJson: { id: 'tc-001', name: 'Refund boundary', steps: [] },
          frozenExpectationHash: 'a'.repeat(64),
          strategy: 'EQUIVALENCE_BOUNDARY',
          priority: 'P0',
          assertions: {
            create: [
              {
                assertionKey: 'a1',
                type: 'equals',
                priority: 'P0',
                layer: 'API',
                target: 'response.status',
                expectedJson: 400,
              },
            ],
          },
        },
        include: { assertions: true },
      });
      expect(testCase.assertions).toHaveLength(1);

      const run = await prisma.testRun.create({
        data: {
          projectId: project.id,
          mode: 'SMOKE',
          status: 'COMPLETED',
        },
      });

      const snapshot = await prisma.coverageSnapshot.create({
        data: {
          projectId: project.id,
          testRunId: run.id,
          requirementCoverage: 90,
          businessRuleCoverage: 85,
          entityCoverage: 80,
          stateTransitionCoverage: 75,
          permissionPolicyCoverage: 70,
          apiEndpointCoverage: 88,
          uiRouteCoverage: 65,
          uiInteractionCoverage: 60,
          dataBoundaryCoverage: 72,
          errorPathCoverage: 68,
          concurrencyScenarioCoverage: 50,
          securityCheckCoverage: 77,
          codeChangeImpactCoverage: 95,
          mutationScore: 81,
          overallScore: 76.8,
          blindSpotsJson: [{ type: 'state', detail: 'CANCELLED->REFUNDED' }],
        },
      });
      expect(snapshot.mutationScore).toBe(81);

      const defect = await prisma.defect.create({
        data: {
          projectId: project.id,
          testRunId: run.id,
          fingerprint: `fp-${Date.now()}`,
          title: 'Over-refund allowed',
          category: 'BUSINESS_RULE_VIOLATION',
          severity: 'CRITICAL',
          rawStepsJson: [{ stepId: 's1', action: 'api.post' }],
          shrunkReproDsl: 'id: repro-1\nsteps: []\n',
          screenshotUri: 'file:///evidence/s1.png',
          videoUri: 'file:///evidence/s1.webm',
          apiTraceJson: { method: 'POST', status: 200 },
          dbDiffJson: { table: 'refunds', inserted: 1 },
          serverLogSnippet: 'WARN refund check skipped',
          traceId: 'trace-123',
          suspectedCodeJson: [{ file: 'refund.service.ts', line: 42 }],
          rootCause: 'Missing max amount validation',
          confidence: 0.94,
          regressionTestCaseId: testCase.id,
          reproducedVerified: true,
        },
      });
      expect(defect.reproducedVerified).toBe(true);
      expect(defect.regressionTestCaseId).toBe(testCase.id);
      expect(defect.source).toBe('AUTO');
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
    }
  });

  it('supports manual defect provenance, custom defect patterns, SecurityComplianceRule, and SecurityAuditRun CRUD', async () => {
    const slug = `sec-compliance-smoke-${Date.now()}`;
    const project = await prisma.project.create({
      data: {
        slug,
        name: 'Security & Manual Defect Smoke Project',
        domain: 'enterprise-compliance',
      },
    });

    try {
      // Custom manual defect pattern with explicit source and enabled flag
      const pattern = await prisma.defectPattern.create({
        data: {
          projectId: project.id,
          name: 'Manual Historical Crypto Weak Cipher Pattern',
          signature: `PAT_MANUAL_WEAK_CRYPTO_${Date.now()}`,
          category: 'SECURITY_PERMISSION',
          description: 'Weak ECB/MD5 encryption detected in legacy modules',
          preventionRule: 'Enforce AES-256-GCM or SM4-GCM across all PII fields',
          source: 'MANUAL',
          enabled: true,
        },
      });
      expect(pattern.source).toBe('MANUAL');
      expect(pattern.enabled).toBe(true);

      // Manual historical defect linked to the custom pattern
      const occurredAt = new Date('2026-10-15T08:30:00.000Z');
      const manualDefect = await prisma.defect.create({
        data: {
          projectId: project.id,
          defectPatternId: pattern.id,
          fingerprint: `manual-fp-${Date.now()}`,
          title: 'Legacy export endpoint returned unmasked phone numbers',
          category: 'SECURITY_PERMISSION',
          severity: 'CRITICAL',
          status: 'CONFIRMED',
          source: 'MANUAL',
          reportedBy: 'sec-auditor@corp.example',
          preventionRule: 'Apply PII masking serializer to all export DTOs',
          affectedModule: 'billing/export',
          occurredAt,
        },
      });
      expect(manualDefect.source).toBe('MANUAL');
      expect(manualDefect.reportedBy).toBe('sec-auditor@corp.example');
      expect(manualDefect.affectedModule).toBe('billing/export');
      expect(manualDefect.preventionRule).toContain('PII masking');
      expect(manualDefect.occurredAt?.toISOString()).toBe(occurredAt.toISOString());

      // Model 28: SecurityComplianceRule with unique (projectId, code) constraint
      const rule = await prisma.securityComplianceRule.create({
        data: {
          projectId: project.id,
          code: 'CORP-CRYPTO-001',
          name: 'Prohibit AES-ECB and MD5 for sensitive payloads',
          domain: 'CRYPTO_STANDARD',
          checkKind: 'CRYPTO_STATIC',
          severity: 'CRITICAL',
          standardRef: '公司数据安全加解密规范 §3.2',
          description: 'Forbids deterministic ECB mode and legacy MD5 hashes.',
          configJson: { forbiddenAlgorithms: ['AES-ECB', 'MD5', 'SHA1'] },
          remediation: 'Migrate cipher mode to AES-256-GCM or SM4-GCM with random IV.',
          builtIn: true,
          enabled: true,
        },
      });
      expect(rule.domain).toBe('CRYPTO_STANDARD');
      expect(rule.checkKind).toBe('CRYPTO_STATIC');
      expect(rule.builtIn).toBe(true);
      expect(rule.version).toBe(1);

      // Model 29: SecurityAuditRun persisting findings and executive summary
      const auditRun = await prisma.securityAuditRun.create({
        data: {
          projectId: project.id,
          domainsJson: ['PRIVILEGE_ESCALATION', 'CRYPTO_STANDARD', 'DATA_PRIVACY'],
          totalChecks: 3,
          passedChecks: 2,
          failedChecks: 1,
          warningChecks: 0,
          complianceScore: 66.7,
          verdict: 'FAIL',
          findingsJson: [
            {
              id: 'find-1',
              ruleId: rule.id,
              ruleCode: rule.code,
              ruleName: rule.name,
              domain: 'CRYPTO_STANDARD',
              checkKind: 'CRYPTO_STATIC',
              severity: 'CRITICAL',
              status: 'FAIL',
              title: 'AES-ECB usage detected in legacy crypto helper',
              description: 'Found AES/ECB/PKCS5Padding cipher instantiation.',
            },
          ],
          summaryJson: {
            verdict: 'FAIL',
            complianceScore: 66.7,
            totalChecks: 3,
            passedChecks: 2,
            warningChecks: 0,
            failedChecks: 1,
          },
          finishedAt: new Date(),
        },
      });
      expect(auditRun.verdict).toBe('FAIL');
      expect(auditRun.complianceScore).toBe(66.7);

      // Verify Project navigation properties return newly persisted models
      const hydrated = await prisma.project.findUnique({
        where: { id: project.id },
        include: {
          securityComplianceRules: true,
          securityAuditRuns: true,
        },
      });
      expect(hydrated?.securityComplianceRules).toHaveLength(1);
      expect(hydrated?.securityAuditRuns).toHaveLength(1);
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
    }
  });

  it('supports ModelProviderConfig (Model 30) CRUD with encrypted key and health telemetry fields', async () => {
    const config = await prisma.modelProviderConfig.create({
      data: {
        name: `Smoke OpenAI Gateway ${Date.now()}`,
        providerKind: 'openai',
        baseUrl: 'https://api.deepseek.com/v1',
        apiKeyEncrypted: 'v1:00112233445566778899aabb:00112233445566778899aabbccddeeff:aabb',
        apiKeyMasked: 'sk-****9f2a',
        reasoningModel: 'deepseek-reasoner',
        economicalModel: 'deepseek-chat',
        visionModel: 'deepseek-chat',
        extraHeadersJson: { 'x-tenant': 'aqa-smoke' },
        timeoutMs: 30000,
        maxTotalTokens: 250000,
        fallbackToLocal: true,
        enabled: true,
        isActive: false,
      },
    });

    try {
      expect(config.providerKind).toBe('openai');
      expect(config.timeoutMs).toBe(30000);
      expect(config.maxTotalTokens).toBe(250000);
      expect(config.fallbackToLocal).toBe(true);
      expect(config.enabled).toBe(true);
      expect(config.isActive).toBe(false);

      const testedAt = new Date();
      const updated = await prisma.modelProviderConfig.update({
        where: { id: config.id },
        data: {
          isActive: true,
          lastTestedAt: testedAt,
          lastTestStatus: 'SUCCESS',
          lastTestLatencyMs: 128,
          lastTestMessage: '连接成功（耗时 128ms，模型 deepseek-chat，回复：OK）',
        },
      });

      expect(updated.isActive).toBe(true);
      expect(updated.lastTestStatus).toBe('SUCCESS');
      expect(updated.lastTestLatencyMs).toBe(128);
      expect(updated.lastTestMessage).toContain('连接成功');

      const activeList = await prisma.modelProviderConfig.findMany({
        where: { id: config.id, isActive: true, enabled: true },
      });
      expect(activeList).toHaveLength(1);
    } finally {
      await prisma.modelProviderConfig.delete({ where: { id: config.id } });
    }
  });
});
