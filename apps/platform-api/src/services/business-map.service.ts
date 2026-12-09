import { Injectable } from '@nestjs/common';
import { prisma } from '@aqa/database';

/**
 * Health state computed for each business feature node in the Business Map:
 * - `HAS_DEFECTS`: one or more active/open defects match the feature surface.
 * - `UNCONFIRMED_RULE`: draft/pending rules or Expected-vs-Actual drifts exist.
 * - `VERIFIED`: at least one linked test case exists (preferably with a PASSED run).
 * - `BLIND_SPOT`: discovered feature with zero linked test cases or rule coverage.
 */
export type FeatureHealthStatus =
  | 'VERIFIED'
  | 'BLIND_SPOT'
  | 'HAS_DEFECTS'
  | 'UNCONFIRMED_RULE';

/**
 * Enriched feature tree node rendered by the Business Map & Knowledge Graph
 * console module, bundling linked pages, APIs, DB tables, rules, and defects.
 */
export interface FeatureMapNode {
  id: string;
  name: string;
  slug: string;
  description?: string | null;
  owner?: string | null;
  criticality: string;
  riskScore: number;
  health: FeatureHealthStatus;
  pagesCount: number;
  apisCount: number;
  tablesCount: number;
  rulesCount: number;
  defectsCount: number;
  routes: string[];
  endpoints: string[];
  linkedNodeIds: string[];
  linkedPages: Array<{ id: string; label: string; key: string }>;
  linkedApis: Array<{ id: string; label: string; key: string }>;
  linkedTables: Array<{ id: string; label: string; key: string }>;
  linkedRules: Array<{
    id: string;
    code: string;
    name: string;
    modelSide: string;
    approvalStatus: string;
    driftStatus: string;
  }>;
  linkedDefects: Array<{
    id: string;
    title: string;
    severity: string;
    status: string;
  }>;
  counts: {
    pages: number;
    apis: number;
    tables: number;
    rules: number;
    testCases: number;
    defects: number;
  };
  children: FeatureMapNode[];
}

/**
 * Correlates discovered Features, Knowledge Graph nodes/edges, Business Rules,
 * Test Cases, Executions, and active Defects into a unified Business Health Map.
 */
