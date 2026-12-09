import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { createServer, type Server } from 'node:http';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { INestApplication } from '@nestjs/common';
import { prisma, type Prisma } from '@aqa/database';
import { defaultModelGateway } from '@aqa/model-gateway';
import { createPlatformApp } from './main';
import { createGatewayLlmClient } from './services/gateway-llm-client';
import { ModelConfigService } from './services/model-config.service';
import { PipelineService } from './services/pipeline.service';

describe('@aqa/platform-api NestJS HTTP smoke & enriched endpoint suite', () => {
  let app: INestApplication;
  let baseUrl = '';
  let createdProjectId = '';

  beforeAll(async () => {
    app = await createPlatformApp();
    await app.listen(0, '127.0.0.1');
    const addr = app.getHttpServer().address();
    const port = typeof addr === 'object' && addr ? addr.port : 4899;
    baseUrl = `http://127.0.0.1:${port}/api/v1`;
  }, 20_000);

  afterAll(async () => {
    if (createdProjectId) {
      await prisma.project.deleteMany({ where: { id: createdProjectId } });
    }
    await app?.close();
  });

  it('GET /api/v1/health returns db=up and redis=up inside standard ApiEnvelope', async () => {
    const res = await fetch(`${baseUrl}/health`);
    expect(res.status).toBe(200);
    const json = (await res.json()) as {
      success: boolean;
      data: { status: string; db: string; redis: string; timestamp: string };
    };
    expect(json.success).toBe(true);
    expect(json.data.status).toBe('ok');
    expect(json.data.db).toBe('up');
    expect(json.data.redis).toBe('up');
  });

  it('GET /api/v1/system/models, /system/agents, and /docs/openapi.json return live introspection & OpenAPI 3.0.3', async () => {
    const modelsRes = await fetch(`${baseUrl}/system/models`);
    expect(modelsRes.status).toBe(200);
    const modelsJson = (await modelsRes.json()) as {
      success: boolean;
      data: {
        mode: string;
        activeModeLabel: string;
        savedConfigsCount: number;
        activeRuntime: { providerKind: string; fallbackToLocal: boolean };
        tiers: Array<{ tier: string; label: string; purpose: string; model: string }>;
        providers: Array<{ kind: string; name: string; configured: boolean }>;
        budget: { totalRequests: number };
      };
    };
    expect(modelsJson.success).toBe(true);
    expect(['remote', 'local-heuristic']).toContain(modelsJson.data.mode);
    expect(['远程大模型接口', '本地确定性启发式引擎']).toContain(
      modelsJson.data.activeModeLabel
    );
    expect(typeof modelsJson.data.savedConfigsCount).toBe('number');
    expect(modelsJson.data.activeRuntime.providerKind).toBeTruthy();
    expect(modelsJson.data.tiers.map((t) => t.tier)).toEqual([
      'REASONING',
      'ECONOMICAL',
      'VISION',
    ]);
    expect(modelsJson.data.tiers.map((t) => t.label)).toEqual([
      '强推理层',
      '经济快速层',
      '视觉多模态层',
    ]);
    expect(modelsJson.data.tiers[0].purpose).toContain('深度意图拆解');
    expect(modelsJson.data.providers.length).toBeGreaterThanOrEqual(4);
    expect(
      modelsJson.data.providers.find((p) => p.kind === 'openai')?.name
    ).toBe('OpenAI 兼容接口');
    expect(
      modelsJson.data.providers.find((p) => p.kind === 'local-heuristic')?.name
    ).toBe('本地确定性启发式引擎');

    const agentsRes = await fetch(`${baseUrl}/system/agents`);
    expect(agentsRes.status).toBe(200);
    const agentsJson = (await agentsRes.json()) as {
      success: boolean;
      data: {
        agents: Array<{
          id: string;
          role: string;
          displayName: string;
          description: string;
          tier: string;
          tierLabel: string;
          permissionLabels: string[];
          frozenExpectationLocked: boolean;
        }>;
        skills: Array<{
          id: string;
          name: string;
          description: string;
          applicableRoleLabels: string[];
        }>;
      };
    };
    expect(agentsJson.success).toBe(true);
    expect(agentsJson.data.agents).toHaveLength(13);
    expect(agentsJson.data.agents.every((a) => a.frozenExpectationLocked)).toBe(true);
    expect(
      agentsJson.data.agents.find((a) => a.role === 'qa-supervisor')?.displayName
    ).toBe('QA 总控编排官');
    expect(
      agentsJson.data.agents.find((a) => a.role === 'test-verifier')?.displayName
    ).toBe('独立结果验证官');
    expect(
      agentsJson.data.agents.every(
        (a) =>
          /[\u4e00-\u9fa5]/.test(a.displayName) &&
          /[\u4e00-\u9fa5]/.test(a.description) &&
          /[\u4e00-\u9fa5]/.test(a.tierLabel) &&
          a.permissionLabels.length > 0 &&
          a.permissionLabels.every((lbl) => /[\u4e00-\u9fa5]/.test(lbl))
      )
    ).toBe(true);
    expect(agentsJson.data.skills).toHaveLength(7);
    expect(
      agentsJson.data.skills.find((s) => s.id === 'functional-testing')?.name
    ).toBe('功能测试技能');
    expect(
      agentsJson.data.skills.every(
        (s) =>
          /[\u4e00-\u9fa5]/.test(s.name) &&
          /[\u4e00-\u9fa5]/.test(s.description) &&
          s.applicableRoleLabels.length > 0 &&
          s.applicableRoleLabels.every((lbl) => /[\u4e00-\u9fa5]/.test(lbl))
      )
    ).toBe(true);

    const openApiRes = await fetch(`${baseUrl}/docs/openapi.json`);
    expect(openApiRes.status).toBe(200);
    const spec = (await openApiRes.json()) as {
      openapi: string;
      info: { title: string };
      paths: Record<string, unknown>;
    };
    expect(spec.openapi).toBe('3.0.3');
    expect(spec.info.title).toContain('Autonomous QA Platform');
    expect(spec.paths['/defects/{defectId}']).toBeDefined();
    expect(spec.paths['/test-cases/{caseId}/run']).toBeDefined();
    expect(spec.paths['/projects/{id}/report/export']).toBeDefined();
    expect(spec.paths['/projects/{id}/benchmark-runs']).toBeDefined();
    expect(spec.paths['/system/agents']).toBeDefined();
    expect(spec.paths['/system/model-configs']).toBeDefined();
    expect(spec.paths['/system/model-configs/{id}']).toBeDefined();
    expect(spec.paths['/system/model-configs/{id}/activate']).toBeDefined();
    expect(spec.paths['/system/model-configs/deactivate-remote']).toBeDefined();
    expect(spec.paths['/system/model-configs/test']).toBeDefined();
    expect(spec.paths['/projects/{id}/defects/import']).toBeDefined();
    expect(spec.paths['/projects/{id}/defects/prevention-summary']).toBeDefined();
    expect(spec.paths['/projects/{id}/defect-patterns']).toBeDefined();
    expect(spec.paths['/defect-patterns/{patternId}']).toBeDefined();
    expect(spec.paths['/projects/{id}/security/rules']).toBeDefined();
    expect(spec.paths['/security/rules/{ruleId}']).toBeDefined();
    expect(spec.paths['/projects/{id}/security/audit']).toBeDefined();
    expect(spec.paths['/projects/{id}/security/runs']).toBeDefined();
    expect(spec.paths['/security/runs/{runId}']).toBeDefined();
    expect(spec.paths['/security/runs/{runId}/findings/{ruleCode}/create-defect']).toBeDefined();
  });

  it('POST /api/v1/dsl/validate and /compile validate and produce frozenExpectationHash', async () => {
    const dslYaml = `
id: api-smoke-dsl-01
version: "1.0"
name: Health API Smoke
strategy: CONTRACT_SCHEMA
priority: P0
requirements: [REQ-HEALTH-1]
rules: [RULE-HEALTH-200]
steps:
  - id: s1
    action: api.get
    params:
      url: "${baseUrl}/health"
    saveAs: res
assertions:
  - id: a1
    type: equals
    layer: API
    priority: P0
    target: "\${res.status}"
    expected: 200
`;
    const valRes = await fetch(`${baseUrl}/dsl/validate`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ dslYaml }),
    });
    expect(valRes.status).toBe(201);
    const valJson = (await valRes.json()) as { success: boolean; data: { valid: boolean } };
    expect(valJson.success).toBe(true);
    expect(valJson.data.valid).toBe(true);

    const compRes = await fetch(`${baseUrl}/dsl/compile`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ dslYaml }),
    });
    expect(compRes.status).toBe(201);
    const compJson = (await compRes.json()) as {
      success: boolean;
      data: { frozenExpectationHash: string };
    };
    expect(compJson.success).toBe(true);
    expect(compJson.data.frozenExpectationHash).toMatch(/^[a-f0-9]{64}$/);
  });

  it('serves full project lifecycle, TestCase CRUD + live single-case run, Defect triage + reverify + homologous scan, blind-spot fill, risks, benchmark, explorationGraph, and HTML/Markdown report export', async () => {
    const slug = `api-smoke-${Date.now()}`;
    const createRes = await fetch(`${baseUrl}/projects`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        name: 'API Smoke Project',
        slug,
        description: 'Automated NestJS API smoke verification project',
        apiBaseUrl: baseUrl,
      }),
    });
    expect(createRes.status).toBe(201);
    const created = (await createRes.json()) as { success: boolean; data: { id: string } };
    expect(created.success).toBe(true);
    createdProjectId = created.data.id;

    // 1. Verify all core GET endpoints return standard envelope
    const endpoints = [
      `/cockpit/summary?projectId=${createdProjectId}`,
      `/projects`,
      `/projects/${createdProjectId}`,
      `/projects/${createdProjectId}/business-map`,
      `/projects/${createdProjectId}/business-models`,
      `/projects/${createdProjectId}/business-rules`,
      `/projects/${createdProjectId}/test-cases`,
      `/projects/${createdProjectId}/test-runs`,
      `/projects/${createdProjectId}/defects`,
      `/projects/${createdProjectId}/coverage`,
      `/projects/${createdProjectId}/evolution`,
      `/projects/${createdProjectId}/release-decisions`,
      `/projects/${createdProjectId}/risks`,
    ];

    for (const ep of endpoints) {
      const r = await fetch(`${baseUrl}${ep}`);
      expect(r.status, `Endpoint ${ep} failed`).toBe(200);
      const body = (await r.json()) as { success: boolean; data: unknown };
      expect(body.success, `Endpoint ${ep} envelope`).toBe(true);
      expect(body.data).toBeDefined();
    }

    // 2. TestCase CRUD + Live Single-Case Run
    const tcYaml = `
id: TC_CRUD_HEALTH_01
version: "1.0"
name: Live Health Verification
strategy: CONTRACT_SCHEMA
priority: P0
steps:
  - id: get_health
    action: api.get
    params:
      url: "${baseUrl}/health"
    saveAs: res
assertions:
  - id: assert_200
    type: equals
    layer: API
    priority: P0
    target: "\${res.status}"
    expected: 200
`;
    const createTcRes = await fetch(`${baseUrl}/projects/${createdProjectId}/test-cases`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ dslYaml: tcYaml }),
    });
    expect(createTcRes.status).toBe(201);
    const createdTc = (await createTcRes.json()) as {
      success: boolean;
      data: { id: string; version: number; frozenExpectationHash: string };
    };
    expect(createdTc.success).toBe(true);
    expect(createdTc.data.frozenExpectationHash).toMatch(/^[a-f0-9]{64}$/);
    const caseId = createdTc.data.id;

    // Update DSL -> bumps version & recomputes frozen hash
    const updatedYaml = tcYaml.replace('expected: 200', 'expected: 200\n    name: Must return 200 OK');
    const putTcRes = await fetch(`${baseUrl}/test-cases/${caseId}`, {
      method: 'PUT',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ dslYaml: updatedYaml, name: 'Live Health Verification v2' }),
    });
    expect(putTcRes.status).toBe(200);
    const updatedTc = (await putTcRes.json()) as {
      success: boolean;
      data: { version: number; name: string };
    };
    expect(updatedTc.success).toBe(true);
    expect(updatedTc.data.version).toBeGreaterThan(createdTc.data.version);
    expect(updatedTc.data.name).toBe('Live Health Verification v2');

    // Run single test case live -> PASSED with 8-layer oracleSummaryJson
    const runTcRes = await fetch(`${baseUrl}/test-cases/${caseId}/run`, {
      method: 'POST',
    });
    expect(runTcRes.status).toBe(201);
    const runTcJson = (await runTcRes.json()) as {
      success: boolean;
      data: {
        runId: string;
        verdict: string;
        stepExecutions: unknown[];
        oracleSummaryJson: { verdict: string };
      };
    };
    expect(runTcJson.success).toBe(true);
    expect(runTcJson.data.verdict).toBe('PASSED');
    expect(runTcJson.data.stepExecutions.length).toBeGreaterThanOrEqual(1);
    expect(runTcJson.data.oracleSummaryJson.verdict).toBe('PASSED');

    // Verify GET /test-runs/:runId returns explorationGraph when exploratory summary exists
    const expRun = await prisma.testRun.create({
      data: {
        projectId: createdProjectId,
        mode: 'EXPLORATORY',
        status: 'PASSED',
        summaryJson: {
          states: [{ fingerprint: 'fp-1', route: '/dashboard', actorRole: 'ADMIN' }],
          transitions: [{ from: 'fp-1', to: 'fp-2', action: 'click:Reports' }],
          anomalies: [],
        } as Prisma.InputJsonValue,
      },
    });
    const expRunRes = await fetch(`${baseUrl}/test-runs/${expRun.id}`);
    expect(expRunRes.status).toBe(200);
    const expRunJson = (await expRunRes.json()) as {
      success: boolean;
      data: { explorationGraph: { states: unknown[]; transitions: unknown[]; anomalies: unknown[] } };
    };
    expect(expRunJson.success).toBe(true);
    expect(expRunJson.data.explorationGraph.states).toHaveLength(1);
    expect(expRunJson.data.explorationGraph.transitions).toHaveLength(1);

    // 3. Defect Triage (PATCH), Re-Verify (POST /reverify), and Homologous Scan
    const seededDefect = await prisma.defect.create({
      data: {
        projectId: createdProjectId,
        fingerprint: `fp-test-${Date.now()}`,
        title: 'Seeded Health Regression Check',
        category: 'API_CONTRACT',
        severity: 'HIGH',
        status: 'OPEN',
        regressionTestCaseId: caseId,
        shrunkReproDsl: tcYaml,
      },
    });

    // Reject invalid status with HTTP 400
    const badPatch = await fetch(`${baseUrl}/defects/${seededDefect.id}`, {
      method: 'PATCH',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ status: 'BOGUS_STATUS' }),
    });
    expect(badPatch.status).toBe(400);

    // Valid triage update persists status, severity, assignee & triageHistory
    const patchRes = await fetch(`${baseUrl}/defects/${seededDefect.id}`, {
      method: 'PATCH',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        status: 'CONFIRMED',
        severity: 'CRITICAL',
        assignee: 'qa-lead',
        triageNote: 'Confirmed during API smoke suite',
      }),
    });
    expect(patchRes.status).toBe(200);
    const patchJson = (await patchRes.json()) as {
      success: boolean;
      data: { status: string; severity: string; assignee: string; triageHistory: unknown[] };
    };
    expect(patchJson.success).toBe(true);
    expect(patchJson.data.status).toBe('CONFIRMED');
    expect(patchJson.data.severity).toBe('CRITICAL');
    expect(patchJson.data.assignee).toBe('qa-lead');
    expect(patchJson.data.triageHistory.length).toBe(1);

    // Live re-verify runs linked regression test against /health -> PASSED -> autoSuggestedStatus=FIXED
    const reverifyRes = await fetch(`${baseUrl}/defects/${seededDefect.id}/reverify`, {
      method: 'POST',
    });
    expect(reverifyRes.status).toBe(201);
    const reverifyJson = (await reverifyRes.json()) as {
      success: boolean;
      data: {
        verdict: string;
        passed: boolean;
        executionId: string;
        autoSuggestedStatus: string;
      };
    };
    expect(reverifyJson.success).toBe(true);
    expect(reverifyJson.data.verdict).toBe('PASSED');
    expect(reverifyJson.data.passed).toBe(true);
    expect(reverifyJson.data.executionId).toBeTruthy();
    expect(reverifyJson.data.autoSuggestedStatus).toBe('FIXED');

    // Homologous scan endpoint
    const homRes = await fetch(`${baseUrl}/projects/${createdProjectId}/defects/homologous-scan`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ category: 'API_CONTRACT' }),
    });
    expect(homRes.status).toBe(201);
    const homJson = (await homRes.json()) as {
      success: boolean;
      data: { targets: unknown[]; generatedCount: number; testCases: unknown[] };
    };
    expect(homJson.success).toBe(true);
    expect(Array.isArray(homJson.data.targets)).toBe(true);

    // 4. Coverage Blind-Spot Auto-Fill
    const fillRes = await fetch(`${baseUrl}/projects/${createdProjectId}/coverage/fill-blind-spots`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ maxCases: 3 }),
    });
    expect(fillRes.status).toBe(201);
    const fillJson = (await fillRes.json()) as {
      success: boolean;
      data: { generatedCount: number; testCases: unknown[] };
    };
    expect(fillJson.success).toBe(true);
    expect(fillJson.data.generatedCount).toBeGreaterThanOrEqual(1);

    // 5. 10-Category Seeded Benchmark Run
    const benchRes = await fetch(`${baseUrl}/projects/${createdProjectId}/benchmark-runs`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({}),
    });
    expect(benchRes.status).toBe(201);
    const benchJson = (await benchRes.json()) as {
      success: boolean;
      data: {
        id: string;
        suite: string;
        currentScore: number;
        metricsJson: { categoryBreakdown: unknown[]; totalSeeded: number };
      };
    };
    expect(benchJson.success).toBe(true);
    expect(benchJson.data.suite).toBe('aqa-10-category-seeded-benchmark-v1');
    expect(benchJson.data.metricsJson.totalSeeded).toBe(10);
    expect(benchJson.data.metricsJson.categoryBreakdown).toHaveLength(10);

    // 6. Report Export (Markdown & standalone HTML attachments)
    const mdRes = await fetch(
      `${baseUrl}/projects/${createdProjectId}/report/export?format=markdown`
    );
    expect(mdRes.status).toBe(200);
    expect(mdRes.headers.get('content-disposition')).toContain('.md');
    const mdText = await mdRes.text();
    expect(mdText).toContain('# AQA Autonomous Quality & Release Gate Report');
    expect(mdText).toContain('14-Dimension Business Coverage');

    const htmlRes = await fetch(
      `${baseUrl}/projects/${createdProjectId}/report/export?format=html`
    );
    expect(htmlRes.status).toBe(200);
    expect(htmlRes.headers.get('content-disposition')).toContain('.html');
    const htmlText = await htmlRes.text();
    expect(htmlText).toContain('<!DOCTYPE html>');
    expect(htmlText).toContain('API Smoke Project');

    // 7. Delete TestCase safely
    const delRes = await fetch(`${baseUrl}/test-cases/${caseId}`, { method: 'DELETE' });
    expect(delRes.status).toBe(200);
    const delJson = (await delRes.json()) as { success: boolean; data: { deleted: boolean } };
    expect(delJson.success).toBe(true);
    expect(delJson.data.deleted).toBe(true);

    // 8. Trigger mutation self-eval and release-check
    const mutRes = await fetch(`${baseUrl}/projects/${createdProjectId}/mutation-runs`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ targetScope: 'smoke' }),
    });
    expect(mutRes.status).toBe(201);
    const mutJson = (await mutRes.json()) as { success: boolean; data: { totalMutants: number } };
    expect(mutJson.success).toBe(true);
    expect(mutJson.data.totalMutants).toBeGreaterThan(0);

    const gateRes = await fetch(`${baseUrl}/projects/${createdProjectId}/release-check`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({}),
    });
    expect(gateRes.status).toBe(201);
    const gateJson = (await gateRes.json()) as { success: boolean; data: { verdict: string } };
    expect(gateJson.success).toBe(true);
    expect(['ALLOW', 'WARN', 'BLOCK']).toContain(gateJson.data.verdict);
  }, 45_000);

  it('supports Manual Historical Defect Entry, Batch Import, Prevention Summary, Pattern CRUD, Security Compliance 14-rule auto-seed, Custom Rule CRUD, Live Audit, Finding-to-Defect, Cockpit securityOverview, and Report sections', async () => {
    // Create an isolated temporary target repo containing both compliant SM4 and weak AES/ECB
    const tempRepo = mkdtempSync(join(tmpdir(), 'aqa-sec-api-'));
    let secProjectId = '';
    try {
      writeFileSync(
        join(tempRepo, 'CryptoSample.java'),
        [
          'public class CryptoSample {',
          '  // Compliant SM4 usage',
          '  String sm4 = "SM4/CBC/PKCS5Padding";',
          '  // Deliberate weak cipher for compliance scanner test',
          '  String bad = "AES/ECB/PKCS5Padding";',
          '}',
        ].join('\n'),
        'utf-8'
      );

      const slug = `sec-hist-${Date.now()}`;
      const projRes = await fetch(`${baseUrl}/projects`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          name: 'Security & Historical Defect Smoke Project',
          slug,
          repoPath: tempRepo,
          apiBaseUrl: baseUrl,
        }),
      });
      expect(projRes.status).toBe(201);
      const projJson = (await projRes.json()) as { success: boolean; data: { id: string } };
      secProjectId = projJson.data.id;

      // 1. Manual historical defect entry -> creates Defect(MANUAL) + DefectPattern + REG_* TestCase
      const manualRes = await fetch(`${baseUrl}/projects/${secProjectId}/defects`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          title: '跨部门合同编号重复创建历史漏洞',
          category: 'DATA_INTEGRITY',
          severity: 'HIGH',
          status: 'FIXED',
          reportedBy: 'qa-architect',
          affectedModule: 'contract-management',
          affectedEndpoint: 'GET /health',
          expectedBehavior: '同公司内合同编号全局唯一',
          actualBehavior: '跨部门并发创建产生了重复合同编号',
          rootCause: '缺少公司维度唯一索引校验',
          preventionRule: '所有合同写入接口必须校验公司维度唯一约束并保持回归用例',
          autoCreatePattern: true,
          autoGenerateRegression: true,
          autoHomologousScan: true,
        }),
      });
      expect(manualRes.status).toBe(201);
      const manualJson = (await manualRes.json()) as {
        success: boolean;
        data: {
          defect: { id: string; source: string; affectedModule: string };
          defectPattern: { id: string; source: string };
          regressionTestCase: { id: string; code: string; isRegression: boolean; frozenExpectationHash: string };
          deduplicated: boolean;
        };
      };
      expect(manualJson.success).toBe(true);
      expect(manualJson.data.defect.source).toBe('MANUAL');
      expect(manualJson.data.defect.affectedModule).toBe('contract-management');
      expect(manualJson.data.defectPattern.source).toBe('MANUAL');
      expect(manualJson.data.regressionTestCase.isRegression).toBe(true);
      expect(manualJson.data.regressionTestCase.code.startsWith('REG_')).toBe(true);
      expect(manualJson.data.regressionTestCase.frozenExpectationHash).toMatch(/^[a-f0-9]{64}$/);
      expect(manualJson.data.deduplicated).toBe(false);

      // Source filter on GET /projects/:id/defects?source=MANUAL
      const manualListRes = await fetch(`${baseUrl}/projects/${secProjectId}/defects?source=MANUAL`);
      expect(manualListRes.status).toBe(200);
      const manualListJson = (await manualListRes.json()) as {
        success: boolean;
        data: Array<{ source: string }>;
      };
      expect(manualListJson.success).toBe(true);
      expect(manualListJson.data.length).toBeGreaterThanOrEqual(1);
      expect(manualListJson.data.every((d) => d.source === 'MANUAL')).toBe(true);

      // 2. Batch import historical defects (YAML format)
      const importRes = await fetch(`${baseUrl}/projects/${secProjectId}/defects/import`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          format: 'yaml',
          content: [
            '- title: 导出报表金额精度丢失历史故障',
            '  category: BUSINESS_RULE_VIOLATION',
            '  severity: MEDIUM',
            '  affectedModule: billing-export',
            '  preventionRule: 金额汇总必须使用 DECIMAL 精确计算',
          ].join('\n'),
        }),
      });
      expect(importRes.status).toBe(201);
      const importJson = (await importRes.json()) as {
        success: boolean;
        data: { total: number; imported: number; defects: Array<{ source: string }> };
      };
      expect(importJson.success).toBe(true);
      expect(importJson.data.total).toBe(1);
      expect(importJson.data.imported).toBe(1);
      expect(importJson.data.defects[0].source).toBe('IMPORTED');

      // 3. Historical defect prevention summary
      const prevRes = await fetch(`${baseUrl}/projects/${secProjectId}/defects/prevention-summary`);
      expect(prevRes.status).toBe(200);
      const prevJson = (await prevRes.json()) as {
        success: boolean;
        data: {
          totalHistoricalDefects: number;
          manualDefects: number;
          importedDefects: number;
          activePatterns: number;
          regressionCasesCount: number;
        };
      };
      expect(prevJson.success).toBe(true);
      expect(prevJson.data.totalHistoricalDefects).toBeGreaterThanOrEqual(2);
      expect(prevJson.data.manualDefects).toBeGreaterThanOrEqual(1);
      expect(prevJson.data.importedDefects).toBeGreaterThanOrEqual(1);
      expect(prevJson.data.regressionCasesCount).toBeGreaterThanOrEqual(1);

      // 4. Custom DefectPattern CRUD (POST / PATCH / DELETE) + CANONICAL delete protection
      const patCreateRes = await fetch(`${baseUrl}/projects/${secProjectId}/defect-patterns`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          name: '自定义并发幂等防重模式',
          category: 'CONCURRENCY_RACE',
          preventionRule: '写接口必须校验幂等键',
        }),
      });
      expect(patCreateRes.status).toBe(201);
      const patCreated = (await patCreateRes.json()) as {
        success: boolean;
        data: { id: string; source: string; enabled: boolean };
      };
      expect(patCreated.data.source).toBe('MANUAL');

      const patPatchRes = await fetch(`${baseUrl}/defect-patterns/${patCreated.data.id}`, {
        method: 'PATCH',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ enabled: false, preventionRule: '已更新防复发规则' }),
      });
      expect(patPatchRes.status).toBe(200);
      const patPatched = (await patPatchRes.json()) as {
        success: boolean;
        data: { enabled: boolean; preventionRule: string };
      };
      expect(patPatched.data.enabled).toBe(false);
      expect(patPatched.data.preventionRule).toBe('已更新防复发规则');

      const patDelRes = await fetch(`${baseUrl}/defect-patterns/${patCreated.data.id}`, {
        method: 'DELETE',
      });
      expect(patDelRes.status).toBe(200);

      // Seed canonical patterns & verify deleting CANONICAL returns 400
      const canonicalPat = await prisma.defectPattern.create({
        data: {
          projectId: secProjectId,
          name: 'Canonical Smoke Pattern',
          signature: `CANONICAL_TEST_${Date.now()}`,
          category: 'FUNCTIONAL',
          source: 'CANONICAL',
          enabled: true,
        },
      });
      const badPatDelRes = await fetch(`${baseUrl}/defect-patterns/${canonicalPat.id}`, {
        method: 'DELETE',
      });
      expect(badPatDelRes.status).toBe(400);

      // 5. Security & Corporate Compliance Rules: auto-seed 14 built-in rules
      const rulesRes = await fetch(`${baseUrl}/projects/${secProjectId}/security/rules`);
      expect(rulesRes.status).toBe(200);
      const rulesJson = (await rulesRes.json()) as {
        success: boolean;
        data: Array<{ id: string; code: string; builtIn: boolean; enabled: boolean; version: number }>;
      };
      expect(rulesJson.success).toBe(true);
      expect(rulesJson.data).toHaveLength(14);
      expect(rulesJson.data.every((r) => r.builtIn)).toBe(true);

      // Deleting a built-in rule MUST return 400
      const builtInDelRes = await fetch(`${baseUrl}/security/rules/${rulesJson.data[0].id}`, {
        method: 'DELETE',
      });
      expect(builtInDelRes.status).toBe(400);

      // Create custom corporate compliance rule -> PATCH -> DELETE
      const customRuleRes = await fetch(`${baseUrl}/projects/${secProjectId}/security/rules`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          code: 'CORP-TEST-001',
          name: '自定义源码安全扫描规范',
          domain: 'CORPORATE_GOVERNANCE',
          checkKind: 'CODE_REGEX',
          severity: 'MEDIUM',
          standardRef: '公司研发安全规范 §9.1',
          configJson: { pattern: 'TODO_INSECURE_MARKER', fileExtensions: ['.java'] },
          remediation: '移除不安全调试标记',
        }),
      });
      expect(customRuleRes.status).toBe(201);
      const customRule = (await customRuleRes.json()) as {
        success: boolean;
        data: { id: string; builtIn: boolean; version: number; enabled: boolean };
      };
      expect(customRule.data.builtIn).toBe(false);
      expect(customRule.data.version).toBe(1);

      const patchRuleRes = await fetch(`${baseUrl}/security/rules/${customRule.data.id}`, {
        method: 'PATCH',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ enabled: false, remediation: '更新后的修复建议' }),
      });
      expect(patchRuleRes.status).toBe(200);
      const patchedRule = (await patchRuleRes.json()) as {
        success: boolean;
        data: { enabled: boolean; version: number };
      };
      expect(patchedRule.data.enabled).toBe(false);
      expect(patchedRule.data.version).toBe(2);

      const delRuleRes = await fetch(`${baseUrl}/security/rules/${customRule.data.id}`, {
        method: 'DELETE',
      });
      expect(delRuleRes.status).toBe(200);

      // 6. Trigger live Security & Corporate Compliance Audit (detects AES/ECB in tempRepo!)
      const auditRes = await fetch(`${baseUrl}/projects/${secProjectId}/security/audit`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          domains: ['CRYPTO_STANDARD'],
          includeRuntimeChecks: false,
        }),
      });
      expect(auditRes.status).toBe(201);
      const auditJson = (await auditRes.json()) as {
        success: boolean;
        data: {
          id: string;
          verdict: string;
          complianceScore: number;
          totalChecks: number;
          findingsJson: Array<{ ruleCode: string; status: string }>;
          summaryJson: { cryptoSummary?: { compliantAlgorithmsFound?: unknown[] } };
        };
      };
      expect(auditJson.success).toBe(true);
      expect(auditJson.data.totalChecks).toBeGreaterThanOrEqual(1);
      const cryptoFail = auditJson.data.findingsJson.find(
        (f) => f.ruleCode === 'SEC-CRYPTO-001' && f.status !== 'PASS'
      );
      expect(cryptoFail).toBeDefined();

      // List & Get security audit runs
      const listRunsRes = await fetch(`${baseUrl}/projects/${secProjectId}/security/runs`);
      expect(listRunsRes.status).toBe(200);
      const listRunsJson = (await listRunsRes.json()) as {
        success: boolean;
        data: Array<{ id: string }>;
      };
      expect(listRunsJson.data.some((r) => r.id === auditJson.data.id)).toBe(true);

      const getRunRes = await fetch(`${baseUrl}/security/runs/${auditJson.data.id}`);
      expect(getRunRes.status).toBe(200);

      // 7. 1-Click Finding-to-Defect conversion + deduplication verification
      const toDefectRes1 = await fetch(
        `${baseUrl}/security/runs/${auditJson.data.id}/findings/SEC-CRYPTO-001/create-defect`,
        { method: 'POST' }
      );
      expect(toDefectRes1.status).toBe(201);
      const toDefectJson1 = (await toDefectRes1.json()) as {
        success: boolean;
        data: { defect: { id: string; category: string; source: string }; deduplicated: boolean };
      };
      expect(toDefectJson1.data.defect.category).toBe('SECURITY_PERMISSION');
      expect(toDefectJson1.data.defect.source).toBe('AUTO');
      expect(toDefectJson1.data.deduplicated).toBe(false);

      const toDefectRes2 = await fetch(
        `${baseUrl}/security/runs/${auditJson.data.id}/findings/SEC-CRYPTO-001/create-defect`,
        { method: 'POST' }
      );
      expect(toDefectRes2.status).toBe(201);
      const toDefectJson2 = (await toDefectRes2.json()) as {
        success: boolean;
        data: { defect: { id: string }; deduplicated: boolean };
      };
      expect(toDefectJson2.data.defect.id).toBe(toDefectJson1.data.defect.id);
      expect(toDefectJson2.data.deduplicated).toBe(true);

      // 8. Cockpit summary includes securityOverview & historicalDefectCount
      const cockpitRes = await fetch(`${baseUrl}/cockpit/summary?projectId=${secProjectId}`);
      expect(cockpitRes.status).toBe(200);
      const cockpitJson = (await cockpitRes.json()) as {
        success: boolean;
        data: {
          historicalDefectCount: number;
          securityOverview: { runId: string; verdict: string; complianceScore: number } | null;
        };
      };
      expect(cockpitJson.data.historicalDefectCount).toBeGreaterThanOrEqual(3);
      expect(cockpitJson.data.securityOverview?.runId).toBe(auditJson.data.id);

      // 9. Exported Markdown & HTML reports include Security Compliance & Historical Defect Prevention
      const mdRep = await (
        await fetch(`${baseUrl}/projects/${secProjectId}/report/export?format=markdown`)
      ).text();
      expect(mdRep).toContain('安全与企业合规评估');
      expect(mdRep).toContain('历史缺陷防复发统计');

      const htmlRep = await (
        await fetch(`${baseUrl}/projects/${secProjectId}/report/export?format=html`)
      ).text();
      expect(htmlRep).toContain('安全与企业合规评估');
      expect(htmlRep).toContain('历史缺陷防复发统计');
    } finally {
      if (secProjectId) {
        await prisma.project.deleteMany({ where: { id: secProjectId } });
      }
      rmSync(tempRepo, { recursive: true, force: true });
    }
  }, 45_000);

  it('supports Model Configuration Center CRUD, AES-256-GCM secret redaction, key preservation on update, live hot-reload, OpenAI stub connectivity probe, activate/deactivate-remote, and cleanup', async () => {
    // Spin up a local stub OpenAI-compatible HTTP server to verify live connectivity probes
    const rawSecret = 'sk-aqa-test-secret-9876543210abcd';
    let lastReceivedAuth = '';
    let lastReceivedCustomHeader = '';
    let lastReceivedModel = '';

    const stubServer: Server = createServer((req, res) => {
      if (req.method === 'POST' && req.url === '/v1/chat/completions') {
        lastReceivedAuth = String(req.headers.authorization ?? '');
        lastReceivedCustomHeader = String(req.headers['x-aqa-gateway-test'] ?? '');
        const chunks: Buffer[] = [];
        req.on('data', (chunk: Buffer) => chunks.push(chunk));
        req.on('end', () => {
          try {
            const parsed = JSON.parse(Buffer.concat(chunks).toString('utf8')) as {
              model?: string;
            };
            lastReceivedModel = parsed.model ?? '';
          } catch {
            lastReceivedModel = '';
          }
          res.writeHead(200, { 'content-type': 'application/json' });
          res.end(
            JSON.stringify({
              id: 'chatcmpl-stub-01',
              model: lastReceivedModel || 'stub-reasoning-2',
              choices: [
                {
                  index: 0,
                  message: { role: 'assistant', content: 'OK' },
                  finish_reason: 'stop',
                },
              ],
              usage: { prompt_tokens: 6, completion_tokens: 2, total_tokens: 8 },
            })
          );
        });
        return;
      }
      res.writeHead(404, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: { message: 'Not Found' } }));
    });

    await new Promise<void>((resolve) => {
      stubServer.listen(0, '127.0.0.1', () => resolve());
    });
    const stubAddr = stubServer.address();
    const stubPort = typeof stubAddr === 'object' && stubAddr ? stubAddr.port : 0;
    const stubBaseUrl = `http://127.0.0.1:${stubPort}/v1`;

    const createdIds: string[] = [];
    // Snapshot any pre-existing active configs (e.g., operator's live DeepSeek config)
    // so test cleanup restores active state without mutating operator settings.
    const previouslyActiveRows = await prisma.modelProviderConfig.findMany({
      where: { isActive: true },
      select: { id: true },
    });
    const previouslyActiveIds = previouslyActiveRows.map((row) => row.id);

    try {
      // 1. GET /system/model-configs returns all 7 Chinese OpenAI-compatible presets
      const initialListRes = await fetch(`${baseUrl}/system/model-configs`);
      expect(initialListRes.status).toBe(200);
      const initialListJson = (await initialListRes.json()) as {
        success: boolean;
        data: {
          configs: unknown[];
          presets: Array<{ id: string; name: string }>;
          activeConfigId: string | null;
          activeRuntime: { providerKind: string };
        };
      };
      expect(initialListJson.success).toBe(true);
      expect(initialListJson.data.presets).toHaveLength(7);
      expect(initialListJson.data.presets.some((p) => p.id === 'deepseek')).toBe(true);

      // 2. Reject invalid URL protocol with HTTP 400
      const invalidRes = await fetch(`${baseUrl}/system/model-configs`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          name: '非法协议测试',
          baseUrl: 'ftp://invalid-gateway.local/v1',
          reasoningModel: 'm1',
          economicalModel: 'm2',
          visionModel: 'm3',
        }),
      });
      expect(invalidRes.status).toBe(400);

      // 3. POST /system/model-configs (isActive: true) -> encrypts key, never returns ciphertext, hot-reloads gateway
      const createRes1 = await fetch(`${baseUrl}/system/model-configs`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          name: '测试 OpenAI 兼容网关 A',
          providerKind: 'openai',
          baseUrl: `${stubBaseUrl}/chat/completions`,
          apiKey: rawSecret,
          reasoningModel: 'stub-reasoning-1',
          economicalModel: 'stub-fast-1',
          visionModel: 'stub-vision-1',
          extraHeadersJson: { 'X-AQA-Gateway-Test': 'header-verified' },
          timeoutMs: 12_000,
          maxTotalTokens: 320_000,
          fallbackToLocal: true,
          isActive: true,
        }),
      });
      expect(createRes1.status).toBe(201);
      const createRawText1 = await createRes1.text();
      // Security invariant: raw secret and encrypted envelope must NEVER appear in HTTP output
      expect(createRawText1).not.toContain(rawSecret);
      expect(createRawText1).not.toContain('apiKeyEncrypted');
      const createJson1 = JSON.parse(createRawText1) as {
        success: boolean;
        data: {
          id: string;
          name: string;
          baseUrl: string;
          apiKeyMasked: string;
          hasApiKey: boolean;
          isActive: boolean;
          reasoningModel: string;
        };
      };
      expect(createJson1.success).toBe(true);
      const id1 = createJson1.data.id;
      createdIds.push(id1);
      expect(createJson1.data.baseUrl).toBe(stubBaseUrl);
      expect(createJson1.data.apiKeyMasked).toBe('sk-****abcd');
      expect(createJson1.data.hasApiKey).toBe(true);
      expect(createJson1.data.isActive).toBe(true);

      // Verify DB stored encrypted envelope (never plaintext)
      const dbRow1 = await prisma.modelProviderConfig.findUnique({ where: { id: id1 } });
      expect(dbRow1?.apiKeyEncrypted).toBeTruthy();
      expect(dbRow1?.apiKeyEncrypted).not.toContain(rawSecret);
      expect(dbRow1?.apiKeyEncrypted?.startsWith('v1:')).toBe(true);

      // Verify GET /system/models immediately reflects hot-reloaded remote config
      const liveModels1 = (await (await fetch(`${baseUrl}/system/models`)).json()) as {
        success: boolean;
        data: {
          mode: string;
          activeModeLabel: string;
          activeConfigName: string;
          activeBaseUrl: string;
          savedConfigsCount: number;
          tiers: Array<{ tier: string; model: string }>;
          budget: { maxTotalTokens: number };
        };
      };
      expect(liveModels1.data.mode).toBe('remote');
      expect(liveModels1.data.activeModeLabel).toBe('远程大模型接口');
      expect(liveModels1.data.activeConfigName).toBe('测试 OpenAI 兼容网关 A');
      expect(liveModels1.data.activeBaseUrl).toBe(stubBaseUrl);
      expect(liveModels1.data.savedConfigsCount).toBeGreaterThanOrEqual(1);
      expect(
        liveModels1.data.tiers.find((t) => t.tier === 'REASONING')?.model
      ).toBe('stub-reasoning-1');
      expect(
        liveModels1.data.tiers.find((t) => t.tier === 'ECONOMICAL')?.model
      ).toBe('stub-fast-1');
      expect(liveModels1.data.budget.maxTotalTokens).toBe(320_000);

      // 4. PUT /system/model-configs/:id with blank apiKey preserves existing encrypted key & hot-reloads
      const putRes = await fetch(`${baseUrl}/system/model-configs/${id1}`, {
        method: 'PUT',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          name: '测试 OpenAI 兼容网关 A（已更新）',
          apiKey: '',
          reasoningModel: 'stub-reasoning-2',
        }),
      });
      expect(putRes.status).toBe(200);
      const putRawText = await putRes.text();
      expect(putRawText).not.toContain('apiKeyEncrypted');
      expect(putRawText).not.toContain(rawSecret);
      const putJson = JSON.parse(putRawText) as {
        success: boolean;
        data: {
          name: string;
          hasApiKey: boolean;
          apiKeyMasked: string;
          reasoningModel: string;
          isActive: boolean;
        };
      };
      expect(putJson.data.name).toBe('测试 OpenAI 兼容网关 A（已更新）');
      expect(putJson.data.hasApiKey).toBe(true);
      expect(putJson.data.apiKeyMasked).toBe('sk-****abcd');
      expect(putJson.data.reasoningModel).toBe('stub-reasoning-2');
      expect(putJson.data.isActive).toBe(true);

      const liveModelsAfterPut = (await (
        await fetch(`${baseUrl}/system/models`)
      ).json()) as {
        data: { tiers: Array<{ tier: string; model: string }> };
      };
      expect(
        liveModelsAfterPut.data.tiers.find((t) => t.tier === 'REASONING')?.model
      ).toBe('stub-reasoning-2');

      // 5. POST /system/model-configs/test using configId (decrypts stored key, sends custom header, persists status)
      const testRes = await fetch(`${baseUrl}/system/model-configs/test`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          configId: id1,
          tier: 'REASONING',
        }),
      });
      expect(testRes.status).toBe(201);
      const testJson = (await testRes.json()) as {
        success: boolean;
        data: {
          ok: boolean;
          statusCode: number;
          latencyMs: number;
          model: string;
          endpoint: string;
          replyPreview: string;
          message: string;
        };
      };
      expect(testJson.success).toBe(true);
      expect(testJson.data.ok).toBe(true);
      expect(testJson.data.statusCode).toBe(200);
      expect(testJson.data.latencyMs).toBeGreaterThanOrEqual(1);
      expect(testJson.data.replyPreview).toContain('OK');
      expect(/[\u4e00-\u9fa5]/.test(testJson.data.message)).toBe(true);
      expect(lastReceivedAuth).toBe(`Bearer ${rawSecret}`);
      expect(lastReceivedCustomHeader).toBe('header-verified');
      expect(lastReceivedModel).toBe('stub-reasoning-2');

      // Verify GET /system/model-configs reflects persisted test telemetry and never leaks apiKeyEncrypted
      const listAfterTestRes = await fetch(`${baseUrl}/system/model-configs`);
      const listAfterTestText = await listAfterTestRes.text();
      expect(listAfterTestText).not.toContain('apiKeyEncrypted');
      expect(listAfterTestText).not.toContain(rawSecret);
      const listAfterTestJson = JSON.parse(listAfterTestText) as {
        data: {
          activeConfigId: string | null;
          configs: Array<{
            id: string;
            lastTestStatus: string | null;
            lastTestLatencyMs: number | null;
            lastTestMessage: string | null;
          }>;
        };
      };
      expect(listAfterTestJson.data.activeConfigId).toBe(id1);
      const testedConfig = listAfterTestJson.data.configs.find((c) => c.id === id1);
      expect(testedConfig?.lastTestStatus).toBe('SUCCESS');
      expect(testedConfig?.lastTestLatencyMs).toBeGreaterThanOrEqual(1);
      expect(testedConfig?.lastTestMessage).toBeTruthy();

      // 6. Create config #2 (inactive) and atomically switch via POST /:id/activate
      const createRes2 = await fetch(`${baseUrl}/system/model-configs`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          name: '备用 Ollama 本地配置 B',
          providerKind: 'openai',
          baseUrl: stubBaseUrl,
          reasoningModel: 'qwen2.5:14b',
          economicalModel: 'qwen2.5:7b',
          visionModel: 'llama3.2-vision:11b',
          isActive: false,
        }),
      });
      expect(createRes2.status).toBe(201);
      const createJson2 = (await createRes2.json()) as {
        data: { id: string; isActive: boolean; hasApiKey: boolean };
      };
      const id2 = createJson2.data.id;
      createdIds.push(id2);
      expect(createJson2.data.isActive).toBe(false);
      expect(createJson2.data.hasApiKey).toBe(false);

      const activateRes2 = await fetch(
        `${baseUrl}/system/model-configs/${id2}/activate`,
        { method: 'POST' }
      );
      expect(activateRes2.status).toBe(201);
      const activateJson2 = (await activateRes2.json()) as {
        success: boolean;
        data: { id: string; isActive: boolean };
      };
      expect(activateJson2.success).toBe(true);
      expect(activateJson2.data.isActive).toBe(true);

      const liveModels2 = (await (await fetch(`${baseUrl}/system/models`)).json()) as {
        data: {
          mode: string;
          activeConfigName: string;
          tiers: Array<{ tier: string; model: string }>;
        };
      };
      expect(liveModels2.data.mode).toBe('remote');
      expect(liveModels2.data.activeConfigName).toBe('备用 Ollama 本地配置 B');
      expect(
        liveModels2.data.tiers.find((t) => t.tier === 'ECONOMICAL')?.model
      ).toBe('qwen2.5:7b');

      // 7. Verify OnModuleInit startup restoration survives simulated process restart
      defaultModelGateway.resetToLocalHeuristic();
      expect(defaultModelGateway.resolveProvider().kind).toBe('local-heuristic');
      const modelConfigSvc = app.get(ModelConfigService);
      await modelConfigSvc.onModuleInit();
      const restoredModels = (await (
        await fetch(`${baseUrl}/system/models`)
      ).json()) as {
        data: { mode: string; activeConfigName: string; activeRuntime: { configId?: string } };
      };
      expect(restoredModels.data.mode).toBe('remote');
      expect(restoredModels.data.activeConfigName).toBe('备用 Ollama 本地配置 B');
      expect(restoredModels.data.activeRuntime.configId).toBe(id2);

      // 8. POST /system/model-configs/deactivate-remote restores local-heuristic mode
      const deactivateRes = await fetch(
        `${baseUrl}/system/model-configs/deactivate-remote`,
        { method: 'POST' }
      );
      expect(deactivateRes.status).toBe(201);
      const deactivateJson = (await deactivateRes.json()) as {
        success: boolean;
        data: { mode: string; message: string };
      };
      expect(deactivateJson.success).toBe(true);
      expect(deactivateJson.data.mode).toBe('local-heuristic');
      expect(deactivateJson.data.message).toBe('已切换回本地确定性启发式引擎');

      const modelsAfterDeactivate = (await (
        await fetch(`${baseUrl}/system/models`)
      ).json()) as {
        data: {
          mode: string;
          activeModeLabel: string;
          activeConfigName: string | null;
        };
      };
      expect(modelsAfterDeactivate.data.mode).toBe('local-heuristic');
      expect(modelsAfterDeactivate.data.activeModeLabel).toBe(
        '本地确定性启发式引擎'
      );
      expect(modelsAfterDeactivate.data.activeConfigName).toBeNull();

      // 8. Re-activate id1 and DELETE it -> verifies deleting active config also resets gateway
      await fetch(`${baseUrl}/system/model-configs/${id1}/activate`, {
        method: 'POST',
      });
      const del1 = await fetch(`${baseUrl}/system/model-configs/${id1}`, {
        method: 'DELETE',
      });
      expect(del1.status).toBe(200);
      const del1Json = (await del1.json()) as {
        success: boolean;
        data: { deleted: boolean };
      };
      expect(del1Json.success).toBe(true);
      expect(del1Json.data.deleted).toBe(true);

      const modelsAfterDelete = (await (
        await fetch(`${baseUrl}/system/models`)
      ).json()) as {
        data: { mode: string };
      };
      expect(modelsAfterDelete.data.mode).toBe('local-heuristic');

      const del2 = await fetch(`${baseUrl}/system/model-configs/${id2}`, {
        method: 'DELETE',
      });
      expect(del2.status).toBe(200);
    } finally {
      if (createdIds.length > 0) {
        await prisma.modelProviderConfig.deleteMany({
          where: { id: { in: createdIds } },
        });
      }
      if (previouslyActiveIds.length > 0) {
        await prisma.modelProviderConfig.updateMany({
          where: { id: { in: previouslyActiveIds } },
          data: { isActive: true, enabled: true },
        });
        await app.get(ModelConfigService).onModuleInit();
      } else {
        defaultModelGateway.resetToLocalHeuristic();
      }
      await new Promise<void>((resolve) => stubServer.close(() => resolve()));
    }
  }, 30_000);

  it('createGatewayLlmClient shares defaultModelGateway singleton, accumulates live usage, and TestRun detail exposes llmUsage & llmInsights', async () => {
    const modelConfigSvc = app.get(ModelConfigService);
    const pipelineSvc = app.get(PipelineService);

    // 1. Verify ModelConfigService and PipelineService share the exact same singleton
    expect(modelConfigSvc.getModelGateway()).toBe(defaultModelGateway);
    expect(pipelineSvc.getModelGateway()).toBe(defaultModelGateway);

    // 2. Spin up a local stub OpenAI-compatible LLM returning DeepSeek-style <think> + JSON
    const stubServer: Server = createServer((req, res) => {
      if (req.method === 'POST' && req.url === '/v1/chat/completions') {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(
          JSON.stringify({
            id: 'chatcmpl-live-usage-01',
            model: 'deepseek-v4-pro',
            choices: [
              {
                index: 0,
                message: {
                  role: 'assistant',
                  content:
                    '<think>checking RBAC visibility</think>\n```json\n{"summary":"发现只读角色暴露写按钮","findings":[{"kind":"RBAC_VIOLATION","severity":"HIGH","title":"越权展示编辑按钮","evidence":"存在新增按钮","remediation":"按权限隐藏并做后端拦截","confidence":0.95}]}\n```',
                },
                finish_reason: 'stop',
              },
            ],
            usage: { prompt_tokens: 210, completion_tokens: 85, total_tokens: 295 },
          })
        );
        return;
      }
      res.writeHead(404);
      res.end();
    });

    await new Promise<void>((resolve) => stubServer.listen(0, '127.0.0.1', () => resolve()));
    const stubAddr = stubServer.address();
    const stubPort = typeof stubAddr === 'object' && stubAddr ? stubAddr.port : 0;

    const previouslyActiveRows = await prisma.modelProviderConfig.findMany({
      where: { isActive: true },
      select: { id: true },
    });
    const previouslyActiveIds = previouslyActiveRows.map((row) => row.id);
    let createdRunId = '';

    try {
      const beforeUsage = defaultModelGateway.getUsageSummary();
      defaultModelGateway.applyRuntimeConfig({
        name: 'Stub Live Usage Gateway',
        providerKind: 'openai',
        baseUrl: `http://127.0.0.1:${stubPort}/v1`,
        apiKey: 'sk-stub-usage-key',
        models: {
          REASONING: 'deepseek-v4-pro',
          ECONOMICAL: 'deepseek-v4-flash',
          VISION: 'deepseek-v4-pro',
        },
        maxTotalTokens: 200_000,
        fallbackToLocal: true,
      });

      const llmClient = createGatewayLlmClient(defaultModelGateway);
      expect(llmClient.isRemoteActive()).toBe(true);

      const completion = await llmClient.completeJson<{
        summary: string;
        findings: Array<{ kind: string; severity: string; title: string }>;
      }>({
        tier: 'REASONING',
        systemPrompt: 'Audit page strictly and return JSON.',
        userPrompt: 'Role EXEC_LEADER visiting /report',
        taskHint: 'explore-semantic-audit',
      });

      expect(completion.fallbackUsed).toBe(false);
      expect(completion.provider).toBe('openai');
      expect(completion.model).toBe('deepseek-v4-pro');
      expect(completion.usage.totalTokens).toBe(295);
      expect(completion.data.findings).toHaveLength(1);
      expect(completion.data.findings[0].kind).toBe('RBAC_VIOLATION');

      // Verify defaultModelGateway.getUsageSummary() incremented live
      const afterUsage = defaultModelGateway.getUsageSummary();
      expect(afterUsage.totalRequests).toBe(beforeUsage.totalRequests + 1);
      expect(afterUsage.promptTokens).toBe(beforeUsage.promptTokens + 210);
      expect(afterUsage.completionTokens).toBe(beforeUsage.completionTokens + 85);
      expect(afterUsage.totalTokens).toBe(beforeUsage.totalTokens + 295);
      expect(afterUsage.byProvider.openai.totalTokens).toBe(
        beforeUsage.byProvider.openai.totalTokens + 295
      );

      // Verify GET /api/v1/system/models immediately reflects accumulated live tokens
      const modelsRes = await fetch(`${baseUrl}/system/models`);
      expect(modelsRes.status).toBe(200);
      const modelsJson = (await modelsRes.json()) as {
        data: {
          budget: { totalRequests: number; usedTokens: number };
          providers: Array<{ kind: string; usage?: { totalTokens: number } }>;
        };
      };
      expect(modelsJson.data.budget.usedTokens).toBeGreaterThanOrEqual(295);
      expect(modelsJson.data.budget.totalRequests).toBeGreaterThanOrEqual(1);
      const openaiProv = modelsJson.data.providers.find((p) => p.kind === 'openai');
      expect(openaiProv?.usage?.totalTokens ?? 0).toBeGreaterThanOrEqual(295);

      // 3. Persist an EXPLORATORY TestRun with llmUsage + llmInsights and verify GET /test-runs/:runId
      expect(createdProjectId).toBeTruthy();
      const seededRun = await prisma.testRun.create({
        data: {
          projectId: createdProjectId,
          mode: 'EXPLORATORY',
          status: 'FAILED',
          triggeredBy: 'platform-api-test',
          summaryJson: {
            mode: 'EXPLORATORY',
            stepsExecuted: 4,
            uniqueStatesDiscovered: 3,
            transitionsExplored: 2,
            anomaliesDetected: 1,
            defectsCreatedCount: 1,
            states: [{ id: 's1', route: '/report', actorRole: 'EXEC_LEADER' }],
            transitions: [],
            anomalies: [
              {
                kind: 'RBAC_VIOLATION',
                severity: 'HIGH',
                route: '/report',
                actorRole: 'EXEC_LEADER',
                title: '越权展示编辑按钮',
                message: '只读角色页面存在新增按钮',
              },
            ],
            llmUsage: {
              enabled: true,
              calls: 1,
              remoteCalls: 1,
              fallbackCalls: 0,
              promptTokens: 210,
              completionTokens: 85,
              totalTokens: 295,
              estimatedCostUsd: 0.0005,
              byModel: { 'deepseek-v4-pro': { calls: 1, totalTokens: 295 } },
              byTier: { REASONING: { calls: 1, totalTokens: 295 } },
            },
            llmInsights: [
              {
                step: 1,
                kind: 'SEMANTIC_AUDIT',
                route: '/report',
                actorRole: 'EXEC_LEADER',
                model: 'deepseek-v4-pro',
                provider: 'openai',
                fallbackUsed: false,
                latencyMs: 120,
                promptTokens: 210,
                completionTokens: 85,
                totalTokens: 295,
                summary: '发现只读角色暴露写按钮',
                findingsCount: 1,
              },
            ],
          } as Prisma.InputJsonValue,
          startedAt: new Date(),
          finishedAt: new Date(),
        },
      });
      createdRunId = seededRun.id;

      const detailRes = await fetch(`${baseUrl}/test-runs/${createdRunId}`);
      expect(detailRes.status).toBe(200);
      const detailJson = (await detailRes.json()) as {
        success: boolean;
        data: {
          llmUsage?: { remoteCalls: number; totalTokens: number };
          llmInsights?: Array<{ kind: string; model: string; findingsCount: number }>;
          explorationGraph?: { states: unknown[]; anomalies: unknown[] };
        };
      };
      expect(detailJson.success).toBe(true);
      expect(detailJson.data.llmUsage?.remoteCalls).toBe(1);
      expect(detailJson.data.llmUsage?.totalTokens).toBe(295);
      expect(detailJson.data.llmInsights).toHaveLength(1);
      expect(detailJson.data.llmInsights?.[0].model).toBe('deepseek-v4-pro');
      expect(detailJson.data.explorationGraph?.anomalies).toHaveLength(1);
    } finally {
      if (createdRunId) {
        await prisma.testRun.deleteMany({ where: { id: createdRunId } });
      }
      if (previouslyActiveIds.length > 0) {
        await prisma.modelProviderConfig.updateMany({
          where: { id: { in: previouslyActiveIds } },
          data: { isActive: true, enabled: true },
        });
        await modelConfigSvc.onModuleInit();
      } else {
        defaultModelGateway.resetToLocalHeuristic();
      }
      await new Promise<void>((resolve) => stubServer.close(() => resolve()));
    }
  }, 30_000);
});
