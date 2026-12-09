import { afterAll, describe, expect, it } from 'vitest';
import { disconnectDatabase, prisma } from '@aqa/database';
import {
  EMBEDDING_DIMENSIONS,
  KnowledgeGraphService,
  computeTextEmbedding,
  cosineSimilarity,
} from './index';

describe('@aqa/knowledge-graph', () => {
  const service = new KnowledgeGraphService(prisma);

  afterAll(async () => {
    await disconnectDatabase();
  });

  it('computes deterministic normalized 64-dim embeddings with semantic similarity', () => {
    const v1 = computeTextEmbedding('FinRevenueController POST /company-api/finops/revenue/add 收入列账');
    const v2 = computeTextEmbedding('FinRevenueController POST /company-api/finops/revenue/add 收入列账');
    const vRelated = computeTextEmbedding('revenue finance ledger add 收入');
    const vUnrelated = computeTextEmbedding('kubernetes yaml storage quota pod');
    const vEmpty = computeTextEmbedding('   ');

    expect(v1).toHaveLength(EMBEDDING_DIMENSIONS);
    expect(v1).toEqual(v2);
    expect(vEmpty).toEqual(new Array(EMBEDDING_DIMENSIONS).fill(0));

    const norm = Math.sqrt(v1.reduce((acc, x) => acc + x * x, 0));
    expect(norm).toBeCloseTo(1, 4);

    const simRelated = cosineSimilarity(v1, vRelated);
    const simUnrelated = cosineSimilarity(v1, vUnrelated);
    expect(simRelated).toBeGreaterThan(simUnrelated);
    expect(simRelated).toBeGreaterThan(0.2);
  });

  it('persists nodes & edges idempotently, traverses BFS impact radius, and runs semantic search', async () => {
    const slug = `kg-test-${Date.now()}`;
    const project = await prisma.project.create({
      data: { slug, name: 'KG Test Project' },
    });

    try {
      const nodes = await service.upsertNodes(project.id, 'ver-1', [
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
          summary: 'Create financial revenue ledger record',
          propertiesJson: { httpMethod: 'POST', path: '/company-api/finops/revenue/add' },
        },
        {
          nodeType: 'TABLE',
          key: 't_fin_revenue_detail',
          label: 't_fin_revenue_detail',
          filePath: 'sql/01_finops_core_schema.sql',
          summary: 'Revenue ledger detail table',
        },
        {
          nodeType: 'FEATURE',
          key: 'revenue',
          label: 'Revenue Ledger',
          summary: 'Financial revenue accounting module',
        },
        {
          nodeType: 'BUSINESS_RULE',
          key: 'EXPECTED:CAL-2026-V1',
          label: 'CAL-2026-V1 Revenue recognition rule',
          summary: 'Revenue must balance with billed invoices',
        },
        {
          nodeType: 'API_ENDPOINT',
          key: 'GET:/api/health',
          label: 'GET /api/health',
          filePath: 'apps/api/health.controller.ts',
          summary: 'Service liveness probe',
        },
      ]);
      expect(nodes).toHaveLength(6);
      expect(nodes[0].embedding).toHaveLength(EMBEDDING_DIMENSIONS);

      const edgesInput = [
        {
          fromNodeType: 'FILE',
          fromKey: 'fs-backend/FinRevenueController.java',
          toNodeType: 'API_ENDPOINT',
          toKey: 'POST:/company-api/finops/revenue/add',
          edgeType: 'CONTAINS',
        },
        {
          fromNodeType: 'API_ENDPOINT',
          fromKey: 'POST:/company-api/finops/revenue/add',
          toNodeType: 'TABLE',
          toKey: 't_fin_revenue_detail',
          edgeType: 'WRITES',
        },
        {
          fromNodeType: 'FEATURE',
          fromKey: 'revenue',
          toNodeType: 'API_ENDPOINT',
          toKey: 'POST:/company-api/finops/revenue/add',
          edgeType: 'CONTAINS',
        },
        {
          fromNodeType: 'TABLE',
          fromKey: 't_fin_revenue_detail',
          toNodeType: 'BUSINESS_RULE',
          toKey: 'EXPECTED:CAL-2026-V1',
          edgeType: 'GOVERNED_BY',
        },
      ];

      await service.upsertEdges(project.id, 'ver-1', edgesInput);
      // Re-upsert same edges -> must stay deduplicated
      await service.upsertEdges(project.id, 'ver-1', edgesInput);

      const graph = await service.getGraph(project.id);
      expect(graph.nodes).toHaveLength(6);
      expect(graph.edges).toHaveLength(4);

      const impact = await service.findImpactRadius(
        project.id,
        ['fs-backend/FinRevenueController.java'],
        3,
      );
      expect(impact.apis.map((n) => n.key)).toContain('POST:/company-api/finops/revenue/add');
      expect(impact.tables.map((n) => n.key)).toContain('t_fin_revenue_detail');
      expect(impact.features.map((n) => n.key)).toContain('revenue');
      expect(impact.rules.map((n) => n.key)).toContain('EXPECTED:CAL-2026-V1');
      // Unrelated health endpoint must NOT be in impact radius
      expect(impact.apis.map((n) => n.key)).not.toContain('GET:/api/health');

      // Depth 1 from table should only reach direct neighbors (API + Rule), not Feature (depth 2)
      const shallowImpact = await service.findImpactRadius(
        project.id,
        ['sql/01_finops_core_schema.sql'],
        1,
      );
      expect(shallowImpact.tables.map((n) => n.key)).toContain('t_fin_revenue_detail');
      expect(shallowImpact.apis.map((n) => n.key)).toContain('POST:/company-api/finops/revenue/add');
      expect(shallowImpact.features).toHaveLength(0);

      // Semantic search
      const searchHits = await service.semanticSearch(project.id, 'revenue ledger accounting', 3);
      expect(searchHits.length).toBeGreaterThan(0);
      expect(searchHits[0].node.key).not.toBe('GET:/api/health');
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
    }
  });
});