@Injectable()
export class BusinessMapService {
  /**
   * Loads up to 500 graph nodes and 1,000 edges alongside business features and
   * projects health status onto each feature using strict defect > drift > verified
   * > blind-spot precedence.
   */
  public async getBusinessMap(projectId: string): Promise<{
    tree: FeatureMapNode[];
    nodes: Array<Record<string, unknown>>;
    edges: Array<Record<string, unknown>>;
    summary: Record<string, number>;
  }> {
    const [features, nodes, edges, rules, testCases, defects, latestExecutions] =
      await Promise.all([
        prisma.feature.findMany({
          where: { projectId },
          orderBy: [{ riskScore: 'desc' }, { name: 'asc' }],
        }),
        prisma.knowledgeNode.findMany({
          where: { projectId },
          orderBy: [{ nodeType: 'asc' }, { label: 'asc' }],
          take: 500,
        }),
        prisma.knowledgeEdge.findMany({
          where: { projectId },
          take: 1000,
        }),
        prisma.businessRule.findMany({
          where: { projectId },
        }),
        prisma.testCase.findMany({
          where: { projectId },
          select: { id: true, featureId: true, rulesJson: true, name: true },
        }),
        prisma.defect.findMany({
          where: { projectId, status: { in: ['OPEN', 'TRIAGED', 'CONFIRMED'] } },
          select: {
            id: true,
            title: true,
            severity: true,
            status: true,
            description: true,
            suspectedCodeJson: true,
            apiTraceJson: true,
          },
        }),
        prisma.testExecution.findMany({
          where: { testCase: { projectId } },
          select: { testCaseId: true, verdict: true },
          orderBy: { createdAt: 'desc' },
          take: 500,
        }),
      ]);

    const passedCaseIds = new Set(
      latestExecutions.filter((e) => e.verdict === 'PASSED').map((e) => e.testCaseId)
    );

    // Partition graph nodes by UI, API, and Data layer for fast feature correlation
    const pageNodes = nodes.filter((n) =>
      ['PAGE', 'ROUTE', 'UI_PAGE', 'VUE_PAGE'].includes(n.nodeType.toUpperCase())
    );
    const apiNodes = nodes.filter((n) =>
      ['API', 'ENDPOINT', 'CONTROLLER', 'API_ENDPOINT'].includes(n.nodeType.toUpperCase())
    );
    const tableNodes = nodes.filter((n) =>
      ['TABLE', 'VIEW', 'DB_TABLE', 'DB_VIEW', 'ENTITY'].includes(n.nodeType.toUpperCase())
    );

    const toStringArray = (val: unknown): string[] =>
      Array.isArray(val) ? val.filter((v): v is string => typeof v === 'string') : [];

    const tree: FeatureMapNode[] = features.map((feature) => {
      const routes = toStringArray(feature.routesJson);
      const endpoints = toStringArray(feature.endpointsJson);
      const slugLower = feature.slug.toLowerCase();
      const nameLower = feature.name.toLowerCase();

      // Match graph artifacts, rules, and defects to a feature via slug, name, route, or API prefix
      const matchesFeature = (text: string | null | undefined): boolean => {
        if (!text) return false;
        const lower = text.toLowerCase();
        if (lower.includes(slugLower) || lower.includes(nameLower)) return true;
        if (routes.some((r) => r && lower.includes(r.toLowerCase()))) return true;
        if (endpoints.some((e) => e && lower.includes(e.toLowerCase()))) return true;
        return false;
      };

      const linkedPages = pageNodes
        .filter((n) => matchesFeature(n.key) || matchesFeature(n.label) || matchesFeature(n.filePath))
        .slice(0, 20)
        .map((n) => ({ id: n.id, label: n.label, key: n.key }));

      const linkedApis = apiNodes
        .filter((n) => matchesFeature(n.key) || matchesFeature(n.label) || matchesFeature(n.filePath))
        .slice(0, 25)
        .map((n) => ({ id: n.id, label: n.label, key: n.key }));

      const linkedTables = tableNodes
        .filter((n) => matchesFeature(n.key) || matchesFeature(n.label) || matchesFeature(n.summary))
        .slice(0, 20)
        .map((n) => ({ id: n.id, label: n.label, key: n.key }));

      const linkedRules = rules
        .filter((r) => matchesFeature(r.name) || matchesFeature(r.code) || matchesFeature(r.description))
        .slice(0, 25)
        .map((r) => ({
          id: r.id,
          code: r.code,
          name: r.name,
          modelSide: r.modelSide,
          approvalStatus: r.approvalStatus,
          driftStatus: r.driftStatus,
        }));

      const linkedCases = testCases.filter((tc) => tc.featureId === feature.id);
      const linkedDefects = defects
        .filter(
          (d) =>
            matchesFeature(d.title) ||
            matchesFeature(d.description) ||
            matchesFeature(JSON.stringify(d.suspectedCodeJson ?? '')) ||
            matchesFeature(JSON.stringify(d.apiTraceJson ?? ''))
        )
        .map((d) => ({
          id: d.id,
          title: d.title,
          severity: d.severity,
          status: d.status,
        }));

      const hasUnconfirmedRule = linkedRules.some(
        (r) =>
          r.approvalStatus === 'DRAFT' ||
          r.approvalStatus === 'PENDING_REVIEW' ||
          r.driftStatus !== 'IN_SYNC'
      );
      const hasVerifiedCase = linkedCases.some((tc) => passedCaseIds.has(tc.id));

      // Health precedence: open defects always dominate, followed by rule drift/unapproved rules
      let health: FeatureHealthStatus;
      if (linkedDefects.length > 0) {
        health = 'HAS_DEFECTS';
      } else if (hasUnconfirmedRule) {
        health = 'UNCONFIRMED_RULE';
      } else if (hasVerifiedCase || linkedCases.length > 0) {
        health = 'VERIFIED';
      } else {
        health = 'BLIND_SPOT';
      }

      const pagesCount = linkedPages.length || routes.length;
      const apisCount = linkedApis.length || endpoints.length;
      const tablesCount = linkedTables.length;
      const rulesCount = linkedRules.length;
      const defectsCount = linkedDefects.length;

      return {
        id: feature.id,
        name: feature.name,
        slug: feature.slug,
        description: feature.description,
        owner: feature.owner,
        criticality: feature.criticality,
        riskScore: feature.riskScore,
        health,
        pagesCount,
        apisCount,
        tablesCount,
        rulesCount,
        defectsCount,
        routes,
        endpoints,
        linkedNodeIds: [
          ...linkedPages.map((n) => n.id),
          ...linkedApis.map((n) => n.id),
          ...linkedTables.map((n) => n.id),
        ],
        linkedPages,
        linkedApis,
        linkedTables,
        linkedRules,
        linkedDefects,
        counts: {
          pages: pagesCount,
          apis: apisCount,
          tables: tablesCount,
          rules: rulesCount,
          testCases: linkedCases.length,
          defects: defectsCount,
        },
        children: [],
      };
    });

    const hasDefectsCount = tree.filter((f) => f.health === 'HAS_DEFECTS').length;
    const summary = {
      totalFeatures: tree.length,
      verifiedCount: tree.filter((f) => f.health === 'VERIFIED').length,
      blindSpotCount: tree.filter((f) => f.health === 'BLIND_SPOT').length,
      defectCount: hasDefectsCount,
      hasDefectsCount,
      unconfirmedRuleCount: tree.filter((f) => f.health === 'UNCONFIRMED_RULE').length,
      totalNodes: nodes.length,
      totalEdges: edges.length,
      nodeCount: nodes.length,
      edgeCount: edges.length,
    };

    return {
      tree,
      // Emit both `properties` and `propertiesJson` (and `source`/`target` alongside `fromNodeId`/`toNodeId`)
      // so ECharts graph layouts and API consumers share one canonical payload.
      nodes: nodes.map((n) => ({
        id: n.id,
        projectId: n.projectId,
        nodeType: n.nodeType,
        key: n.key,
        label: n.label,
        summary: n.summary,
        filePath: n.filePath,
        symbolName: n.symbolName,
        properties: n.propertiesJson,
        propertiesJson: n.propertiesJson,
      })),
      edges: edges.map((e) => ({
        id: e.id,
        source: e.fromNodeId,
        target: e.toNodeId,
        fromNodeId: e.fromNodeId,
        toNodeId: e.toNodeId,
        edgeType: e.edgeType,
        weight: e.weight,
        propertiesJson: e.propertiesJson,
      })),
      summary,
    };
  }
}
