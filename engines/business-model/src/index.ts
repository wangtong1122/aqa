/**
 * `@aqa/engine-business-model` — 7-Model Dual-Side Business Modeling & Drift Engine.
 *
 * Synthesizes Business Entities, Lifecycle State Machines, Action Catalog, RBAC Permission
 * Policies, Expected-vs-Actual Business Rules, Domain Invariants, and Drift Detection
 * while enforcing the platform's strict Expected-vs-Actual trust hierarchy.
 */
export const PACKAGE_NAME = '@aqa/engine-business-model' as const;

export { BusinessModelingEngine } from './engine';

export {
  detectExpectedVsActualDrift,
  formatBilingualDriftReason,
  normalizeRoutePathForDrift,
  type ActualInventorySpec,
  type ExpectedReferenceSpec,
} from './drift-detector';

export type {
  ActionCatalogEntry,
  BuildBusinessModelsInput,
  BusinessModelSummary,
  DriftEvidenceItem,
} from './types';
