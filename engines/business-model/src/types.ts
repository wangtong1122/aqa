import type { TargetProfile } from '@aqa/shared-types';

/**
 * Input payload for {@link BusinessModelingEngine.buildAndPersistModels}.
 */
export interface BuildBusinessModelsInput {
  /** Target Prisma `Project.id` whose Knowledge Graph and Requirements will be modeled. */
  projectId: string;
  /** Optional in-memory {@link ProjectAnalysisSummary} from `ProjectIntelligenceEngine` (provides enums directly). */
  analysisSummary?: unknown;
  /** Optional parsed {@link TargetProfile} supplying EXPECTED actor RBAC scopes and DB/path policies. */
  targetProfile?: TargetProfile;
}

/**
 * Normalized entry in Model 3 (Action Catalog), unifying UI controls, backend API
 * queries/mutations, and governed `@LuiReadTool` AI read tools.
 */
export interface ActionCatalogEntry {
  /** Stable graph key (`METHOD:/path` or `<pageFile>::<kind>::<label>`). */
  key: string;
  /** Display label of the action or endpoint. */
  name: string;
  /** Behavioral taxonomy distinguishing read-only queries, mutations, UI actions, and AI tools. */
  kind: 'UI_ACTION' | 'API_MUTATION' | 'API_QUERY' | 'AI_READ_TOOL';
  /** Target URL path or owning Vue page file path. */
  target: string;
  /** Owning domain feature slug when inferred from the route. */
  featureSlug?: string;
  /** Required RBAC permission scopes enforced on this action. */
  permissions: string[];
  /** Repository-relative source file defining this action. */
  filePath?: string | null;
}

/**
 * Structured evidence item describing a single Expected-vs-Actual specification drift
 * between documented requirements/specs and actual discovered controllers or SQL schema.
 */
export interface DriftEvidenceItem {
  /** Requirement or rule code where the expected artifact was declared. */
  ruleCode: string;
  /** Human-readable title of the requirement or rule. */
  ruleName: string;
  /** Always `'DRIFT_DETECTED'` for items emitted by {@link detectExpectedVsActualDrift}. */
  driftStatus: 'DRIFT_DETECTED';
  /** Machine-readable classification of the mismatch between docs and implementation. */
  driftKind:
    | 'MISSING_ENDPOINT_IN_ACTUAL'
    | 'RETIRED_ENDPOINT_STILL_EXPOSED'
    | 'MISSING_VIEW_IN_ACTUAL'
    | 'MISSING_TABLE_IN_ACTUAL'
    | 'RETIRED_ENTITY_REFERENCED'
    | 'PERMISSION_GUARD_MISMATCH'
    | 'CONSTRAINT_MISMATCH';
  /** Expected endpoint, view, or table identifier referenced in documentation. */
  expectedArtifact: string;
  /** Observed state in the actual scanned codebase or SQL DDL. */
  actualState: string;
  /** Relative path or URI of the source document asserting the expected artifact. */
  sourceUri?: string | null;
  /** Detailed diagnostic sentence suitable for audit logs. */
  evidence: string;
  /**
   * Concise, actionable bilingual (Chinese + English) drift summary persisted into
   * `BusinessRule.metadataJson.driftReason` for Console Web & QA report display.
   */
  driftReason?: string;
}

/**
 * Aggregate summary of all 7 persisted business models built by
 * {@link BusinessModelingEngine.buildAndPersistModels}.
 */
export interface BusinessModelSummary {
  projectId: string;
  entities: number;
  stateMachines: number;
  permissionPolicies: number;
  actions: number;
  invariants: number;
  expectedRules: number;
  actualRules: number;
  driftCount: number;
  features: number;
  drifts: DriftEvidenceItem[];
  actionCatalog: ActionCatalogEntry[];
  builtAt: string;
}
