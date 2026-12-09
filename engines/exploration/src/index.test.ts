import { createServer, type Server } from 'node:http';
import { describe, expect, it, vi } from 'vitest';
import type { PrismaClient } from '@aqa/database';
import {
  AutonomousExplorationEngine,
  buildExplorationTransition,
  computeStateFingerprint,
  filterSafeInteractiveControls,
  filterSafeSeedRoutes,
  isDestructiveControl,
  normalizeRouteForFingerprint,
  scoreExplorationAction,
  type ExplorationEvent,
  type ExplorationLlmClient,
} from './index';

describe('@aqa/engine-exploration', () => {
  it('deduplicates equivalent UI states regardless of dynamic UUIDs, timestamps, and numeric IDs', () => {
    const stateA = computeStateFingerprint({
      route:
        'http://127.0.0.1:5174/orders/12345/detail?tab=summary&t=1730000001&requestId=550e8400-e29b-41d4-a716-446655440000',
      actorRole: 'FINANCE_ADMIN',
      controls: [
        { tag: 'button', label: 'Export 2026-04-01' },
        { tag: 'a', label: 'Order #998811' },
      ],
      modals: [],
      keyDataShape: {
        tableHeaders: ['Department', 'Revenue', 'Cost'],
        rowBucket: 'list',
      },
    });

    const stateB = computeStateFingerprint({
      route:
        'http://127.0.0.1:5174/orders/67890/detail?t=1739999999&tab=summary&requestId=11111111-2222-4333-8444-555555555555',
      actorRole: 'finance_admin',
      controls: [
        { tag: 'a', label: 'Order #123456' },
        { tag: 'button', label: 'Export 2026-12-09' },
      ],
      modals: [],
      keyDataShape: {
        tableHeaders: ['Cost', 'Department', 'Revenue'],
        rowBucket: 'list',
      },
    });

    expect(stateA.canonicalRoute).toBe(stateB.canonicalRoute);
    expect(stateA.fingerprint).toBe(stateB.fingerprint);

    // Different actor role or open modal MUST produce a distinct fingerprint
    const stateDifferentModal = computeStateFingerprint({
      route: 'http://127.0.0.1:5174/orders/12345/detail?tab=summary',
      actorRole: 'FINANCE_ADMIN',
      controls: [
        { tag: 'button', label: 'Export 2026-04-01' },
        { tag: 'a', label: 'Order #998811' },
      ],
      modals: ['Confirm Approval'],
      keyDataShape: {
        tableHeaders: ['Department', 'Revenue', 'Cost'],
        rowBucket: 'list',
      },
    });

    expect(stateDifferentModal.fingerprint).not.toBe(stateA.fingerprint);
    expect(normalizeRouteForFingerprint('/users/42?ts=1234&view=all')).toBe(
      '/users/:id?view=all'
    );
  });

  it('computes exact exploration value score using the canonical weighted formula', () => {
    const score = scoreExplorationAction({
      novelty: 0.9,
      businessRisk: 0.8,
      ruleCoverage: 0.7,
      diffRelevance: 0.6,
      defectRelevance: 0.5,
      repeatPenalty: 0.1,
      costPenalty: 0.05,
    });

    const expected =
      0.3 * 0.9 +
      0.25 * 0.8 +
      0.2 * 0.7 +
      0.15 * 0.6 +
      0.1 * 0.5 -
      0.1 -
      0.05;
    expect(score).toBeCloseTo(expected, 4);
  });

  it('strictly skips destructive/mutating controls while retaining safe Element-Plus & Vant SPA navigation controls', () => {
    // Verify Chinese + English destructive/mutating guards
    for (const label of [
      '删除项目',
      '停用账号',
      '退出登录',
      '保存设置',
      '提交审批',
      '新增合同',
      '导出 Excel',
      'Delete Role',
      'Logout',
      'Reset Password',
      'Save Changes',
      'Submit Form',
    ]) {
      expect(isDestructiveControl(label)).toBe(true);
    }

    const originHosts = new Set(['127.0.0.1']);
    const safeControls = filterSafeInteractiveControls(
      [
        {
          tag: 'li',
          label: '经营总览',
          selector: '.el-menu-item:has-text("经营总览")',
          controlType: 'el-menu-item',
          className: 'el-menu-item',
        },
        {
          tag: 'div',
          role: 'tab',
          label: 'KPI 考核',
          selector: '.el-tabs__item:has-text("KPI 考核")',
          controlType: 'el-tabs__item',
          className: 'el-tabs__item',
        },
        {
          tag: 'div',
          label: '台账与填报',
          selector: '.van-tabbar-item:has-text("台账与填报")',
          controlType: 'van-tabbar-item',
          className: 'van-tabbar-item',
        },
        {
          tag: 'button',
          label: '删除记录',
          selector: 'button:has-text("删除记录")',
        },
        {
          tag: 'button',
          label: '退出登录',
          selector: 'button:has-text("退出登录")',
        },
        {
          tag: 'a',
          label: 'External Evil Link',
          selector: 'a[href="https://evil.example.com/"]',
          href: 'https://evil.example.com/',
        },
        {
          tag: 'a',
          label: '项目台账',
          selector: 'a[href="http://127.0.0.1:5174/#/projectpilot/portfolio/projects"]',
          href: 'http://127.0.0.1:5174/#/projectpilot/portfolio/projects',
        },
      ],
      { originHosts }
    );

    expect(safeControls.map((c) => c.label)).toEqual([
      '经营总览',
      'KPI 考核',
      '台账与填报',
      '项目台账',
    ]);
  });

  it('filterSafeSeedRoutes retains navigable SPA routes and excludes login, 404, and parameterized routes', () => {
    const safeRoutes = filterSafeSeedRoutes([
      '/login-sms',
      '/login',
      '/404',
      '/projectpilot/report',
      '/#/projectpilot/portfolio/projects',
      '/projectpilot/projects/:id',
      '/projectpilot/items/{itemId}',
      '/projectpilot/personnel',
      '/projectpilot/report', // duplicate
    ]);

    expect(safeRoutes).toEqual([
      '/projectpilot/report',
      '/projectpilot/portfolio/projects',
      '/projectpilot/personnel',
    ]);

    // PC Web endpoints must filter out H5-only routes unless explicitly retained.
    const pcFiltered = filterSafeSeedRoutes(
      [
        '/projectpilot/report',
        '/ledger/detail',
        '/mine',
        '/overview',
        '/push/alerts',
        '/ai-entry',
        '/projectpilot/administration/roles',
      ],
      { baseUrl: 'http://127.0.0.1:5174/#/projectpilot/report' }
    );
    expect(pcFiltered).toEqual([
      '/projectpilot/report',
      '/projectpilot/administration/roles',
    ]);

    // H5 endpoints and explicit `includeH5Routes: true` keep H5 mobile routes intact.
    const h5Kept = filterSafeSeedRoutes(['/ledger', '/mine', '/overview'], {
      baseUrl: 'http://127.0.0.1:5175/#/overview',
    });
    expect(h5Kept).toEqual(['/ledger', '/mine', '/overview']);

    const explicitKept = filterSafeSeedRoutes(['/ledger', '/projectpilot/report'], {
      baseUrl: 'http://127.0.0.1:5174/#/projectpilot/report',
      includeH5Routes: true,
    });
    expect(explicitKept).toEqual(['/ledger', '/projectpilot/report']);
  });

  it('records connected navigate and click transition edges and populates seedRoutesUsed during live SPA exploration', async () => {
    // Unit-level transition builder check
    const navEdge = buildExplorationTransition({
      fromFingerprint: 'fp_root',
      toFingerprint: 'fp_projects',
      action: 'navigate',
      targetLabel: 'route:/projectpilot/portfolio/projects',
      destinationRoute: '/#/projectpilot/portfolio/projects',
      persona: 'FIRST_TIME_USER',
      score: 0.85,
    });
    expect(navEdge).toMatchObject({
      fromFingerprint: 'fp_root',
      toFingerprint: 'fp_projects',
      action: 'navigate',
      targetLabel: 'route:/projectpilot/portfolio/projects',
      actionLabel: 'route:/projectpilot/portfolio/projects',
      selector: 'route:/#/projectpilot/portfolio/projects',
      success: true,
    });

    // Spin up a local hash-SPA fixture with Element-Plus menu/tab controls and a destructive button
    let destructiveClicked = false;
    const html = `<!doctype html>
      <html>
        <head><title>FinOps SPA Fixture</title></head>
        <body>
          <nav class="el-menu">
            <li class="el-menu-item" onclick="location.hash='#/projectpilot/report'">经营总览</li>
            <li class="el-menu-item" onclick="location.hash='#/projectpilot/portfolio/projects'">经营项目</li>
            <li class="el-menu-item" onclick="location.hash='#/projectpilot/personnel'">人员台账</li>
          </nav>
          <button onclick="fetch('/danger')">删除全部数据</button>
          <main id="app"></main>
          <script>
            function render() {
              const h = location.hash || '#/projectpilot/report';
              const titles = {
                '#/projectpilot/report': ['经营总览', ['指标', '实际值']],
                '#/projectpilot/portfolio/projects': ['经营项目', ['项目名称', '收入', '成本']],
                '#/projectpilot/personnel': ['人员台账', ['姓名', '部门', '角色']],
                '#/projectpilot/cost-disputes': ['费用异议', ['异议单号', '状态']],
              };
              const entry = titles[h] || ['默认视图', ['列1']];
              document.title = entry[0];
              const ths = entry[1].map((t) => '<th>' + t + '</th>').join('');
              document.getElementById('app').innerHTML =
                '<h1>' + entry[0] + '</h1>' +
                '<div class="el-tabs__item" role="tab" onclick="document.getElementById(\\'tab-state\\').innerText=\\'KPI详情\\'">KPI 考核</div>' +
                '<div id="tab-state">默认标签</div>' +
                '<table><thead><tr>' + ths + '</tr></thead><tbody><tr><td>row1</td></tr></tbody></table>';
            }
            window.addEventListener('hashchange', render);
            render();
          </script>
        </body>
      </html>`;

    const server: Server = createServer((req, res) => {
      if (req.url === '/danger') {
        destructiveClicked = true;
      }
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end(html);
    });

    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const addr = server.address();
    const port = typeof addr === 'object' && addr ? addr.port : 0;

    const mockPrisma = {
      knowledgeNode: {
        findMany: vi.fn(async () => [
          { key: '/projectpilot/portfolio/projects', propertiesJson: { path: '/projectpilot/portfolio/projects' } },
          { key: '/projectpilot/personnel', propertiesJson: { path: '/projectpilot/personnel' } },
          { key: '/projectpilot/cost-disputes', propertiesJson: { path: '/projectpilot/cost-disputes' } },
          { key: '/login-sms', propertiesJson: { path: '/login-sms' } },
        ]),
      },
    } as unknown as PrismaClient;

    try {
      const engine = new AutonomousExplorationEngine({ prismaClient: mockPrisma });
      // Pass an empty array like CLI/platform-api do when their own helper returns []
      const callerSeedRoutes: string[] = [];
      const summary = await engine.explore({
        projectId: 'proj_explore_test',
        entryUrls: [`http://127.0.0.1:${port}/#/projectpilot/report`],
        seedRoutes: callerSeedRoutes,
        personas: ['FIRST_TIME_USER'],
        strategy: 'COVERAGE_GUIDED',
        maxSteps: 6,
        maxDurationMs: 25_000,
        headless: true,
      });

      expect(destructiveClicked).toBe(false);
      expect(summary.seedRoutesUsed).toEqual([
        '/projectpilot/portfolio/projects',
        '/projectpilot/personnel',
        '/projectpilot/cost-disputes',
      ]);
      // Caller's empty seedRoutes array is also backfilled accurately
      expect(callerSeedRoutes).toEqual(summary.seedRoutesUsed);
      expect(summary.uniqueStatesDiscovered).toBeGreaterThanOrEqual(3);
      expect(summary.transitionsExplored).toBeGreaterThanOrEqual(2);
      expect(summary.transitions.length).toBe(summary.transitionsExplored);

      const stateIds = new Set(summary.states.map((s) => s.fingerprint));
      for (const edge of summary.transitions) {
        expect(stateIds.has(edge.fromFingerprint)).toBe(true);
        expect(stateIds.has(edge.toFingerprint)).toBe(true);
        expect(edge.fromFingerprint).not.toBe(edge.toFingerprint);
        expect(['navigate', 'click']).toContain(edge.action);
        expect(edge.targetLabel.length).toBeGreaterThan(0);
        expect(edge.actionLabel).toBe(edge.targetLabel);
        expect(edge.success).toBe(true);
      }
      // Verify interactive clicks were executed alongside route navigations
      expect(summary.transitions.some((t) => t.action === 'click')).toBe(true);
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  }, 30_000);

  it('invokes injected ECONOMICAL & REASONING llmClient, accumulates llmUsage/llmInsights, and records LLM RBAC_VIOLATION + ROUTE_NOT_FOUND + HTTP_4XX anomalies', async () => {
    // Local hash-SPA fixture exposing an unauthorized admin menu item, a 404 route, and a 404 API call.
    const html = `<!doctype html>
      <html>
        <head><title>FinOps RBAC Audit Fixture</title></head>
        <body>
          <nav class="el-menu">
            <li class="el-menu-item" onclick="location.hash='#/projectpilot/report'">经营总览</li>
            <li class="el-menu-item" onclick="location.hash='#/projectpilot/administration/roles'">系统管理</li>
            <li class="el-menu-item" onclick="location.hash='#/projectpilot/personnel'">人员台账</li>
            <li class="el-menu-item" onclick="location.hash='#/projectpilot/missing-page'">失效菜单</li>
          </nav>
          <main id="app"></main>
          <script>
            function render() {
              const h = location.hash || '#/projectpilot/report';
              const app = document.getElementById('app');
              if (h === '#/projectpilot/missing-page') {
                document.title = '404 Not Found';
                app.innerHTML = '<h1>404 页面不存在</h1><p>未找到目标页面</p>';
                fetch('/company-api/v1/non-existent-endpoint');
                return;
              }
              if (h === '#/projectpilot/administration/roles') {
                document.title = '系统管理 - 角色权限';
                app.innerHTML = '<h1>系统角色管理</h1><button>新增角色</button><p>系统管理员配置面板</p>';
                return;
              }
              document.title = '经营总览';
              app.innerHTML = '<h1>经营总览</h1><button>查看详情</button><button>提交月度填报</button><p>只读领导概览页</p>';
            }
            window.addEventListener('hashchange', render);
            render();
          </script>
        </body>
      </html>`;

    const server: Server = createServer((req, res) => {
      if (req.url?.startsWith('/company-api/')) {
        res.writeHead(404, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ code: 404, message: 'API route not found' }));
        return;
      }
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end(html);
    });

    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const addr = server.address();
    const port = typeof addr === 'object' && addr ? addr.port : 0;

    // Mock DI LLM client simulating DeepSeek Flash (ECONOMICAL) & Pro (REASONING).
    const planningCalls: Array<{ tier: string; taskHint: string; userPrompt: string }> = [];
    const auditCalls: Array<{ tier: string; taskHint: string; userPrompt: string }> = [];
    const mockLlmClient: ExplorationLlmClient = {
      isRemoteActive: () => true,
      completeJson: vi.fn(async (req) => {
        if (req.taskHint === 'explore-next-action') {
          planningCalls.push({
            tier: req.tier,
            taskHint: req.taskHint,
            userPrompt: req.userPrompt,
          });
          // Locate the lower-scoring 404 route in candidates so the +0.35 LLM boost is proven to steer navigation.
          const parsedPrompt = JSON.parse(req.userPrompt) as {
            candidates?: Array<{ index: number; label?: string; target?: string }>;
          };
          const missingIdx =
            parsedPrompt.candidates?.find(
              (c) =>
                (c.label ?? '').includes('失效菜单') ||
                (c.target ?? '').includes('missing-page')
            )?.index ?? 0;
          return {
            data: {
              selectedIndices: [missingIdx],
              reason: '优先验证失效菜单入口与潜在 404/接口异常路径',
            } as unknown as Record<string, unknown>,
            model: 'deepseek-v4-flash',
            provider: 'openai',
            tier: 'ECONOMICAL',
            fallbackUsed: false,
            latencyMs: 120,
            usage: {
              promptTokens: 200,
              completionTokens: 45,
              totalTokens: 245,
              estimatedCostUsd: 0.00012,
            },
          };
        }

        auditCalls.push({
          tier: req.tier,
          taskHint: req.taskHint,
          userPrompt: req.userPrompt,
        });
        const isReportPage = req.userPrompt.includes('/projectpilot/report');
        return {
          data: {
            summary: isReportPage
              ? '只读角色页面暴露系统管理菜单与月度填报提交按钮，存在明显 RBAC 越权'
              : '完成页面语义审计',
            findings: isReportPage
              ? [
                  {
                    kind: 'RBAC_VIOLATION',
                    severity: 'CRITICAL',
                    title: '只读领导角色可见系统管理菜单与填报提交操作',
                    evidence: 'visibleMenuItems 包含「系统管理」，interactiveButtons 包含「提交月度填报」',
                    remediation: '在前端菜单权限过滤与后端接口鉴权中屏蔽 EXEC_LEADER 的写操作与管理菜单',
                    ruleCode: 'BR_RBAC_001',
                    confidence: 0.94,
                  },
                  {
                    // Speculative low-confidence finding (< 0.7) MUST be filtered out cleanly.
                    kind: 'LLM_SEMANTIC_DEFECT',
                    severity: 'MEDIUM',
                    title: '低置信度猜测项',
                    evidence: '不足以证实',
                    remediation: '无需处理',
                    confidence: 0.45,
                  },
                ]
              : [],
          } as unknown as Record<string, unknown>,
          model: 'deepseek-v4-pro',
          provider: 'openai',
          tier: 'REASONING',
          fallbackUsed: false,
          latencyMs: 420,
          usage: {
            promptTokens: 520,
            completionTokens: 130,
            totalTokens: 650,
            estimatedCostUsd: 0.0011,
          },
        };
      }) as ExplorationLlmClient['completeJson'],
    };

    const events: ExplorationEvent[] = [];
    const mockPrisma = {
      knowledgeNode: { findMany: vi.fn(async () => []) },
    } as unknown as PrismaClient;

    try {
      const engine = new AutonomousExplorationEngine({ prismaClient: mockPrisma });
      const summary = await engine.explore({
        projectId: 'proj_llm_explore',
        entryUrls: [`http://127.0.0.1:${port}/#/projectpilot/report`],
        seedRoutes: [
          '/projectpilot/administration/roles',
          '/projectpilot/missing-page',
          '/ledger/should-be-filtered',
        ],
        personas: ['FIRST_TIME_USER'],
        actorRole: 'EXEC_LEADER',
        strategy: 'RISK_GUIDED',
        maxSteps: 4,
        maxDurationMs: 25_000,
        headless: true,
        llmClient: mockLlmClient,
        maxLlmCalls: 8,
        roleExpectations: {
          EXEC_LEADER: '只读领导角色，严禁访问月度填报写操作与系统管理菜单',
        },
        businessRulesContext: [
          {
            code: 'BR_RBAC_001',
            name: '只读领导权限边界',
            description: 'EXEC_LEADER 不得看到系统管理菜单或执行月度填报写入操作',
            trustLevel: 'CONFIRMED',
          },
        ],
        onEvent: (ev) => {
          events.push(ev);
        },
      });

      // H5 route was filtered out on PC Web endpoint.
      expect(summary.seedRoutesUsed).toEqual([
        '/projectpilot/administration/roles',
        '/projectpilot/missing-page',
      ]);

      // Both ECONOMICAL planning and REASONING semantic auditing ran cleanly.
      expect(planningCalls.length).toBeGreaterThanOrEqual(1);
      expect(planningCalls[0].tier).toBe('ECONOMICAL');
      expect(auditCalls.length).toBeGreaterThanOrEqual(1);
      expect(auditCalls[0].tier).toBe('REASONING');
      expect(auditCalls[0].userPrompt).toContain('BR_RBAC_001');
      expect(auditCalls[0].userPrompt).toContain('系统管理');

      // Token usage & per-model / per-tier telemetry accumulated accurately.
      expect(summary.llmUsage.enabled).toBe(true);
      expect(summary.llmUsage.calls).toBe(planningCalls.length + auditCalls.length);
      expect(summary.llmUsage.remoteCalls).toBe(summary.llmUsage.calls);
      expect(summary.llmUsage.fallbackCalls).toBe(0);
      expect(summary.llmUsage.totalTokens).toBe(
        planningCalls.length * 245 + auditCalls.length * 650
      );
      expect(summary.llmUsage.byModel['deepseek-v4-flash']?.calls).toBe(planningCalls.length);
      expect(summary.llmUsage.byModel['deepseek-v4-pro']?.calls).toBe(auditCalls.length);
      expect(summary.llmUsage.byTier.ECONOMICAL?.calls).toBe(planningCalls.length);
      expect(summary.llmUsage.byTier.REASONING?.calls).toBe(auditCalls.length);

      // Insights & streaming telemetry events were populated cleanly.
      expect(summary.llmInsights.some((i) => i.kind === 'PLANNING')).toBe(true);
      expect(summary.llmInsights.some((i) => i.kind === 'SEMANTIC_AUDIT')).toBe(true);
      expect(events.some((e) => e.eventType === 'LLM_DECISION')).toBe(true);
      expect(events.some((e) => e.eventType === 'LLM_SEMANTIC_AUDIT')).toBe(true);

      // High-confidence RBAC_VIOLATION converted into ExplorationAnomaly; low-confidence (< 0.7) excluded.
      const rbacAnomalies = summary.anomalies.filter((a) => a.kind === 'RBAC_VIOLATION');
      expect(rbacAnomalies).toHaveLength(1);
      expect(rbacAnomalies[0]).toMatchObject({
        kind: 'RBAC_VIOLATION',
        severity: 'CRITICAL',
        title: '只读领导角色可见系统管理菜单与填报提交操作',
        llmModel: 'deepseek-v4-pro',
        actorRole: 'EXEC_LEADER',
        ruleCode: 'BR_RBAC_001',
        confidence: 0.94,
      });
      expect(rbacAnomalies[0].remediation).toContain('EXEC_LEADER');
      expect(summary.anomalies.some((a) => a.title === '低置信度猜测项')).toBe(false);

      // 404 screen and /company-api/ 404 telemetry were captured cleanly when missing-page visited.
      expect(summary.anomalies.some((a) => a.kind === 'ROUTE_NOT_FOUND')).toBe(true);
      expect(summary.anomalies.some((a) => a.kind === 'HTTP_4XX_ERROR')).toBe(true);
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  }, 30_000);
});
