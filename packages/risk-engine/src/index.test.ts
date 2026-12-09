import { afterAll, describe, expect, it } from 'vitest';
import { disconnectDatabase, prisma } from '@aqa/database';
import { KnowledgeGraphService } from '@aqa/knowledge-graph';
import { RiskEngine } from './index';

describe('@aqa/risk-engine', () => {
  const graphService = new KnowledgeGraphService(prisma);
  const riskEngine = new RiskEngine(prisma, graphService);

  afterAll(async () => {
    await disconnectDatabase();
  });

  it('ranks financial, RBAC-sensitive, changed, defect-prone features above low-risk modules', async () => {
    const project = await prisma.project.create({
      data: { slug: `risk-test-${Date.now()}`, name: 'Risk Engine Test Project' },
    });

    try {
      await prisma.feature.createMany({
        data: [
          {
            projectId: project.id,
            slug: 'revenue',
            name: 'Revenue Accounting & Caliber',
            criticality: 'P0',
            endpointsJson: ['POST:/company-api/finops/revenue/add'],
          },
          {
            projectId: project.id,
            slug: 'health',
            name: 'Health Check',
            criticality: 'P2',
            endpointsJson: ['GET:/api/health'],
          },
        ],
      });

      await graphService.upsertNodes(project.id, null, [
        {
          nodeType: 'FILE',
          key: 'fs-backend/FinRevenueController.java',
          label: 'FinRevenueController.java',
          filePath: 'fs-backend/FinRevenueController.java',
        },
        {
          nodeType: 'API_ENDPOINT',
          key: 'POST:/company-api/finops/revenue/add',
          label: 'POST /company-api/finops/revenue/add',
          filePath: 'fs-backend/FinRevenueController.java',
          propertiesJson: {
            httpMethod: 'POST',
            path: '/company-api/finops/revenue/add',
            permissions: ['finops:finance:write'],
          },
        },
        {
          nodeType: 'API_ENDPOINT',
          key: 'GET:/api/health',
          label: 'GET /api/health',
          filePath: 'apps/api/health.controller.ts',
          propertiesJson: { httpMethod: 'GET', path: '/api/health' },
        },
      ]);

      await prisma.businessEntity.create({
        data: {
          projectId: project.id,
          name: 't_fin_revenue_detail',
          description: 'Financial revenue accounting ledger',
          modelSide: 'ACTUAL',
        },
      });

      await prisma.businessRule.create({
        data: {
          projectId: project.id,
          code: 'RULE-REV-DRIFT',
          name: 'Revenue caliber rule',
          description: 'Applies to /company-api/finops/revenue/add',
          modelSide: 'EXPECTED',
          driftStatus: 'DRIFT_DETECTED',
          approvalStatus: 'PENDING_REVIEW',
        },
      });

      await prisma.defect.create({
        data: {
          projectId: project.id,
          fingerprint: `fp-risk-${Date.now()}`,
          title: 'Revenue calculation precision loss',
          severity: 'CRITICAL',
          status: 'OPEN',
          apiTraceJson: { path: '/company-api/finops/revenue/add' },
        },
      });

      const report = await riskEngine.scoreProjectRisks(project.id, [
        'fs-backend/FinRevenueController.java',
      ]);

      expect(report.features).toHaveLength(2);
      expect(report.features[0].key).toBe('revenue');
      expect(report.features[0].score).toBeGreaterThan(report.features[1].score);
      expect(report.features[0].impactedByDiff).toBe(true);
      expect(['CRITICAL', 'HIGH']).toContain(report.features[0].level);

      expect(report.apis[0].key).toBe('POST:/company-api/finops/revenue/add');
      expect(report.apis[0].score).toBeGreaterThan(report.apis[1].score);
      expect(report.entities[0].key).toBe('t_fin_revenue_detail');

      // Verify Cockpit Risk Hotspots API fields on topRisks
      expect(report.topRisks.length).toBeGreaterThan(0);
      const top = report.topRisks[0];
      expect(top.id).toBeTruthy();
      expect(top.name).toBeTruthy();
      expect(top.entityType).toBe(top.kind);
      expect(top.riskScore).toBe(top.score);
      expect(top.riskLevel).toBe(top.level);
      expect(top.factors).toBeDefined();
      expect(top.recommendedAction.length).toBeGreaterThan(10);
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
    }
  });
});
