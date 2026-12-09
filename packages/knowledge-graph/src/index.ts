/**
 * `@aqa/knowledge-graph` — Persistent System Knowledge Graph service, deterministic
 * 64-dimensional signed-hash text embeddings (ASCII + CJK), cosine semantic search,
 * and bidirectional BFS change-impact radius analyzer.
 */
export const PACKAGE_NAME = '@aqa/knowledge-graph' as const;

export {
  EMBEDDING_DIMENSIONS,
  computeTextEmbedding,
  cosineSimilarity,
  extractTextFeatures,
} from './embedding';

export {
  KnowledgeGraphService,
  computeImpactRadiusFromGraph,
  rankSemanticMatches,
} from './service';

export type {
  ImpactRadiusResult,
  ImpactedNodeEntry,
  KnowledgeEdgeInput,
  KnowledgeEdgeType,
  KnowledgeGraphSnapshot,
  KnowledgeNodeInput,
  KnowledgeNodeType,
  SemanticSearchOptions,
  SemanticSearchResult,
} from './types';
