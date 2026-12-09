import { afterAll, describe, expect, it } from 'vitest';
import { disconnectDatabase, prisma } from '@aqa/database';
import { COVERAGE_METRIC_KEYS } from '@aqa/shared-types';
import {
  COVERAGE_DIMENSION_KEYS,
  CoverageCalculator,
  DIMENSION_LABELS_ZH,
  getCoverageDimensionCatalog,
} from './index';

describe('@aqa/coverage-core', () => {
  const calculator = new CoverageCalculator(prisma);

  afterAll(async () => {
    await disconnectDatabase();
  });

  it('never inflates coverage for empty or unexecuted discovered scope', async () => {
    const project = await prisma.project.create({
      data: { slug: `cov-honest-${Date.now()}`, name: 'Honest Coverage Project' },
    });

    try {
      await prisma.requirement.create({
        data: { projectId: project.id, code: 'REQ-001', title: 'Unverified requirement' },
      });
      await prisma.testCase.create({
        data: {
          projectId: project.id,
          code: 'TC-PLANNED-1',
          name: 'Planned only test',
          dslYaml: 'id: tc-planned-1\nsteps: []\n',
          dslJson: { id: 'tc-planned-1', steps: [] },
          frozenExpectationHash: 'b'.repeat(64),
          requirementsJson: ['REQ-001'],
        },
      });

      const result = await calculator.computeAndPersistSnapshot(project.id);
      expect(result.metrics.requirementCoverage).toBe(0);
      expect(result.dimensions.requirement.planned).toBe(1);
      expect(result.dimensions.requirement.covered).toBe(0);
      expect(result.dimensions.requirement.total).toBe(1);
      // Undiscovered dimensions must remain 0%, never 100%
      expect(result.dimensions.api.total).toBe(0);
      expect(result.dimensions.api.percentage).toBe(0);
      expect(result.overallScore).toBe(0);
      expect(result.blindSpots.some((b) => b.entityType === 'Requirement')).toBe(true);
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
    }
  });

  it('computes and persists all 14 dimensions, blind spots, and feature health map', async () => {
    const project = await prisma.project.create({
      data: { slug: `cov-14d-${Date.now()}`, name: '14-Dim Coverage Project' },
    });

    try {
      const req1 = await prisma.requirement.create({
        data: { projectId: project.id, code: 'REQ-REV-1', title: 'Revenue ledger write', priority: 'P0' },
      });
      await prisma.requirement.create({
        data: { projectId: project.id, code: 'REQ-EXP-2', title: 'Export watermark', priority: 'P1' },
      });

      const featRev = await prisma.feature.create({
        data: {
          projectId: project.id,
          slug: 'revenue',
          name: 'Revenue',
          criticality: 'P0',
          routesJson: ['/finops/revenue'],
          endpointsJson: ['POST:/company-api/finops/revenue/add'],
        },
      });
      await prisma.feature.create({
        data: {
          projectId: project.id,
          slug: 'export',
          name: 'Export',
          criticality: 'P1',
          routesJson: ['/finops/export'],
          endpointsJson: ['GET:/company-api/finops/revenue/export'],
        },
      });

      await prisma.knowledgeNode.createMany({
        data: [
          {
            projectId: project.id,
            nodeType: 'API_ENDPOINT',
            key: 'POST:/company-api/finops/revenue/add',
            label: 'POST /company-api/finops/revenue/add',
            propertiesJson: { path: '/company-api/finops/revenue/add', httpMethod: 'POST' },
            embedding: [],
          },
          {
            projectId: project.id,
            nodeType: 'API_ENDPOINT',
            key: 'GET:/company-api/finops/revenue/export',
            label: 'GET /company-api/finops/revenue/export',
            propertiesJson: { path: '/company-api/finops/revenue/export', httpMethod: 'GET' },
            embedding: [],
          },
          {
            projectId: project.id,
            nodeType: 'ROUTE',
            key: '/finops/revenue',
            label: 'Revenue Page',
            propertiesJson: { path: '/finops/revenue' },
            embedding: [],
          },
          {
            projectId: project.id,
            nodeType: 'ACTION',
            key: 'revenue::button::SubmitRevenue',
            label: 'SubmitRevenue',
            embedding: [],
          },
          {
            projectId: project.id,
            nodeType: 'CONTROLLER',
            key: 'FinRevenueController',
            label: 'FinRevenueController',
            symbolName: 'FinRevenueController',
            embedding: [],
          },
        ],
      });

      const entity = await prisma.businessEntity.create({
        data: {
          projectId: project.id,
          name: 't_fin_revenue_detail',
          modelSide: 'ACTUAL',
        },
      });

      const rule1 = await prisma.businessRule.create({
        data: {
          projectId: project.id,
          requirementId: req1.id,
          entityId: entity.id,
          code: 'RULE-REV-NONNEG',
          name: 'Revenue amount must be non-negative',
          modelSide: 'EXPECTED',
          trustLevel: 'HIGH',
          approvalStatus: 'APPROVED',
          driftStatus: 'IN_SYNC',
        },
      });

      await prisma.stateMachine.create({
        data: {
          projectId: project.id,
          entityId: entity.id,
          name: 'RevenueApproval',
          initialState: 'DRAFT',
          statesJson: ['DRAFT', 'APPROVED'],
          transitionsJson: [{ from: 'DRAFT', to: 'APPROVED', event: 'APPROVE' }],
        },
      });

      await prisma.permissionPolicy.create({
        data: {
          projectId: project.id,
          name: 'Finance Write Policy',
          role: 'finops:finance:write',
          resource: '/company-api/finops/revenue/add',
          actionsJson: ['POST'],
          modelSide: 'ACTUAL',
        },
      });

      const tc = await prisma.testCase.create({
        data: {
          projectId: project.id,
          featureId: featRev.id,
          code: 'TC-REV-001',
          name: 'Verify FinRevenueController DRAFT to APPROVED boundary and RBAC',
          dslYaml: 'id: tc-rev-001\nname: Revenue SubmitRevenue t_fin_revenue_detail\n',
          dslJson: {
            id: 'tc-rev-001',
            steps: [
              { action: 'browser.goto', url: '/finops/revenue' },
              { action: 'browser.click', label: 'SubmitRevenue' },
              { action: 'api.post', url: '/company-api/finops/revenue/add' },
            ],
          },
          frozenExpectationHash: 'c'.repeat(64),
          strategy: 'EQUIVALENCE_BOUNDARY',
          priority: 'P0',
          requirementsJson: ['REQ-REV-1'],
          rulesJson: [rule1.code],
          tagsJson: ['RevenueApproval', 'DRAFT', 'APPROVED', 'finops:finance:write'],
          assertions: {
            create: [
              {
                assertionKey: 'a-rbac',
                type: 'equals',
                priority: 'P0',
                layer: 'SECURITY_PERMISSION',
                target: 'response.status',
                expectedJson: 403,
                ruleId: rule1.id,
                requirementId: req1.id,
              },
            ],
          },
        },
      });

      const run = await prisma.testRun.create({
        data: { projectId: project.id, mode: 'FULL', status: 'COMPLETED' },
      });

      await prisma.testExecution.create({
        data: {
          testRunId: run.id,
          testCaseId: tc.id,
          verdict: 'PASSED',
          frozenExpectationHash: tc.frozenExpectationHash,
          frozenHashVerified: true,
        },
      });

      await prisma.mutationRun.create({
        data: {
          projectId: project.id,
          testRunId: run.id,
          targetScope: 'revenue',
          totalMutants: 10,
          killedMutants: 8,
          survivedMutants: 2,
          equivalentMutants: 0,
          mutationScore: 80,
        },
      });

      await prisma.defect.create({
        data: {
          projectId: project.id,
          testRunId: run.id,
          fingerprint: `fp-rev-${Date.now()}`,
          title: 'Revenue negative amount regression',
          severity: 'HIGH',
          status: 'REGRESSION_ADDED',
          regressionTestCaseId: tc.id,
        },
      });

      const res = await calculator.computeAndPersistSnapshot(project.id, run.id);

      // Verify all 14 CoverageMetrics keys & all 14 semantic dimensions exist
      for (const key of COVERAGE_METRIC_KEYS) {
        expect(typeof res.metrics[key]).toBe('number');
      }
      for (const dimKey of COVERAGE_DIMENSION_KEYS) {
        expect(res.dimensions[dimKey]).toBeDefined();
      }

      expect(res.metrics.requirementCoverage).toBe(50);
      expect(res.metrics.businessRuleCoverage).toBe(100);
      expect(res.metrics.apiEndpointCoverage).toBe(50);
      expect(res.metrics.uiRouteCoverage).toBe(100);
      expect(res.metrics.uiInteractionCoverage).toBe(100);
      expect(res.metrics.stateTransitionCoverage).toBe(100);
      expect(res.metrics.permissionPolicyCoverage).toBe(100);
      expect(res.metrics.mutationScore).toBe(80);
      expect(res.dimensions.historicalDefectRegression.percentage).toBe(100);
      expect(res.snapshot.id).toBeTruthy();

      expect(res.featureHealthMap.revenue.health).toBe('HAS_DEFECTS');
      expect(res.featureHealthMap.export.health).toBe('BLIND_SPOT');
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
    }
  });

  it('propagates verified API/ROUTE coverage along KnowledgeEdges into codeBranch and diffFiles codeChangeImpact', async () => {
    const project = await prisma.project.create({
      data: { slug: `cov-graph-prop-${Date.now()}`, name: 'Graph Propagated Coverage Project' },
    });

    try {
      await prisma.projectVersion.create({
        data: {
          projectId: project.id,
          versionTag: 'v1.0.0',
          diffFilesJson: [
            'backend/FinRevenueService.java',
            'backend/FinUnverifiedController.java',
          ],
        },
      });

      const [
        verifiedApi,
        unverifiedApi,
        verifiedCtrl,
        unverifiedCtrl,
        verifiedSvc,
        unverifiedSvc,
        verifiedCtrlFile,
        verifiedSvcFile,
        unverifiedCtrlFile,
      ] = await Promise.all([
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'API_ENDPOINT',
            key: 'GET:/company-api/finops/revenue/list',
            label: 'GET /company-api/finops/revenue/list',
            filePath: 'backend/FinRevenueController.java',
            propertiesJson: { path: '/company-api/finops/revenue/list', httpMethod: 'GET' },
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'API_ENDPOINT',
            key: 'POST:/company-api/finops/unverified/run',
            label: 'POST /company-api/finops/unverified/run',
            filePath: 'backend/FinUnverifiedController.java',
            propertiesJson: { path: '/company-api/finops/unverified/run', httpMethod: 'POST' },
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'CONTROLLER',
            key: 'FinRevenueController',
            label: 'FinRevenueController',
            filePath: 'backend/FinRevenueController.java',
            symbolName: 'FinRevenueController',
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'CONTROLLER',
            key: 'FinUnverifiedController',
            label: 'FinUnverifiedController',
            filePath: 'backend/FinUnverifiedController.java',
            symbolName: 'FinUnverifiedController',
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'SERVICE',
            key: 'FinRevenueService',
            label: 'FinRevenueService',
            filePath: 'backend/FinRevenueService.java',
            symbolName: 'FinRevenueService',
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'SERVICE',
            key: 'FinUnverifiedService',
            label: 'FinUnverifiedService',
            filePath: 'backend/FinUnverifiedService.java',
            symbolName: 'FinUnverifiedService',
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'FILE',
            key: 'backend/FinRevenueController.java',
            label: 'FinRevenueController.java',
            filePath: 'backend/FinRevenueController.java',
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'FILE',
            key: 'backend/FinRevenueService.java',
            label: 'FinRevenueService.java',
            filePath: 'backend/FinRevenueService.java',
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'FILE',
            key: 'backend/FinUnverifiedController.java',
            label: 'FinUnverifiedController.java',
            filePath: 'backend/FinUnverifiedController.java',
            embedding: [],
          },
        }),
      ]);

      await prisma.knowledgeEdge.createMany({
        data: [
          {
            projectId: project.id,
            fromNodeId: verifiedCtrlFile.id,
            toNodeId: verifiedCtrl.id,
            edgeType: 'CONTAINS',
          },
          {
            projectId: project.id,
            fromNodeId: verifiedCtrl.id,
            toNodeId: verifiedApi.id,
            edgeType: 'EXPOSES',
          },
          {
            projectId: project.id,
            fromNodeId: verifiedApi.id,
            toNodeId: verifiedSvc.id,
            edgeType: 'DEPENDS_ON',
          },
          {
            projectId: project.id,
            fromNodeId: verifiedSvcFile.id,
            toNodeId: verifiedSvc.id,
            edgeType: 'CONTAINS',
          },
          {
            projectId: project.id,
            fromNodeId: unverifiedCtrlFile.id,
            toNodeId: unverifiedCtrl.id,
            edgeType: 'CONTAINS',
          },
          {
            projectId: project.id,
            fromNodeId: unverifiedCtrl.id,
            toNodeId: unverifiedApi.id,
            edgeType: 'EXPOSES',
          },
          {
            projectId: project.id,
            fromNodeId: unverifiedApi.id,
            toNodeId: unverifiedSvc.id,
            edgeType: 'DEPENDS_ON',
          },
        ],
      });

      // Notice: test case calls ONLY the HTTP endpoint — it does NOT mention Java controller/service names verbatim!
      const tc = await prisma.testCase.create({
        data: {
          projectId: project.id,
          code: 'TC-API-GRAPH-1',
          name: 'Revenue list contract check',
          dslYaml: 'id: tc-api-graph-1\nsteps:\n  - action: api.get\n    url: /company-api/finops/revenue/list\n',
          dslJson: {
            id: 'tc-api-graph-1',
            steps: [{ action: 'api.get', url: '/company-api/finops/revenue/list' }],
          },
          frozenExpectationHash: 'd'.repeat(64),
        },
      });
      const run = await prisma.testRun.create({
        data: { projectId: project.id, mode: 'FULL', status: 'COMPLETED' },
      });
      await prisma.testExecution.create({
        data: {
          testRunId: run.id,
          testCaseId: tc.id,
          verdict: 'PASSED',
          frozenExpectationHash: tc.frozenExpectationHash,
          frozenHashVerified: true,
        },
      });

      const res = await calculator.computeAndPersistSnapshot(project.id, run.id);

      // Verified chain credits 4 of 7 code nodes (verifiedCtrl, verifiedSvc, verifiedCtrlFile, verifiedSvcFile),
      // while all 3 unverified nodes (unverifiedCtrl, unverifiedSvc, unverifiedCtrlFile) stay honestly uncovered.
      expect(res.dimensions.codeBranch.covered).toBe(4);
      expect(res.dimensions.codeBranch.total).toBe(7);
      expect(res.dimensions.codeBranch.percentage).toBe(57.14);
      // 1 of 2 diffFiles (FinRevenueService.java) has a graph-verified node; FinUnverifiedController.java does not
      expect(res.metrics.codeChangeImpactCoverage).toBe(50);
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
    }
  });

  it('feeds completed EXPLORATORY TestRun states & transitions into page, action, and ROUTE->PAGE->FILE codeBranch coverage', async () => {
    const project = await prisma.project.create({
      data: { slug: `cov-explore-loop-${Date.now()}`, name: 'Exploration Feedback Loop Project' },
    });

    try {
      const [routeReport, routeSettings, pageReport, fileReport, actionFilter, actionUnclicked] =
        await Promise.all([
          prisma.knowledgeNode.create({
            data: {
              projectId: project.id,
              nodeType: 'ROUTE',
              key: '/projectpilot/report',
              label: '经营报表总览',
              propertiesJson: {
                path: '/projectpilot/report',
                component: '() => import("../pages/ReportOverviewPage.vue")',
              },
              embedding: [],
            },
          }),
          prisma.knowledgeNode.create({
            data: {
              projectId: project.id,
              nodeType: 'ROUTE',
              key: '/projectpilot/settings',
              label: '系统设置',
              propertiesJson: { path: '/projectpilot/settings' },
              embedding: [],
            },
          }),
          prisma.knowledgeNode.create({
            data: {
              projectId: project.id,
              nodeType: 'PAGE',
              key: 'apps/web/src/pages/ReportOverviewPage.vue',
              label: 'ReportOverviewPage',
              filePath: 'apps/web/src/pages/ReportOverviewPage.vue',
              symbolName: 'ReportOverviewPage',
              embedding: [],
            },
          }),
          prisma.knowledgeNode.create({
            data: {
              projectId: project.id,
              nodeType: 'FILE',
              key: 'apps/web/src/pages/ReportOverviewPage.vue',
              label: 'ReportOverviewPage.vue',
              filePath: 'apps/web/src/pages/ReportOverviewPage.vue',
              embedding: [],
            },
          }),
          prisma.knowledgeNode.create({
            data: {
              projectId: project.id,
              nodeType: 'ACTION',
              key: 'ReportOverviewPage::button::按季度筛选',
              label: '按季度筛选',
              embedding: [],
            },
          }),
          prisma.knowledgeNode.create({
            data: {
              projectId: project.id,
              nodeType: 'ACTION',
              key: 'SettingsPage::button::重置配置',
              label: '重置配置',
              embedding: [],
            },
          }),
        ]);

      await prisma.knowledgeEdge.createMany({
        data: [
          {
            projectId: project.id,
            fromNodeId: routeReport.id,
            toNodeId: pageReport.id,
            edgeType: 'MAPS_TO',
          },
          {
            projectId: project.id,
            fromNodeId: fileReport.id,
            toNodeId: pageReport.id,
            edgeType: 'CONTAINS',
          },
        ],
      });

      const exploreRun = await prisma.testRun.create({
        data: {
          projectId: project.id,
          mode: 'EXPLORATORY',
          status: 'COMPLETED',
          summaryJson: {
            states: [
              {
                fingerprint: 'fp-1',
                canonicalRoute: '/#/projectpilot/report?period=2026Q1',
                url: 'http://127.0.0.1:5173/#/projectpilot/report?period=2026Q1',
                title: '经营报表总览',
              },
            ],
            transitions: [
              {
                fromFingerprint: 'fp-1',
                toFingerprint: 'fp-2',
                actionLabel: '按季度筛选',
                selector: '.el-tabs__item',
              },
            ],
          },
        },
      });

      // Keep references used so TypeScript strict unused checks stay clean
      expect(routeSettings.id).toBeTruthy();
      expect(actionFilter.id).toBeTruthy();
      expect(actionUnclicked.id).toBeTruthy();

      const res = await calculator.computeAndPersistSnapshot(project.id, exploreRun.id);

      // 2 of 3 page/route nodes covered (routeReport + linked pageReport); routeSettings stays uncovered!
      expect(res.dimensions.page.covered).toBe(2);
      expect(res.dimensions.page.total).toBe(3);
      expect(res.metrics.uiRouteCoverage).toBe(66.67);

      // 1 of 2 UI actions covered via exploratory click transition
      expect(res.dimensions.action.covered).toBe(1);
      expect(res.dimensions.action.total).toBe(2);
      expect(res.metrics.uiInteractionCoverage).toBe(50);

      // ROUTE -> PAGE -> FILE graph propagation credits ReportOverviewPage.vue
      expect(res.dimensions.codeBranch.covered).toBe(1);
      expect(res.dimensions.codeBranch.total).toBe(1);
      expect(res.dimensions.codeBranch.percentage).toBe(100);
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
    }
  });

  it('exports complete canonical 14-dimension Chinese labels and catalog metadata', () => {
    const catalog = getCoverageDimensionCatalog();
    expect(catalog).toHaveLength(14);
    for (const key of COVERAGE_DIMENSION_KEYS) {
      expect(DIMENSION_LABELS_ZH[key]).toBeTruthy();
      const entry = catalog.find((c) => c.key === key);
      expect(entry).toBeDefined();
      expect(entry?.labelZh).toBe(DIMENSION_LABELS_ZH[key]);
    }
  });

  it('preserves cumulative API/Req/Rule/Code/Mutation coverage when an EXPLORATORY or CHANGE_IMPACT run computes a snapshot', async () => {
    const project = await prisma.project.create({
      data: { slug: `cov-cumulative-${Date.now()}`, name: 'Cumulative Coverage Project' },
    });

    try {
      const req = await prisma.requirement.create({
        data: { projectId: project.id, code: 'REQ-CUM-1', title: 'Cumulative requirement', priority: 'P0' },
      });
      const rule = await prisma.businessRule.create({
        data: {
          projectId: project.id,
          requirementId: req.id,
          code: 'RULE-CUM-1',
          name: 'Cumulative invariant',
          modelSide: 'EXPECTED',
          trustLevel: 'HIGH',
          approvalStatus: 'APPROVED',
          driftStatus: 'IN_SYNC',
        },
      });
      const [apiNode, ctrlNode, routeNode, actionNode] = await Promise.all([
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'API_ENDPOINT',
            key: 'GET:/company-api/finops/audit/summary',
            label: 'GET /company-api/finops/audit/summary',
            propertiesJson: { path: '/company-api/finops/audit/summary', httpMethod: 'GET' },
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'CONTROLLER',
            key: 'FinAuditController',
            label: 'FinAuditController',
            symbolName: 'FinAuditController',
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'ROUTE',
            key: '/projectpilot/audit',
            label: '审计看板',
            propertiesJson: { path: '/projectpilot/audit' },
            embedding: [],
          },
        }),
        prisma.knowledgeNode.create({
          data: {
            projectId: project.id,
            nodeType: 'ACTION',
            key: 'AuditPage::button::刷新数据',
            label: '刷新数据',
            embedding: [],
          },
        }),
      ]);
      await prisma.knowledgeEdge.create({
        data: {
          projectId: project.id,
          fromNodeId: ctrlNode.id,
          toNodeId: apiNode.id,
          edgeType: 'EXPOSES',
        },
      });
      expect(routeNode.id).toBeTruthy();
      expect(actionNode.id).toBeTruthy();

      // 1. Completed FULL run verifies API + Requirement + BusinessRule + Controller (codeBranch)
      const tc = await prisma.testCase.create({
        data: {
          projectId: project.id,
          code: 'TC-CUM-API',
          name: 'Audit summary API test',
          dslYaml: 'id: tc-cum-api\nsteps:\n  - action: api.get\n    url: /company-api/finops/audit/summary\n',
          dslJson: {
            id: 'tc-cum-api',
            steps: [{ action: 'api.get', url: '/company-api/finops/audit/summary' }],
          },
          frozenExpectationHash: 'e'.repeat(64),
          requirementsJson: ['REQ-CUM-1'],
          rulesJson: [rule.code],
        },
      });
      const fullRun = await prisma.testRun.create({
        data: { projectId: project.id, mode: 'FULL', status: 'COMPLETED' },
      });
      await prisma.testExecution.create({
        data: {
          testRunId: fullRun.id,
          testCaseId: tc.id,
          verdict: 'PASSED',
          frozenExpectationHash: tc.frozenExpectationHash,
          frozenHashVerified: true,
        },
      });
      // Standalone MutationRun (not tied to exploreRunId)
      await prisma.mutationRun.create({
        data: {
          projectId: project.id,
          targetScope: 'all',
          totalMutants: 12,
          killedMutants: 12,
          survivedMutants: 0,
          equivalentMutants: 0,
          mutationScore: 100,
        },
      });

      const fullSnap = await calculator.computeAndPersistSnapshot(project.id, fullRun.id);
      expect(fullSnap.metrics.apiEndpointCoverage).toBe(100);
      expect(fullSnap.metrics.requirementCoverage).toBe(100);
      expect(fullSnap.metrics.businessRuleCoverage).toBe(100);
      expect(fullSnap.metrics.mutationScore).toBe(100);
      expect(fullSnap.metrics.uiRouteCoverage).toBe(0);

      // 2. Subsequent EXPLORATORY run (0 TestExecution rows!) discovers route + clicks control using targetLabel
      const exploreRun = await prisma.testRun.create({
        data: {
          projectId: project.id,
          mode: 'EXPLORATORY',
          status: 'COMPLETED',
          summaryJson: {
            states: [{ canonicalRoute: '/#/projectpilot/audit', title: '审计看板' }],
            transitions: [
              {
                fromFingerprint: 's1',
                toFingerprint: 's2',
                action: 'click',
                targetLabel: '刷新数据',
                success: true,
              },
            ],
          },
        },
      });

      const exploreSnap = await calculator.computeAndPersistSnapshot(project.id, exploreRun.id);
      // Cumulative FULL run coverage MUST be preserved (not wiped to 0%!)
      expect(exploreSnap.metrics.apiEndpointCoverage).toBe(100);
      expect(exploreSnap.metrics.requirementCoverage).toBe(100);
      expect(exploreSnap.metrics.businessRuleCoverage).toBe(100);
      expect(exploreSnap.dimensions.codeBranch.percentage).toBe(100);
      expect(exploreSnap.metrics.mutationScore).toBe(100);
      // AND exploratory discoveries are added on top!
      expect(exploreSnap.metrics.uiRouteCoverage).toBe(100);
      expect(exploreSnap.metrics.uiInteractionCoverage).toBe(100);
      expect(exploreSnap.overallScore).toBeGreaterThan(fullSnap.overallScore);

      // 3. Subsequent CHANGE_IMPACT run with 0 executions also preserves cumulative coverage
      const diffRun = await prisma.testRun.create({
        data: { projectId: project.id, mode: 'CHANGE_IMPACT', status: 'COMPLETED' },
      });
      const diffSnap = await calculator.computeAndPersistSnapshot(project.id, diffRun.id);
      expect(diffSnap.metrics.apiEndpointCoverage).toBe(100);
      expect(diffSnap.metrics.uiRouteCoverage).toBe(100);
      expect(diffSnap.metrics.mutationScore).toBe(100);
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
    }
  });
});
