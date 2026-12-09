import { createServer } from 'node:http';
import { describe, expect, it } from 'vitest';
import { createModelGateway } from '@aqa/model-gateway';
import { parseTargetProfile } from '@aqa/shared-types';
import {
  AQA_TEMPORAL_MANIFEST,
  AQA_WORKFLOW_TASK_QUEUE,
  DEFAULT_TEMPORAL_RETRY_POLICY,
  buildExplorationAnomalyDefectInput,
  buildRoleExpectations,
  computeExplorationMaxLlmCalls,
  computeIdempotencyKey,
  createGatewayLlmClient,
  extractFlexibleJsonObject,
  mergeActiveRegressionCases,
  withRetry,
} from './index';

describe('@aqa/workflow-worker', () => {
  it('defines Temporal manifest and deterministic idempotency keys', () => {
    expect(AQA_TEMPORAL_MANIFEST.taskQueue).toBe(AQA_WORKFLOW_TASK_QUEUE);
    const k1 = computeIdempotencyKey('aqaTestSuiteWorkflow', 'proj_1', { mode: 'FULL' });
    const k2 = computeIdempotencyKey('aqaTestSuiteWorkflow', 'proj_1', { mode: 'FULL' });
    const k3 = computeIdempotencyKey('aqaTestSuiteWorkflow', 'proj_1', { mode: 'EXPLORATORY' });
    expect(k1).toBe(k2);
    expect(k1).not.toBe(k3);
  });

  it('retries transient errors and immediately aborts non-retryable safety errors', async () => {
    let attempts = 0;
    const res = await withRetry(
      'transient-op',
      async (attempt) => {
        attempts = attempt;
        if (attempt < 2) throw new Error('ECONNRESET');
        return 'ok';
      },
      { ...DEFAULT_TEMPORAL_RETRY_POLICY, initialIntervalMs: 5, maximumIntervalMs: 10 }
    );
    expect(res).toBe('ok');
    expect(attempts).toBe(2);

    let safetyAttempts = 0;
    await expect(
      withRetry(
        'safety-op',
        async (attempt) => {
          safetyAttempts = attempt;
          const err = new Error('Tampered hash');
          err.name = 'FrozenExpectationViolationError';
          throw err;
        },
        { ...DEFAULT_TEMPORAL_RETRY_POLICY, initialIntervalMs: 5 }
      )
    ).rejects.toThrow('Tampered hash');
    expect(safetyAttempts).toBe(1);
  });

  it('always retains active isRegression cases in FULL and CHANGE_IMPACT suites even under maxCases cap', () => {
    const generalCases = [
      { id: 'gen-1', isRegression: false },
      { id: 'gen-2', isRegression: false },
      { id: 'reg-1', isRegression: true },
      { id: 'gen-3', isRegression: false },
    ];
    const regressionCases = [
      { id: 'reg-1', isRegression: true },
      { id: 'reg-2', isRegression: true },
      { id: 'reg-3', isRegression: true },
    ];

    const fullMerged = mergeActiveRegressionCases(generalCases, regressionCases, 'FULL', 2);
    expect(fullMerged.map((c) => c.id)).toEqual(['reg-1', 'reg-2', 'reg-3']);

    const diffMerged = mergeActiveRegressionCases(generalCases, regressionCases, 'CHANGE_IMPACT', 4);
    expect(diffMerged.map((c) => c.id)).toEqual(['reg-1', 'reg-2', 'reg-3', 'gen-1']);

    const smokeMerged = mergeActiveRegressionCases(generalCases, regressionCases, 'SMOKE', 2);
    expect(smokeMerged.map((c) => c.id)).toEqual(['gen-1', 'gen-2']);
  });

  it('createGatewayLlmClient strips reasoning tags, extracts flexible JSON, and accumulates gateway usage', async () => {
    // Verify standalone flexible JSON extraction handles <think> blocks and trailing commas
    const thinkParsed = extractFlexibleJsonObject(
      '<think>analyzing permissions...</think>\n```json\n{"findings": [{"kind": "RBAC_VIOLATION",}], "summary": "ok"}\n```'
    );
    expect(thinkParsed.ok).toBe(true);
    expect(thinkParsed.value.summary).toBe('ok');

    // Spin up a local stub OpenAI-compatible server mimicking DeepSeek reasoning output
    const server = createServer((req, res) => {
      if (req.method === 'POST' && req.url === '/v1/chat/completions') {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(
          JSON.stringify({
            id: 'chatcmpl-worker-stub',
            model: 'deepseek-v4-pro',
            choices: [
              {
                index: 0,
                message: {
                  role: 'assistant',
                  content:
                    '<think>checking page roles</think>\n{"selectedIndices":[0,2],"reason":"优先检查高风险页面"}',
                },
                finish_reason: 'stop',
              },
            ],
            usage: { prompt_tokens: 120, completion_tokens: 45, total_tokens: 165 },
          })
        );
        return;
      }
      res.writeHead(404);
      res.end();
    });

    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()));
    const addr = server.address();
    const port = typeof addr === 'object' && addr ? addr.port : 0;

    try {
      const gateway = createModelGateway({ fallbackToLocal: true });
      gateway.applyRuntimeConfig({
        name: 'Stub DeepSeek',
        providerKind: 'openai',
        baseUrl: `http://127.0.0.1:${port}/v1`,
        apiKey: 'sk-test-worker',
        models: {
          REASONING: 'deepseek-v4-pro',
          ECONOMICAL: 'deepseek-v4-flash',
          VISION: 'deepseek-v4-pro',
        },
        maxTotalTokens: 100_000,
        fallbackToLocal: true,
      });

      const client = createGatewayLlmClient(gateway);
      expect(client.isRemoteActive()).toBe(true);

      const res = await client.completeJson<{ selectedIndices: number[]; reason: string }>({
        tier: 'ECONOMICAL',
        systemPrompt: 'Return JSON only.',
        userPrompt: 'Select candidates.',
        taskHint: 'explore-next-action',
      });

      expect(res.fallbackUsed).toBe(false);
      expect(res.provider).toBe('openai');
      expect(res.data.selectedIndices).toEqual([0, 2]);
      expect(res.usage.totalTokens).toBe(165);

      const summary = gateway.getUsageSummary();
      expect(summary.totalRequests).toBe(1);
      expect(summary.promptTokens).toBe(120);
      expect(summary.completionTokens).toBe(45);
      expect(summary.totalTokens).toBe(165);
      expect(summary.byProvider.openai.totalTokens).toBe(165);
      expect(summary.byTier.ECONOMICAL.totalTokens).toBe(165);
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });

  it('derives profile-driven roleExpectations, bounded maxLlmCalls, and Defect Center repro DSL', () => {
    const profile = parseTargetProfile({
      version: '1.0',
      project: { name: 'Generic SaaS', slug: 'generic-saas' },
      endpoints: [{ id: 'web', name: 'Web', kind: 'web', baseUrl: 'http://127.0.0.1:5174' }],
      actors: [
        {
          id: 'readonly_exec',
          name: 'Viewer Leader',
          role: 'VIEWER_ROLE',
          tenantId: 't1',
          permissions: ['biz:read', 'biz:rate:view_raw'],
          credentials: { deptId: 'd1', canViewRawRate: '1' },
          authStrategy: { type: 'none' },
        },
        {
          id: 'editor_pm',
          name: 'Project Operator',
          role: 'OPERATOR_ROLE',
          tenantId: 't1',
          permissions: ['biz:read', 'biz:write'],
          credentials: { deptId: 'd2', canViewRawRate: '0' },
          authStrategy: { type: 'none' },
        },
        {
          id: 'admin_user',
          name: 'Sys Admin',
          role: 'ADMIN_ROLE',
          tenantId: 't1',
          permissions: ['system:user:write', 'system:role:write'],
          credentials: { canViewRawRate: '0' },
          authStrategy: { type: 'none' },
        },
      ],
    });

    const roleExpectations = buildRoleExpectations(profile, [
      {
        name: 'Deny Admin Billing',
        role: 'ADMIN_ROLE',
        resource: '/billing',
        actionsJson: ['READ'],
        effect: 'DENY',
      },
    ]);

    // Verify zero-hardcoding role constraints derived purely from permission set differences
    expect(roleExpectations.VIEWER_ROLE).toContain('只读角色');
    expect(roleExpectations.VIEWER_ROLE).toContain('无系统管理权限');
    expect(roleExpectations.OPERATOR_ROLE).toContain('canViewRawRate=0');
    expect(roleExpectations.ADMIN_ROLE).toContain('仅拥有系统管理类权限');
    expect(roleExpectations.ADMIN_ROLE).toContain('/billing(READ)');

    // Verify bounded maxLlmCalls scales within [6, 16] and token ceiling
    expect(computeExplorationMaxLlmCalls(18, 100_000)).toBe(9);
    expect(computeExplorationMaxLlmCalls(40, 100_000)).toBe(16);
    expect(computeExplorationMaxLlmCalls(18, 10_000)).toBe(4);

    // Verify RBAC anomaly maps to SECURITY_PERMISSION with minimal Playwright repro DSL
    const llmClient = createGatewayLlmClient(createModelGateway({ defaultProvider: 'local-heuristic' }));
    const defectInput = buildExplorationAnomalyDefectInput({
      projectId: 'proj_1',
      testRunId: 'run_1',
      anomaly: {
        kind: 'RBAC_VIOLATION',
        severity: 'CRITICAL',
        route: '/administration/users',
        url: 'http://127.0.0.1:5174/#/administration/users',
        message: 'OPERATOR_ROLE unexpectedly sees user admin menu',
        actorRole: 'OPERATOR_ROLE',
        title: '越权暴露系统用户管理菜单',
        screenshotPath: '/tmp/rbac-shot.png',
        evidenceId: 'ev_123',
      },
      targetProfile: profile,
      roleExpectations,
      llmClient,
    });

    expect(defectInput.category).toBe('SECURITY_PERMISSION');
    expect(defectInput.oracleLayer).toBe('UI');
    expect(defectInput.affectedActors).toEqual(['OPERATOR_ROLE']);
    expect(defectInput.evidenceUris).toEqual([
      '/tmp/rbac-shot.png',
      '/api/v1/evidences/ev_123/file',
    ]);
    expect(defectInput.failingDsl.steps.some((s) => s.action === 'browser.goto')).toBe(true);
  });
});
