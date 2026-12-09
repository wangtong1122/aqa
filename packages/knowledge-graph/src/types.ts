import type { KnowledgeEdge, KnowledgeNode } from '@aqa/database';

/**
 * Canonical ontology of Knowledge Graph vertices connecting source files, UI routes/pages,
 * backend controllers/services/endpoints, database tables/views, business models, and defects.
 */
export type KnowledgeNodeType =
  | 'FILE'
  | 'MODULE'
  | 'PAGE'
  | 'ROUTE'
  | 'COMPONENT'
  | 'ACTION'
  | 'API_ENDPOINT'
  | 'CONTROLLER'
  | 'SERVICE'
  | 'TABLE'
  | 'VIEW'
  | 'ENTITY'
  | 'REQUIREMENT'
  | 'FEATURE'
  | 'BUSINESS_RULE'
  | 'STATE_MACHINE'
  | 'PERMISSION'
  | 'DEFECT'
  | (string & {});

/**
 * Canonical ontology of directed semantic relationships connecting Knowledge Graph vertices
 * (e.g. `FILE --CONTAINS--> CONTROLLER --EXPOSES--> API_ENDPOINT --DEPENDS_ON--> SERVICE`,
 * `ROUTE --MAPS_TO--> PAGE`, `API_ENDPOINT --WRITES--> TABLE`).
 */
export type KnowledgeEdgeType =
  | 'CONTAINS'
  | 'EXPOSES'
  | 'CALLS'
  | 'READS'
  | 'WRITES'
  | 'DEPENDS_ON'
  | 'REQUIRES_PERMISSION'
  | 'IMPLEMENTS'
  | 'GOVERNED_BY'
  | 'LINKS_TO'
  | 'MAPS_TO'
  | 'TRIGGERS'
  | 'AFFECTS'
  | (string & {});

/** Input payload for upserting a vertex keyed uniquely by `(projectId, nodeType, key)`. */
export interface KnowledgeNodeInput {
  nodeType: KnowledgeNodeType;
  key: string;
  label: string;
  summary?: string | null;
  filePath?: string | null;
  symbolName?: string | null;
  propertiesJson?: Record<string, unknown> | null;
  /** Optional pre-computed embedding vector; auto-generated via {@link computeTextEmbedding} if omitted. */
  embedding?: number[];
}

/**
 * Input payload for upserting a directed edge. Endpoints may be addressed either by
 * explicit database IDs (`fromNodeId`/`toNodeId`) or by logical keys (`fromNodeType` + `fromKey`).
 */
export interface KnowledgeEdgeInput {
  fromNodeId?: string;
  toNodeId?: string;
  fromNodeType?: KnowledgeNodeType;
  fromKey?: string;
  toNodeType?: KnowledgeNodeType;
  toKey?: string;
  edgeType: KnowledgeEdgeType;
  weight?: number;
  propertiesJson?: Record<string, unknown> | null;
}

/** Full in-memory snapshot of a project's persisted Knowledge Graph. */
export interface KnowledgeGraphSnapshot {
  nodes: KnowledgeNode[];
  edges: KnowledgeEdge[];
}

/** Single vertex discovered during BFS impact-radius traversal, annotated with hop depth. */
export interface ImpactedNodeEntry {
  node: KnowledgeNode;
  /** Shortest graph distance (`0` = directly modified seed node, `1..maxDepth` = transitive hops). */
  depth: number;
  /** Edge types traversed along shortest path(s) reaching this node. */
  viaEdgeTypes: string[];
}

/**
 * Structured change-impact radius report returned by {@link computeImpactRadiusFromGraph}
 * and {@link KnowledgeGraphService.findImpactRadius}, partitioned by artifact category
 * for downstream risk scoring and targeted regression test selection.
 */
export interface ImpactRadiusResult {
  changedPaths: string[];
  maxDepth: number;
  seedNodes: KnowledgeNode[];
  impactedNodes: ImpactedNodeEntry[];
  nodes: KnowledgeNode[];
  impactedNodeIds: string[];
  features: KnowledgeNode[];
  apis: KnowledgeNode[];
  tables: KnowledgeNode[];
  views: KnowledgeNode[];
  pages: KnowledgeNode[];
  rules: KnowledgeNode[];
  files: KnowledgeNode[];
  edges: KnowledgeEdge[];
}

/** Filtering parameters for {@link rankSemanticMatches} and {@link KnowledgeGraphService.semanticSearch}. */
export interface SemanticSearchOptions {
  /** Restrict results to specific {@link KnowledgeNodeType} values when non-empty. */
  nodeTypes?: string[];
  /** Minimum cosine (+ lexical bonus) similarity threshold required for inclusion. */
  minScore?: number;
}

/** Single ranked hit produced by Knowledge Graph semantic search. */
export interface SemanticSearchResult {
  node: KnowledgeNode;
  score: number;
}
