/**
 * Role taxonomy, capability matrix, and security-enforced permission guards
 * for the 13 logical agents in the Autonomous QA Platform.
 * Separates read-only analysis, DSL authoring, active test execution, and
 * independent verification so no agent can weaken frozen test expectations
 * or mutate target application code/databases.
 */
import { z } from 'zod';
import type { ModelTier } from '@aqa/model-gateway';

/**
 * Canonical list of all 13 logical Agent Roles in the Autonomous QA Platform.
 * Used as the source of truth by Zod validation, {@link ROLE_POLICIES}, and
 * {@link AgentRegistry.assertAllRolesRegistered} to guarantee boot-time completeness.
 */
export const AGENT_ROLES = [
  'qa-supervisor',
  'requirement-analyst',
  'code-analyst',
  'business-modeler',
  'risk-analyst',
  'test-designer',
  'ui-explorer',
  'scenario-explorer',
  'adversarial-tester',
  'test-verifier',
  'bug-investigator',
  'coverage-auditor',
  'evolution-agent',
] as const;

/** Runtime Zod schema validating an {@link AgentRole} identifier. */
export const AgentRoleSchema = z.enum(AGENT_ROLES);
/** Union type of all 13 logical QA agent roles. */
export type AgentRole = z.infer<typeof AgentRoleSchema>;

/**
 * Exhaustive catalog of fine-grained capabilities governed by {@link ROLE_POLICIES}.
 * Includes three permanently forbidden safety-boundary permissions
 * (`MUTATE_FROZEN_EXPECTATIONS`, `MODIFY_TARGET_CODE`, `RUN_DESTRUCTIVE_DB`)
 * retained in the enum so policies explicitly deny them and tests can assert
 * those denials across every role.
 */
export const AGENT_PERMISSIONS = [
  'MUTATE_FROZEN_EXPECTATIONS',
  'AUTHOR_NEW_DSL',
  'EXECUTE_TESTS',
  'MODIFY_TARGET_CODE',
  'RUN_DESTRUCTIVE_DB',
  'APPROVE_RULES',
  'RECORD_DEFECTS',
  'ISSUE_RELEASE_VERDICT',
  'ORCHESTRATE_AGENTS',
  'MUTATE_BUSINESS_MODELS',
  'RUN_MUTATION_TESTS',
  'AUDIT_COVERAGE',
  'ANALYZE_SOURCE',
] as const;

/** Union type of all policy-governed agent permissions. */
export type AgentPermission = (typeof AGENT_PERMISSIONS)[number];

/**
 * Immutable security and routing profile bound to each {@link AgentRole}.
 * Declares default LLM tier routing, execution isolation requirements, explicit
 * allow/deny permission lists, and fallback skill bundles.
 */
export interface RolePolicy {
  /** Logical role identifier matching a key in {@link ROLE_POLICIES}. */
  role: AgentRole;
  /** Human-readable name displayed in traces and QA reports. */
  displayName: string;
  /** Summary of this specialist's responsibilities within the QA pipeline. */
  description: string;
  /** Default {@link ModelTier} balancing reasoning depth against token cost for this role. */
  defaultTier: ModelTier;
  /**
   * When `true`, this role runs independently from test designers and explorers
   * (verifier, investigator, auditor, evolution) to eliminate confirmation bias
   * and prevent shared mutable state from tainting verdicts.
   */
  independentExecution: boolean;
  /** Capabilities explicitly granted to this role when not overridden by {@link forbiddenPermissions}. */
  allowedPermissions: readonly AgentPermission[];
  /** Capabilities explicitly denied; always evaluated before {@link allowedPermissions} (deny-overrides-allow). */
  forbiddenPermissions: readonly AgentPermission[];
  /** Fallback skill bundle IDs loaded when no manifest declares this role in `applicableRoles`. */
  defaultSkills: readonly string[];
}

/**
 * Security exception raised by {@link assertRolePermission} when an agent attempts
 * an operation outside its {@link RolePolicy} boundary.
 */
export class AgentPermissionError extends Error {
  /** Role that attempted the unauthorized action. */
  public readonly role: AgentRole;
  /** Specific capability that was denied. */
  public readonly permission: AgentPermission;

  /**
   * Constructs a permission-denial error with role, capability, and optional context.
   * @param role Agent role requesting the operation.
   * @param permission Denied capability identifier.
   * @param detail Optional diagnostic explanation of the blocked operation.
   */
  constructor(role: AgentRole, permission: AgentPermission, detail?: string) {
    super(
      `Permission denied for agent role '${role}' on '${permission}'${detail ? `: ${detail}` : ''}`
    );
    this.name = 'AgentPermissionError';
    this.role = role;
    this.permission = permission;
  }
}

