/**
 * @module @aqa/knowledge-graph/service
 *
 * PostgreSQL-backed System Knowledge Graph service supporting:
 * 1. Batched idempotent node & edge upserts (`upsertNodes`, `upsertEdges`) with automatic
 *    64-dim signed-hash embedding generation.
 * 2. Pure bidirectional BFS change-impact radius calculation (`computeImpactRadiusFromGraph`),
 *    propagating modified Git files both upstream and downstream up to `maxDepth` hops.
 * 3. Offline cosine similarity semantic search (`rankSemanticMatches`) with a bounded
 *    `+0.15` lexical match bonus for exact identifier/symbol hits.
 */
import {
  prisma,
  type KnowledgeEdge,
  type KnowledgeNode,
  type Prisma,
  type PrismaClient,
} from '@aqa/database';
import { computeTextEmbedding, cosineSimilarity } from './embedding';
import type {
  ImpactedNodeEntry,
  ImpactRadiusResult,
  KnowledgeEdgeInput,
  KnowledgeGraphSnapshot,
  KnowledgeNodeInput,
  SemanticSearchOptions,
  SemanticSearchResult,
} from './types';

/** Normalizes file paths across OS separators and strips relative `./` / leading `/` prefixes. */
function normalizePath(input: string): string {
  return input
    .trim()
    .replace(/\\/g, '/')
    .replace(/^\.\//, '')
    .replace(/^\/+/, '')
    .toLowerCase();
}

/** Matches a node's file path against normalized Git diff paths via exact or suffix path match. */
function pathMatches(candidatePath: string | null | undefined, changedNormalized: string[]): boolean {
  if (!candidatePath) return false;
  const norm = normalizePath(candidatePath);
  if (!norm) return false;

  for (const changed of changedNormalized) {
    if (!changed) continue;
    if (norm === changed) return true;
    if (norm.endsWith(`/${changed}`) || changed.endsWith(`/${norm}`)) return true;
  }
  return false;
}

/**
 * Concatenates a node's key structural and semantic attributes (type, label, key,
 * summary, symbol, file path, route/table/permission properties) into the text corpus
 * embedded by {@link computeTextEmbedding}.
 */
function buildNodeEmbeddingText(node: {
  nodeType: string;
  key: string;
  label: string;
  summary?: string | null;
  filePath?: string | null;
  symbolName?: string | null;
  propertiesJson?: unknown;
}): string {
  const parts: string[] = [
    node.nodeType,
    node.label,
    node.key,
    node.summary ?? '',
    node.symbolName ?? '',
    node.filePath ?? '',
  ];

  if (node.propertiesJson && typeof node.propertiesJson === 'object' && !Array.isArray(node.propertiesJson)) {
    const props = node.propertiesJson as Record<string, unknown>;
    for (const field of ['route', 'path', 'httpMethod', 'tableName', 'viewName', 'permissions', 'tags', 'feature']) {
      const value = props[field];
      if (typeof value === 'string') {
        parts.push(value);
      } else if (Array.isArray(value)) {
        parts.push(value.filter((v): v is string => typeof v === 'string').join(' '));
      }
    }
  }

  return parts.filter(Boolean).join(' ');
}

/** Stamps `versionId` into `propertiesJson` when persisting version-tagged graph updates. */
function mergeVersionIntoProperties(
  properties: Record<string, unknown> | null | undefined,
  versionId: string | null,
): Prisma.InputJsonValue | undefined {
  if (!properties && !versionId) {
    return undefined;
  }
  return {
    ...(properties ?? {}),
    ...(versionId ? { versionId } : {}),
  } as Prisma.InputJsonValue;
}

/**
 * Pure bidirectional BFS traversal over a graph snapshot to compute change impact radius.
 *
 * Algorithm:
 * 1. Build an undirected adjacency index so changes propagate both downstream (e.g.
 *    `FILE -> CONTROLLER -> API_ENDPOINT -> TABLE`) and upstream (`TABLE <- VIEW <- FEATURE`).
 * 2. Seed the BFS frontier at `depth = 0` with every vertex whose `filePath`,
 *    `propertiesJson.sourceFile`, or `FILE` key matches `changedPaths`.
 * 3. Expand level-by-level up to `maxDepth`, recording the shortest depth and every
 *    `edgeType` contributing to a shortest path into each impacted vertex.
 */
export function computeImpactRadiusFromGraph(
  nodes: KnowledgeNode[],
  edges: KnowledgeEdge[],
  changedPaths: string[],
  maxDepth = 3,
): ImpactRadiusResult {
  const effectiveMaxDepth = Math.max(0, maxDepth);
  const changedNormalized = changedPaths.map(normalizePath).filter(Boolean);
  const nodeMap = new Map<string, KnowledgeNode>(nodes.map((n) => [n.id, n]));

  // Build bidirectional adjacency list so impacts propagate both upstream & downstream
  const adjacency = new Map<string, Array<{ neighborId: string; edge: KnowledgeEdge }>>();
  for (const edge of edges) {
    if (!nodeMap.has(edge.fromNodeId) || !nodeMap.has(edge.toNodeId)) continue;
    const fromList = adjacency.get(edge.fromNodeId) ?? [];
    fromList.push({ neighborId: edge.toNodeId, edge });
    adjacency.set(edge.fromNodeId, fromList);

    const toList = adjacency.get(edge.toNodeId) ?? [];
    toList.push({ neighborId: edge.fromNodeId, edge });
    adjacency.set(edge.toNodeId, toList);
  }

  // Step 1: Identify seed vertices (depth = 0) directly anchored to any modified file path
  // via `node.filePath`, `propertiesJson.sourceFile`, or a `FILE` node's key.
  const seedNodes: KnowledgeNode[] = [];
  const visited = new Map<string, { depth: number; viaEdgeTypes: Set<string> }>();
  const queue: Array<{ nodeId: string; depth: number }> = [];

  for (const node of nodes) {
    const props =
      node.propertiesJson && typeof node.propertiesJson === 'object' && !Array.isArray(node.propertiesJson)
        ? (node.propertiesJson as Record<string, unknown>)
        : null;
    const sourceFile = typeof props?.sourceFile === 'string' ? props.sourceFile : null;

    if (
      pathMatches(node.filePath, changedNormalized) ||
      pathMatches(sourceFile, changedNormalized) ||
      (node.nodeType === 'FILE' && pathMatches(node.key, changedNormalized))
    ) {
      seedNodes.push(node);
      if (!visited.has(node.id)) {
        visited.set(node.id, { depth: 0, viaEdgeTypes: new Set<string>() });
        queue.push({ nodeId: node.id, depth: 0 });
      }
    }
  }

  // Step 2: Breadth-first expansion using an O(1) array-head cursor (avoids Array.shift O(N)).
  // When multiple shortest paths reach a node at the same depth, union their edge types.
  const traversedEdgeIds = new Set<string>();
  let head = 0;

  while (head < queue.length) {
    const current = queue[head++];
    if (current.depth >= effectiveMaxDepth) continue;

    const neighbors = adjacency.get(current.nodeId) ?? [];
    for (const { neighborId, edge } of neighbors) {
      traversedEdgeIds.add(edge.id);
      const nextDepth = current.depth + 1;
      const existing = visited.get(neighborId);

      if (!existing) {
        visited.set(neighborId, {
          depth: nextDepth,
          viaEdgeTypes: new Set<string>([edge.edgeType]),
        });
        queue.push({ nodeId: neighborId, depth: nextDepth });
      } else if (existing.depth === nextDepth) {
        existing.viaEdgeTypes.add(edge.edgeType);
      }
    }
  }

  // Step 3: Materialize impacted vertices ordered by ascending hop depth, then nodeType,
  // and slice typed convenience views (`features`, `apis`, `tables`, `views`, `pages`, `rules`, `files`).
  const impactedNodes: ImpactedNodeEntry[] = [];
  for (const [nodeId, meta] of visited.entries()) {
    const node = nodeMap.get(nodeId);
    if (!node) continue;
    impactedNodes.push({
      node,
      depth: meta.depth,
      viaEdgeTypes: Array.from(meta.viaEdgeTypes),
    });
  }

  impactedNodes.sort((a, b) => a.depth - b.depth || a.node.nodeType.localeCompare(b.node.nodeType));

  const impactedList = impactedNodes.map((entry) => entry.node);
  const impactedIdSet = new Set(impactedList.map((n) => n.id));
  const relevantEdges = edges.filter(
    (e) =>
      traversedEdgeIds.has(e.id) ||
      (impactedIdSet.has(e.fromNodeId) && impactedIdSet.has(e.toNodeId)),
  );

  return {
    changedPaths,
    maxDepth: effectiveMaxDepth,
    seedNodes,
    impactedNodes,
    nodes: impactedList,
    impactedNodeIds: impactedList.map((n) => n.id),
    features: impactedList.filter((n) => n.nodeType === 'FEATURE'),
    apis: impactedList.filter((n) => n.nodeType === 'API_ENDPOINT'),
    tables: impactedList.filter((n) => n.nodeType === 'TABLE' || n.nodeType === 'ENTITY'),
    views: impactedList.filter((n) => n.nodeType === 'VIEW'),
    pages: impactedList.filter((n) => n.nodeType === 'PAGE' || n.nodeType === 'ROUTE'),
    rules: impactedList.filter((n) => n.nodeType === 'BUSINESS_RULE' || n.nodeType === 'REQUIREMENT'),
    files: impactedList.filter((n) => n.nodeType === 'FILE'),
    edges: relevantEdges,
  };
}

/**
 * Pure cosine similarity search over KnowledgeNode embeddings with lightweight lexical tie-breaking.
 */
export function rankSemanticMatches(
  nodes: KnowledgeNode[],
  query: string,
  topK = 10,
  options: SemanticSearchOptions = {},
): SemanticSearchResult[] {
  const queryVec = computeTextEmbedding(query);
  const queryLower = query.trim().toLowerCase();
  const allowedTypes = options.nodeTypes ? new Set(options.nodeTypes) : null;
  const minScore = options.minScore ?? -1;

  const scored: SemanticSearchResult[] = [];
  for (const node of nodes) {
    if (allowedTypes && !allowedTypes.has(node.nodeType)) {
      continue;
    }

    const vec =
      Array.isArray(node.embedding) && node.embedding.length > 0
        ? node.embedding
        : computeTextEmbedding(buildNodeEmbeddingText(node));

    let score = cosineSimilarity(queryVec, vec);

    // Small bounded lexical bonus when query directly matches label/key/symbol
    if (queryLower.length >= 2) {
      const hay = `${node.label} ${node.key} ${node.symbolName ?? ''} ${node.summary ?? ''}`.toLowerCase();
      if (hay.includes(queryLower)) {
        score = Math.min(1, score + 0.15);
      }
    }

    if (score >= minScore) {
      scored.push({
        node,
        score: Number(score.toFixed(6)),
      });
    }
  }

  scored.sort((a, b) => b.score - a.score || a.node.key.localeCompare(b.node.key));
  return scored.slice(0, Math.max(1, topK));
}

/**
 * PostgreSQL-backed Knowledge Graph persistence and query service.
 *
 * Provides batched idempotent node/edge upserts with automatic embedding computation,
 * full graph snapshots, bidirectional BFS impact-radius analysis, and cosine semantic search.
 */
export class KnowledgeGraphService {
  constructor(private readonly db: PrismaClient = prisma) {}

  /** Computes a deterministic 64-dimensional normalized text embedding via feature hashing. */
  computeTextEmbedding(text: string): number[] {
    return computeTextEmbedding(text);
  }

  /**
   * Deduplicates and upserts Knowledge Graph vertices in batches of 50 keyed by
   * `(projectId, nodeType, key)`, auto-computing missing embeddings and incrementing `version`.
   */
  async upsertNodes(
    projectId: string,
    versionId: string | null,
    nodes: KnowledgeNodeInput[],
  ): Promise<KnowledgeNode[]> {
    if (nodes.length === 0) {
      return [];
    }

    // Deduplicate input nodes by (nodeType, key) keeping the latest/richest definition
    const deduped = new Map<string, KnowledgeNodeInput>();
    for (const node of nodes) {
      const compositeKey = `${node.nodeType}::${node.key}`;
      const existing = deduped.get(compositeKey);
      if (!existing) {
        deduped.set(compositeKey, node);
      } else {
        deduped.set(compositeKey, {
          ...existing,
          ...node,
          summary: node.summary ?? existing.summary,
          filePath: node.filePath ?? existing.filePath,
          symbolName: node.symbolName ?? existing.symbolName,
          propertiesJson:
            existing.propertiesJson || node.propertiesJson
              ? { ...(existing.propertiesJson ?? {}), ...(node.propertiesJson ?? {}) }
              : undefined,
        });
      }
    }

    const items = Array.from(deduped.values());
    const persisted: KnowledgeNode[] = [];

    // Execute upserts in deterministic batches to avoid overwhelming DB connections
    const batchSize = 50;
    for (let i = 0; i < items.length; i += batchSize) {
      const slice = items.slice(i, i + batchSize);
      const results = await Promise.all(
        slice.map((item) => {
          const embedding =
            item.embedding && item.embedding.length > 0
              ? item.embedding
              : this.computeTextEmbedding(buildNodeEmbeddingText(item));
          const propertiesJson = mergeVersionIntoProperties(item.propertiesJson, versionId);

          return this.db.knowledgeNode.upsert({
            where: {
              projectId_nodeType_key: {
                projectId,
                nodeType: item.nodeType,
                key: item.key,
              },
            },
            create: {
              projectId,
              nodeType: item.nodeType,
              key: item.key,
              label: item.label,
              summary: item.summary ?? null,
              filePath: item.filePath ?? null,
              symbolName: item.symbolName ?? null,
              propertiesJson,
              embedding,
            },
            update: {
              label: item.label,
              summary: item.summary ?? null,
              filePath: item.filePath ?? null,
              symbolName: item.symbolName ?? null,
              propertiesJson,
              embedding,
              version: { increment: 1 },
            },
          });
        }),
      );
      persisted.push(...results);
    }

    return persisted;
  }

  /**
   * Resolves logical `(nodeType, key)` or explicit node IDs and idempotently upserts
   * directed graph edges in batches of 50, silently skipping self-loops and dangling refs.
   */
  async upsertEdges(
    projectId: string,
    versionId: string | null,
    edges: KnowledgeEdgeInput[],
  ): Promise<KnowledgeEdge[]> {
    if (edges.length === 0) {
      return [];
    }

    // Pre-fetch existing project vertices into dual lookup maps:
    // `(nodeType::key) -> id` is preferred so same-key FILE/PAGE nodes never collide;
    // bare `key -> id` acts as a fallback when callers omit explicit node types.
    const existingNodes = await this.db.knowledgeNode.findMany({
      where: { projectId },
      select: { id: true, nodeType: true, key: true },
    });

    const idSet = new Set(existingNodes.map((n) => n.id));
    const typedKeyToId = new Map<string, string>();
    const keyToId = new Map<string, string>();

    for (const node of existingNodes) {
      typedKeyToId.set(`${node.nodeType}::${node.key}`, node.id);
      if (!keyToId.has(node.key)) {
        keyToId.set(node.key, node.id);
      }
    }

    // Resolves an edge endpoint by explicit ID first, then typed key, then bare key.
    const resolveNodeId = (
      id?: string,
      nodeType?: string,
      key?: string,
    ): string | null => {
      if (id && idSet.has(id)) return id;
      if (nodeType && key) {
        const hit = typedKeyToId.get(`${nodeType}::${key}`);
        if (hit) return hit;
      }
      if (key) {
        return keyToId.get(key) ?? null;
      }
      return null;
    };

    // Load existing project edges so updates are idempotent on `(fromNodeId, toNodeId, edgeType)`.
    const existingEdges = await this.db.knowledgeEdge.findMany({
      where: { projectId },
    });
    const existingEdgeMap = new Map<string, KnowledgeEdge>();
    for (const edge of existingEdges) {
      existingEdgeMap.set(`${edge.fromNodeId}::${edge.toNodeId}::${edge.edgeType}`, edge);
    }

    const resolvedDedup = new Map<
      string,
      {
        fromNodeId: string;
        toNodeId: string;
        edgeType: string;
        weight: number;
        propertiesJson?: Prisma.InputJsonValue;
      }
    >();

    for (const edge of edges) {
      const fromNodeId = resolveNodeId(edge.fromNodeId, edge.fromNodeType, edge.fromKey);
      const toNodeId = resolveNodeId(edge.toNodeId, edge.toNodeType, edge.toKey);
      if (!fromNodeId || !toNodeId || fromNodeId === toNodeId) {
        continue;
      }

      const compositeKey = `${fromNodeId}::${toNodeId}::${edge.edgeType}`;
      resolvedDedup.set(compositeKey, {
        fromNodeId,
        toNodeId,
        edgeType: edge.edgeType,
        weight: edge.weight ?? 1.0,
        propertiesJson: mergeVersionIntoProperties(edge.propertiesJson, versionId),
      });
    }

    const persisted: KnowledgeEdge[] = [];
    const entries = Array.from(resolvedDedup.entries());
    const batchSize = 50;

    for (let i = 0; i < entries.length; i += batchSize) {
      const slice = entries.slice(i, i + batchSize);
      const results = await Promise.all(
        slice.map(([compositeKey, data]) => {
          const existing = existingEdgeMap.get(compositeKey);
          if (existing) {
            return this.db.knowledgeEdge.update({
              where: { id: existing.id },
              data: {
                weight: data.weight,
                propertiesJson: data.propertiesJson,
              },
            });
          }
          return this.db.knowledgeEdge.create({
            data: {
              projectId,
              fromNodeId: data.fromNodeId,
              toNodeId: data.toNodeId,
              edgeType: data.edgeType,
              weight: data.weight,
              propertiesJson: data.propertiesJson,
            },
          });
        }),
      );
      persisted.push(...results);
    }

    return persisted;
  }

  /** Loads all Knowledge Graph vertices and edges belonging to a project in deterministic order. */
  async getGraph(projectId: string): Promise<KnowledgeGraphSnapshot> {
    const [nodes, edges] = await Promise.all([
      this.db.knowledgeNode.findMany({
        where: { projectId },
        orderBy: [{ nodeType: 'asc' }, { key: 'asc' }],
      }),
      this.db.knowledgeEdge.findMany({
        where: { projectId },
        orderBy: [{ edgeType: 'asc' }, { createdAt: 'asc' }],
      }),
    ]);

    return { nodes, edges };
  }

  /**
   * Computes the transitive blast radius (`maxDepth` hops, default 3) of modified files
   * across the project's persisted Knowledge Graph.
   */
  async findImpactRadius(
    projectId: string,
    changedPaths: string[],
    maxDepth = 3,
  ): Promise<ImpactRadiusResult> {
    const { nodes, edges } = await this.getGraph(projectId);
    return computeImpactRadiusFromGraph(nodes, edges, changedPaths, maxDepth);
  }

  /**
   * Ranks project Knowledge Graph nodes by cosine similarity (+ bounded lexical bonus)
   * against a free-text query, optionally filtered by `nodeTypes` and `minScore`.
   */
  async semanticSearch(
    projectId: string,
    query: string,
    topK = 10,
    options: SemanticSearchOptions = {},
  ): Promise<SemanticSearchResult[]> {
    const where: Prisma.KnowledgeNodeWhereInput = {
      projectId,
      ...(options.nodeTypes && options.nodeTypes.length > 0
        ? { nodeType: { in: options.nodeTypes } }
        : {}),
    };
    const nodes = await this.db.knowledgeNode.findMany({ where });
    return rankSemanticMatches(nodes, query, topK, options);
  }
}