/**
 * Strict role permission matrix enforcing separation of duties across all 13 roles.
 * CRITICAL SECURITY INVARIANTS:
 * - NO role may ever possess `MUTATE_FROZEN_EXPECTATIONS` (SHA-256 frozen expectations are immutable).
 * - NO role may ever possess `MODIFY_TARGET_CODE` or `RUN_DESTRUCTIVE_DB` (QA observes and probes safely).
 * - Analysis and design roles cannot `EXECUTE_TESTS`; execution and verifier roles cannot `AUTHOR_NEW_DSL`
 *   or `APPROVE_RULES`, preventing executors from weakening assertions to force passing runs.
 */
export const ROLE_POLICIES: Record<AgentRole, RolePolicy> = {
  // Orchestration layer: plans workflows and issues release verdicts without directly mutating specs or code.
  'qa-supervisor': {
    role: 'qa-supervisor',
    displayName: 'QA Supervisor',
    description: 'Parses natural language intent, plans multi-stage QA workflows, and delegates to specialist agents.',
    defaultTier: 'REASONING',
    independentExecution: false,
    allowedPermissions: ['ORCHESTRATE_AGENTS', 'ISSUE_RELEASE_VERDICT', 'AUDIT_COVERAGE'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['functional-testing', 'defect-investigation'],
  },
  // Read/modeling layer: derives expected rules, code graphs, and risk scores; forbidden from running tests.
  'requirement-analyst': {
    role: 'requirement-analyst',
    displayName: 'Requirement Analyst',
    description: 'Extracts structured requirements, acceptance criteria, and expected business rules from specs and docs.',
    defaultTier: 'REASONING',
    independentExecution: false,
    allowedPermissions: ['ANALYZE_SOURCE', 'MUTATE_BUSINESS_MODELS'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'EXECUTE_TESTS',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['functional-testing', 'consistency-testing'],
  },
  'code-analyst': {
    role: 'code-analyst',
    displayName: 'Code Analyst',
    description: 'Scans multi-language source repositories, ASTs, schemas, and git diffs to build the Knowledge Graph.',
    // Uses ECONOMICAL tier because AST/repository scanning processes high token volume cheaply.
    defaultTier: 'ECONOMICAL',
    independentExecution: false,
    allowedPermissions: ['ANALYZE_SOURCE'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'EXECUTE_TESTS',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['consistency-testing'],
  },
  'business-modeler': {
    role: 'business-modeler',
    displayName: 'Business Modeler',
    description: 'Builds the 7 canonical business models and detects Expected-vs-Actual rule drift.',
    defaultTier: 'REASONING',
    independentExecution: false,
    allowedPermissions: ['ANALYZE_SOURCE', 'MUTATE_BUSINESS_MODELS'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'EXECUTE_TESTS',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['state-machine-testing', 'permission-testing', 'consistency-testing'],
  },
  'risk-analyst': {
    role: 'risk-analyst',
    displayName: 'Risk Analyst',
    description: 'Scores features, APIs, and entities by business criticality, diff impact, and defect history.',
    defaultTier: 'REASONING',
    independentExecution: false,
    allowedPermissions: ['ANALYZE_SOURCE', 'AUDIT_COVERAGE'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'EXECUTE_TESTS',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['permission-testing', 'fault-injection'],
  },
  // Synthesis layer: authors new DSL drafts prior to SHA-256 freezing; separated from execution and verification.
  'test-designer': {
    role: 'test-designer',
    displayName: 'Test Designer',
    description: 'Synthesizes Unified Test DSL cases across 9 systematic strategies before compilation & freezing.',
    defaultTier: 'REASONING',
    independentExecution: false,
    allowedPermissions: ['AUTHOR_NEW_DSL', 'ANALYZE_SOURCE'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'EXECUTE_TESTS',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: [
      'functional-testing',
      'state-machine-testing',
      'permission-testing',
      'consistency-testing',
    ],
  },
  // Active execution/exploration layer: probes UI/API/security surfaces; denied DSL authoring and rule approval.
  'ui-explorer': {
    role: 'ui-explorer',
    displayName: 'UI Explorer',
    description: 'Autonomously navigates UI states with state-fingerprinting and invariant checks.',
    // Uses VISION tier to inspect rendered screenshots alongside DOM state fingerprints.
    defaultTier: 'VISION',
    independentExecution: false,
    allowedPermissions: ['EXECUTE_TESTS'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'AUTHOR_NEW_DSL',
      'APPROVE_RULES',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['functional-testing', 'state-machine-testing'],
  },
  'scenario-explorer': {
    role: 'scenario-explorer',
    displayName: 'Scenario Explorer',
    description: 'Executes multi-step cross-role business journeys across UI and API surfaces.',
    // Uses ECONOMICAL tier to sustain long multi-step workflow journeys within token budgets.
    defaultTier: 'ECONOMICAL',
    independentExecution: false,
    allowedPermissions: ['EXECUTE_TESTS'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'AUTHOR_NEW_DSL',
      'APPROVE_RULES',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['functional-testing', 'state-machine-testing', 'consistency-testing'],
  },
  'adversarial-tester': {
    role: 'adversarial-tester',
    displayName: 'Adversarial Tester',
    description: 'Probes RBAC/tenant isolation, malformed fuzz inputs, concurrency races, and fault resilience.',
    // Uses REASONING tier to craft subtle multi-step RBAC bypasses and race payloads.
    defaultTier: 'REASONING',
    independentExecution: false,
    allowedPermissions: ['EXECUTE_TESTS'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'AUTHOR_NEW_DSL',
      'APPROVE_RULES',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['permission-testing', 'fault-injection'],
  },
  // Independent verification & evolution layer (`independentExecution: true`): isolated from authors/explorers.
  'test-verifier': {
    role: 'test-verifier',
    displayName: 'Independent Test Verifier',
    description: 'Independently verifies frozen SHA-256 expectations across all 8 Oracle layers and assigns 6-state verdicts.',
    defaultTier: 'REASONING',
    independentExecution: true,
    allowedPermissions: ['EXECUTE_TESTS', 'RECORD_DEFECTS'],
    // Verifier cannot author DSL, approve rules, or alter business models so oracle checks stay impartial.
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'AUTHOR_NEW_DSL',
      'APPROVE_RULES',
      'MUTATE_BUSINESS_MODELS',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['consistency-testing', 'defect-investigation'],
  },
  'bug-investigator': {
    role: 'bug-investigator',
    displayName: 'Bug Investigator',
    description: 'Shrinks failing reproductions, correlates traces/DB diffs/code, and generates permanent regression cases.',
    defaultTier: 'REASONING',
    independentExecution: true,
    // Granted AUTHOR_NEW_DSL only to append new regression cases—never to alter frozen expectations.
    allowedPermissions: ['RECORD_DEFECTS', 'ANALYZE_SOURCE', 'AUTHOR_NEW_DSL'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'APPROVE_RULES',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['defect-investigation', 'consistency-testing'],
  },
  'coverage-auditor': {
    role: 'coverage-auditor',
    displayName: 'Coverage Auditor',
    description: 'Audits 14-dimension business coverage strictly against discovered scope and surfaces testing blind spots.',
    defaultTier: 'ECONOMICAL',
    independentExecution: true,
    allowedPermissions: ['AUDIT_COVERAGE', 'ANALYZE_SOURCE'],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'EXECUTE_TESTS',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['functional-testing', 'mutation-testing'],
  },
  'evolution-agent': {
    role: 'evolution-agent',
    displayName: 'Quality Evolution Agent',
    description: 'Runs business mutation self-evaluation, homologous risk scanning, defect pattern learning, and release gating.',
    defaultTier: 'REASONING',
    independentExecution: true,
    allowedPermissions: [
      'RUN_MUTATION_TESTS',
      'AUDIT_COVERAGE',
      'ISSUE_RELEASE_VERDICT',
      'AUTHOR_NEW_DSL',
    ],
    forbiddenPermissions: [
      'MUTATE_FROZEN_EXPECTATIONS',
      'MODIFY_TARGET_CODE',
      'RUN_DESTRUCTIVE_DB',
    ],
    defaultSkills: ['mutation-testing', 'defect-investigation'],
  },
};

/**
 * Retrieves the canonical {@link RolePolicy} definition for a given agent role.
 * @param role Logical agent role identifier.
 * @returns Immutable policy specification for `role`.
 */
export function getRolePolicy(role: AgentRole): RolePolicy {
  return ROLE_POLICIES[role];
}

/**
 * Evaluates whether `role` is authorized for `permission` using deny-overrides-allow semantics.
 * Checks `forbiddenPermissions` first as defense-in-depth so an accidental allow entry
 * can never override an explicit security prohibition.
 * @param role Logical agent role being checked.
 * @param permission Capability to verify.
 * @returns `true` if explicitly allowed and not forbidden; otherwise `false`.
 */
export function hasRolePermission(role: AgentRole, permission: AgentPermission): boolean {
  const policy = ROLE_POLICIES[role];
  // Deny-overrides-allow: explicit prohibitions always win over allow-list entries.
  if (policy.forbiddenPermissions.includes(permission)) {
    return false;
  }
  return policy.allowedPermissions.includes(permission);
}

/**
 * Guard helper that throws {@link AgentPermissionError} if `role` lacks `permission`.
 * Called by {@link BaseAgent.requirePermission} before performing privileged operations.
 * @param role Logical agent role requesting access.
 * @param permission Required capability identifier.
 * @param detail Optional context included in the error message for audit trails.
 * @throws {AgentPermissionError} When the role is forbidden or not granted `permission`.
 */
export function assertRolePermission(
  role: AgentRole,
  permission: AgentPermission,
  detail?: string
): void {
  if (!hasRolePermission(role, permission)) {
    throw new AgentPermissionError(role, permission, detail);
  }
}
