/**
 * @module @aqa/engine-business-model/engine
 *
 * Implements the 7-model dual-side business modeling pipeline:
 * 1. `BusinessEntity` (ACTUAL SQL/Prisma tables & views + EXPECTED documented entities)
 * 2. `StateMachine` (lifecycle transitions & terminal-state negative invariants from enums/columns)
 * 3. `ActionCatalog` (UI controls, API queries, API mutations, and `@LuiReadTool` AI tools)
 * 4. `PermissionPolicy` (EXPECTED actor scopes + ACTUAL controller/router RBAC guards)
 * 5. `BusinessRule` (`EXPECTED` spec rules vs. `ACTUAL` code/DB rules with strict trust hierarchy)
 * 6. `DriftDetection` (bilingual Chinese+English `driftReason` recorded on `DRIFT_DETECTED` rules)
 * 7. `DomainInvariants` (multi-tenant scoping, financial precision, soft-delete, AI safe-view rules)
 */
import {
  prisma,
  type BusinessRule,
  type KnowledgeNode,
  type Prisma,
  type PrismaClient,
} from '@aqa/database';
import { KnowledgeGraphService, type KnowledgeNodeInput } from '@aqa/knowledge-graph';
import type { ExtractedEnumInfo, ProjectAnalysisSummary } from '@aqa/engine-intelligence';
import { parseTargetProfile, type TargetProfile } from '@aqa/shared-types';
import {
  detectExpectedVsActualDrift,
  formatBilingualDriftReason,
  normalizeRoutePathForDrift,
  type ActualInventorySpec,
  type ExpectedReferenceSpec,
} from './drift-detector';
import type {
  ActionCatalogEntry,
  BuildBusinessModelsInput,
  BusinessModelSummary,
  DriftEvidenceItem,
} from './types';

/** Safely narrows an arbitrary Prisma JSON value into a plain key-value object. */
function asRecord(val: unknown): Record<string, unknown> {
  if (val && typeof val === 'object' && !Array.isArray(val)) {
    return val as Record<string, unknown>;
  }
  return {};
}

/** Safely narrows an unknown JSON value into an array of non-empty strings. */
function asStringArray(val: unknown): string[] {
  if (!Array.isArray(val)) return [];
  return val.filter((v): v is string => typeof v === 'string' && v.trim().length > 0);
}

/**
 * Synthesizes a deterministic, collision-resistant business rule code (`<PREFIX>-<SLUG>-<HASH4>`)
 * using FNV-1a hashing so re-running modeling updates rules idempotently in place.
 */
function makeStableCode(prefix: string, seed: string): string {
  const slug = seed
    .replace(/[^a-zA-Z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .toUpperCase()
    .slice(0, 36);
  let h = 2166136261;
  for (let i = 0; i < seed.length; i += 1) {
    h ^= seed.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  const suffix = h.toString(36).toUpperCase().slice(0, 4);
  return `${prefix}-${slug || 'ITEM'}-${suffix}`;
}

/** Single directed transition edge (either allowed forward flow or forbidden terminal regression). */
interface StateTransitionSpec {
  from: string;
  to: string;
  event: string;
  allowed: boolean;
}

/**
 * Derives an initial state, valid forward lifecycle transitions, and forbidden terminal
 * backward transitions (negative invariants) from a list of discovered enum/status states.
 */
function buildStateTransitionsFromValues(values: string[]): {
  initialState: string;
  transitions: StateTransitionSpec[];
  invariants: string[];
} {
  const unique = Array.from(new Set(values.map((v) => v.trim()).filter(Boolean)));
  const initialState =
    unique.find((v) => /^(DRAFT|NEW|OPEN|INIT|PENDING|CREATED|ACTIVE)$/i.test(v)) ??
    unique[0] ??
    'INIT';

  const terminalPattern = /^(CLOSED|DELETED|ARCHIVED|CANCELLED|REJECTED|COMPLETED|RESOLVED|FINISHED|VOID)$/i;
  const terminals = unique.filter((v) => terminalPattern.test(v));
  const nonTerminals = unique.filter((v) => !terminalPattern.test(v));

  const transitions: StateTransitionSpec[] = [];
  // Sequential forward transitions along non-terminal lifecycle states
  // (e.g. DRAFT -> IN_REVIEW -> APPROVED)
  for (let i = 0; i < nonTerminals.length - 1; i += 1) {
    transitions.push({
      from: nonTerminals[i],
      to: nonTerminals[i + 1],
      event: `ADVANCE_TO_${nonTerminals[i + 1]}`,
      allowed: true,
    });
  }
  // Transitions from the final active state into every terminal sink state
  // (CLOSED, CANCELLED, REJECTED, ARCHIVED, etc.)
  const lastActive = nonTerminals[nonTerminals.length - 1] ?? initialState;
  for (const term of terminals) {
    if (lastActive !== term) {
      transitions.push({
        from: lastActive,
        to: term,
        event: `TRANSITION_TO_${term}`,
        allowed: true,
      });
    }
    // Negative transition invariant: terminal states must reject regression back to initialState.
    // Downstream StateMachineRunner uses `allowed: false` edges to synthesize negative lifecycle tests.
    if (term !== initialState) {
      transitions.push({
        from: term,
        to: initialState,
        event: `REOPEN_FROM_${term}`,
        allowed: false,
      });
    }
  }

  // Fallback linear chain when an enum contains only terminal-named values or a flat sequence
  if (transitions.length === 0 && unique.length >= 2) {
    for (let i = 0; i < unique.length - 1; i += 1) {
      transitions.push({
        from: unique[i],
        to: unique[i + 1],
        event: `MOVE_${unique[i]}_TO_${unique[i + 1]}`,
        allowed: true,
      });
    }
  }

  const invariants = [
    `Initial state must be ${initialState}`,
    ...terminals.map((t) => `Terminal state ${t} must reject backward transitions to ${initialState}`),
  ];

  return { initialState, transitions, invariants };
}

/**
 * Infers domain-level structural invariants for a database entity from its unique keys,
 * tenant scoping columns (`company_id` / `tenant_id`), monetary fields, soft-delete flags,
 * and `v_ai_*` read-only safe-view naming conventions.
 */
function inferEntityInvariants(
  entityName: string,
  columns: Array<string | { name?: string; dataType?: string; notNull?: boolean }>,
  uniqueKeys: Array<{ name?: string; columns?: string[] }>,
): string[] {
  const invariants: string[] = [];

  // Derive structural & security invariants from table constraints and column conventions:
  // 1. Unique indexes -> duplicate-rejection invariants
  // 2. `company_id`/`tenant_id` -> multi-tenant query/mutation scoping invariants
  // 3. Monetary/rate columns -> decimal precision & non-negative domain bounds
  // 4. `delete_flag`/`deleted_at` -> soft-delete exclusion in aggregate queries
  // 5. `v_ai_*` view prefix -> strict SELECT-only + row/column masking contract
  for (const uk of uniqueKeys) {
    if (uk.columns && uk.columns.length > 0) {
      invariants.push(
        `Unique constraint ${uk.name ?? 'uk'} on (${uk.columns.join(', ')}) must reject duplicate active records`,
      );
    }
  }

  const colNames = columns
    .map((c) => (typeof c === 'string' ? c : c?.name ?? ''))
    .filter(Boolean)
    .map((n) => n.toLowerCase());
  if (colNames.includes('company_id') || colNames.includes('tenant_id')) {
    invariants.push(
      `Multi-tenant isolation: every query/mutation on ${entityName} must be scoped by ${colNames.includes('company_id') ? 'company_id' : 'tenant_id'}`,
    );
  }
  if (colNames.some((c) => /(amount|cost|rate|revenue|budget|price|ratio|capacity)/.test(c))) {
    invariants.push(
      `Financial numeric invariant: monetary/rate fields on ${entityName} must preserve decimal precision and valid domain bounds`,
    );
  }
  if (colNames.includes('delete_flag') || colNames.includes('deleted_at')) {
    invariants.push(
      `Soft-delete invariant: logically deleted rows in ${entityName} must be excluded from active aggregates`,
    );
  }
  if (entityName.toLowerCase().startsWith('v_ai_')) {
    invariants.push(
      `AI read-only safe view invariant: ${entityName} permits SELECT-only queries and enforces row/column masking`,
    );
  }

  return invariants;
}

/**
 * Summarizes one or more {@link DriftEvidenceItem}s attached to a single business rule
 * into a concise bilingual `driftReason` suitable for rule `metadataJson` & UI banners.
 */
function summarizeRuleDriftReason(drifts: DriftEvidenceItem[]): string | undefined {
  if (drifts.length === 0) return undefined;
  const parts = drifts
    .slice(0, 3)
    .map((d) => d.driftReason ?? formatBilingualDriftReason(d));
  const extra =
    drifts.length > 3 ? ` (+${drifts.length - 3} more / 另有 ${drifts.length - 3} 项漂移)` : '';
  return `${parts.join(' | ')}${extra}`;
}

/**
 * Dual-model business modeling orchestrator enforcing the **Expected-vs-Actual Trust Hierarchy**:
 *
 * - **`EXPECTED` models** derive from authoritative requirements, OpenAPI specs, and `TargetProfile`
 *   policies (`trustLevel: HIGH`).
 * - **`ACTUAL` models** derive from static controllers, SQL DDL, and Vue routers
 *   (`trustLevel: MEDIUM` when corroborated by an expected counterpart, or `PENDING_CONFIRMATION`
 *   until explicitly approved by a human via {@link approveBusinessRule}).
 *
 * Automatically cross-checks both sides to emit `DRIFT_DETECTED` rules with bilingual
 * Chinese+English `driftReason` diagnostics in `metadataJson`.
 */
export class BusinessModelingEngine {
  constructor(
    private readonly db: PrismaClient = prisma,
    private readonly graphService: KnowledgeGraphService = new KnowledgeGraphService(db),
  ) {}

  /**
   * Builds and idempotently persists all 7 business models (Entities, State Machines,
   * Action Catalog, Permission Policies, Expected Rules, Actual Rules + Drift, and
   * Domain Invariants) for a project, mirroring BusinessRule nodes into the Knowledge Graph.
   */
  async buildAndPersistModels(input: BuildBusinessModelsInput): Promise<BusinessModelSummary> {
    const { projectId } = input;
    const analysis = input.analysisSummary as Partial<ProjectAnalysisSummary> | undefined;

    // Load project profile, full Knowledge Graph, extracted Requirements, and Features in parallel.
    const [project, graph, requirements, existingFeatures] = await Promise.all([
      this.db.project.findUnique({ where: { id: projectId } }),
      this.graphService.getGraph(projectId),
      this.db.requirement.findMany({ where: { projectId } }),
      this.db.feature.findMany({ where: { projectId } }),
    ]);

    // Resolve TargetProfile either from explicit argument or persisted `project.profileJson`
    // so CLI/API callers can rebuild models cleanly even when invoked asynchronously.
    let targetProfile: TargetProfile | undefined = input.targetProfile;
    if (!targetProfile && project?.profileJson) {
      try {
        targetProfile = parseTargetProfile(project.profileJson);
      } catch {
        targetProfile = undefined;
      }
    }

    // Partition graph vertices by ontology type once to avoid repeated O(N) scans.
    const tableNodes = graph.nodes.filter((n) => n.nodeType === 'TABLE');
    const viewNodes = graph.nodes.filter((n) => n.nodeType === 'VIEW');
    const apiNodes = graph.nodes.filter((n) => n.nodeType === 'API_ENDPOINT');
    const routeNodes = graph.nodes.filter((n) => n.nodeType === 'ROUTE');
    const actionNodes = graph.nodes.filter((n) => n.nodeType === 'ACTION');
    const enumModuleNode = graph.nodes.find(
      (n) => n.nodeType === 'MODULE' && n.key === '__discovered_enums__',
    );

    // ------------------------------------------------------------------
    // MODEL 1 & 7: BusinessEntity + Domain Invariants (ACTUAL & EXPECTED)
    // Dual-side invariant: SQL/Prisma tables & views populate `ACTUAL` entities,
    // while requirement/markdown references populate separate `EXPECTED` entities
    // so schema drift stays explicitly visible rather than silently overwritten.
    // ------------------------------------------------------------------
    const entityIdByName = new Map<string, string>();
    let totalInvariants = 0;

    // 1a. Upsert ACTUAL entities derived from physical SQL tables and AI views
    const actualEntityNodes: KnowledgeNode[] = [...tableNodes, ...viewNodes];
    for (const node of actualEntityNodes) {
      const props = asRecord(node.propertiesJson);
      const columns = Array.isArray(props.columns)
        ? (props.columns as Array<string | { name?: string; dataType?: string; notNull?: boolean }>)
        : [];
      const uniqueKeys = Array.isArray(props.uniqueKeys)
        ? (props.uniqueKeys as Array<{ name?: string; columns?: string[] }>)
        : [];
      const invariants = inferEntityInvariants(node.key, columns, uniqueKeys);
      totalInvariants += invariants.length;

      const entity = await this.db.businessEntity.upsert({
        where: {
          projectId_name_modelSide: {
            projectId,
            name: node.key,
            modelSide: 'ACTUAL',
          },
        },
        create: {
          projectId,
          name: node.key,
          description: node.summary ?? `${node.nodeType} ${node.key}`,
          schemaJson: props as Prisma.InputJsonValue,
          invariantsJson: invariants as unknown as Prisma.InputJsonValue,
          sourceType: 'DB_SCHEMA',
          modelSide: 'ACTUAL',
        },
        update: {
          description: node.summary ?? `${node.nodeType} ${node.key}`,
          schemaJson: props as Prisma.InputJsonValue,
          invariantsJson: invariants as unknown as Prisma.InputJsonValue,
          version: { increment: 1 },
        },
      });
      entityIdByName.set(node.key.toLowerCase(), entity.id);
    }

    // 1b. Extract EXPECTED entities referenced in requirements/docs (ignoring retired mentions)
    // and upsert them strictly under `modelSide: 'EXPECTED'` to preserve dual-model separation.
    const expectedEntityRefs = new Map<
      string,
      { name: string; kind: 'TABLE' | 'VIEW'; context: string; sourceUri: string }
    >();
    for (const req of requirements) {
      const meta = asRecord(req.metadataJson);
      const entityRefs = Array.isArray(meta.entityRefs) ? meta.entityRefs : [];
      for (const rawRef of entityRefs) {
        const rec = asRecord(rawRef);
        const name = typeof rec.name === 'string' ? rec.name : '';
        const kind = rec.kind === 'VIEW' ? 'VIEW' : 'TABLE';
        const markedRetired = Boolean(rec.markedRetired);
        if (name && !markedRetired && !expectedEntityRefs.has(name.toLowerCase())) {
          expectedEntityRefs.set(name.toLowerCase(), {
            name,
            kind,
            context: typeof rec.context === 'string' ? rec.context : req.title,
            sourceUri: req.sourceUri ?? req.code,
          });
        }
      }
      for (const tbl of asStringArray(meta.referencedTables)) {
        if (!expectedEntityRefs.has(tbl.toLowerCase())) {
          expectedEntityRefs.set(tbl.toLowerCase(), {
            name: tbl,
            kind: 'TABLE',
            context: req.title,
            sourceUri: req.sourceUri ?? req.code,
          });
        }
      }
      for (const vw of asStringArray(meta.referencedViews)) {
        if (!expectedEntityRefs.has(vw.toLowerCase())) {
          expectedEntityRefs.set(vw.toLowerCase(), {
            name: vw,
            kind: 'VIEW',
            context: req.title,
            sourceUri: req.sourceUri ?? req.code,
          });
        }
      }
    }

    for (const ref of expectedEntityRefs.values()) {
      const invariants = inferEntityInvariants(ref.name, [], []);
      totalInvariants += invariants.length;
      const entity = await this.db.businessEntity.upsert({
        where: {
          projectId_name_modelSide: {
            projectId,
            name: ref.name,
            modelSide: 'EXPECTED',
          },
        },
        create: {
          projectId,
          name: ref.name,
          description: `Expected ${ref.kind} referenced in ${ref.sourceUri}: ${ref.context}`,
          schemaJson: { kind: ref.kind, sourceUri: ref.sourceUri } as Prisma.InputJsonValue,
          invariantsJson: invariants as unknown as Prisma.InputJsonValue,
          sourceType: 'REQUIREMENT_DOC',
          modelSide: 'EXPECTED',
        },
        update: {
          description: `Expected ${ref.kind} referenced in ${ref.sourceUri}: ${ref.context}`,
          invariantsJson: invariants as unknown as Prisma.InputJsonValue,
          version: { increment: 1 },
        },
      });
      if (!entityIdByName.has(ref.name.toLowerCase())) {
        entityIdByName.set(ref.name.toLowerCase(), entity.id);
      }
    }

    // ------------------------------------------------------------------
    // MODEL 2: StateMachine Model (from enums & status-bearing entities)
    // Synthesizes lifecycle graphs from two complementary sources:
    //   (a) Java/TS/Prisma status/approval/dispute enums stored in `__discovered_enums__`
    //   (b) SQL tables declaring explicit status/flow/approval columns (parsing UPPER_CASE
    //       state tokens from column comments when present).
    // ------------------------------------------------------------------
    const discoveredEnums: ExtractedEnumInfo[] = [];
    if (analysis?.artifacts?.enums && Array.isArray(analysis.artifacts.enums)) {
      discoveredEnums.push(...analysis.artifacts.enums);
    } else if (enumModuleNode) {
      const props = asRecord(enumModuleNode.propertiesJson);
      if (Array.isArray(props.enums)) {
        discoveredEnums.push(...(props.enums as ExtractedEnumInfo[]));
      }
    }

    // Match each discovered lifecycle enum to its backing BusinessEntity by stripping
    // common suffixes (`Status`, `State`, `Phase`, `Stage`, `Enum`) and matching table stems.
    const stateMachineNames = new Set<string>();
    for (const en of discoveredEnums) {
      // Skip non-lifecycle enums (e.g. CurrencyCode, SortOrder) that lack state/flow semantics
      if (
        en.values.length < 2 ||
        !/(status|state|phase|stage|verdict|flow|approval|dispute|lifecycle)/i.test(en.name)
      ) {
        continue;
      }
      if (stateMachineNames.has(en.name)) continue;
      stateMachineNames.add(en.name);

      const { initialState, transitions, invariants } = buildStateTransitionsFromValues(en.values);
      totalInvariants += invariants.length;

      // Best-effort foreign-key linkage from enum name stem to BusinessEntity.id
      const stem = en.name.replace(/(Status|State|Phase|Stage|Enum)$/i, '').toLowerCase();
      let matchedEntityId: string | null = null;
      if (stem.length >= 3) {
        for (const [entName, entId] of entityIdByName.entries()) {
          if (entName.includes(stem)) {
            matchedEntityId = entId;
            break;
          }
        }
      }

      await this.db.stateMachine.upsert({
        where: {
          projectId_name_modelSide: {
            projectId,
            name: en.name,
            modelSide: 'ACTUAL',
          },
        },
        create: {
          projectId,
          entityId: matchedEntityId,
          name: en.name,
          description: `Lifecycle state machine derived from ${en.language} enum ${en.name} (${en.filePath})`,
          initialState,
          statesJson: en.values as unknown as Prisma.InputJsonValue,
          transitionsJson: transitions as unknown as Prisma.InputJsonValue,
          invariantsJson: invariants as unknown as Prisma.InputJsonValue,
          modelSide: 'ACTUAL',
        },
        update: {
          entityId: matchedEntityId,
          initialState,
          statesJson: en.values as unknown as Prisma.InputJsonValue,
          transitionsJson: transitions as unknown as Prisma.InputJsonValue,
          invariantsJson: invariants as unknown as Prisma.InputJsonValue,
          version: { increment: 1 },
        },
      });
    }

    // Also synthesize state machines for SQL tables with explicit status/approval_status/flow columns
    for (const tblNode of tableNodes) {
      const props = asRecord(tblNode.propertiesJson);
      const cols = Array.isArray(props.columns)
        ? (props.columns as Array<{ name: string; comment?: string }>)
        : [];
      const statusCol = cols.find((c) =>
        /^(status|approval_status|dispute_status|flow_status|state|audit_status|order_status)$/i.test(
          c.name,
        ),
      );
      if (!statusCol) continue;

      const smName = `${tblNode.key}.${statusCol.name}`;
      if (stateMachineNames.has(smName)) continue;
      stateMachineNames.add(smName);

      // Extract explicit UPPER_CASE states from SQL column comment if available
      const commentStates =
        statusCol.comment?.match(/\b[A-Z][A-Z0-9_]{2,}\b/g) ?? [];
      const states =
        commentStates.length >= 2
          ? Array.from(new Set(commentStates))
          : /dispute|approval|audit/i.test(tblNode.key + statusCol.name)
            ? ['PENDING', 'IN_REVIEW', 'APPROVED', 'REJECTED']
            : ['DRAFT', 'ACTIVE', 'CLOSED'];

      const { initialState, transitions, invariants } = buildStateTransitionsFromValues(states);
      totalInvariants += invariants.length;

      await this.db.stateMachine.upsert({
        where: {
          projectId_name_modelSide: {
            projectId,
            name: smName,
            modelSide: 'ACTUAL',
          },
        },
        create: {
          projectId,
          entityId: entityIdByName.get(tblNode.key.toLowerCase()) ?? null,
          name: smName,
          description: `Entity lifecycle inferred from ${tblNode.key}.${statusCol.name}`,
          initialState,
          statesJson: states as unknown as Prisma.InputJsonValue,
          transitionsJson: transitions as unknown as Prisma.InputJsonValue,
          invariantsJson: invariants as unknown as Prisma.InputJsonValue,
          modelSide: 'ACTUAL',
        },
        update: {
          initialState,
          statesJson: states as unknown as Prisma.InputJsonValue,
          transitionsJson: transitions as unknown as Prisma.InputJsonValue,
          invariantsJson: invariants as unknown as Prisma.InputJsonValue,
          version: { increment: 1 },
        },
      });
    }

    // ------------------------------------------------------------------
    // MODEL 3: Action Catalog (UI Controls + API Endpoints + AI Read Tools)
    // Provides a unified executable capability registry consumed by TestGenerationEngine
    // and exploration guidance, distinguishing read-only queries, mutations, and AI tools.
    // ------------------------------------------------------------------
    const actionCatalog: ActionCatalogEntry[] = [];
    for (const act of actionNodes) {
      const props = asRecord(act.propertiesJson);
      actionCatalog.push({
        key: act.key,
        name: act.label,
        kind: 'UI_ACTION',
        target: typeof props.pageKey === 'string' ? props.pageKey : act.filePath ?? act.key,
        permissions: [],
        filePath: act.filePath,
      });
    }
    for (const api of apiNodes) {
      const props = asRecord(api.propertiesJson);
      const method = typeof props.httpMethod === 'string' ? props.httpMethod.toUpperCase() : 'GET';
      const isAiTool = Boolean(props.luiReadTool);
      const isMutation = ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method);
      actionCatalog.push({
        key: api.key,
        name: api.label,
        kind: isAiTool ? 'AI_READ_TOOL' : isMutation ? 'API_MUTATION' : 'API_QUERY',
        target: typeof props.path === 'string' ? props.path : api.key,
        featureSlug: typeof props.feature === 'string' ? props.feature : undefined,
        permissions: asStringArray(props.permissions),
        filePath: api.filePath,
      });
    }

    // ------------------------------------------------------------------
    // MODEL 4: PermissionPolicy Model (EXPECTED from Profile + ACTUAL from Code/Router)
    // Indexes existing policies by `(modelSide, role, resource, effect)` so repeated
    // modeling passes update in place and bump `version` without creating duplicate rows.
    // ------------------------------------------------------------------
    const existingPolicies = await this.db.permissionPolicy.findMany({ where: { projectId } });
    const policySignatureMap = new Map<string, string>();
    for (const p of existingPolicies) {
      policySignatureMap.set(`${p.modelSide}::${p.role}::${p.resource}::${p.effect}`, p.id);
    }

    // Idempotent upsert helper shared across TargetProfile, API guard, and Vue Router policies.
    const upsertPolicy = async (spec: {
      name: string;
      role: string;
      resource: string;
      actions: string[];
      effect: 'ALLOW' | 'DENY';
      tenantScoped: boolean;
      modelSide: 'EXPECTED' | 'ACTUAL';
      conditions?: Record<string, unknown>;
    }): Promise<void> => {
      const sig = `${spec.modelSide}::${spec.role}::${spec.resource}::${spec.effect}`;
      const existingId = policySignatureMap.get(sig);
      if (existingId) {
        await this.db.permissionPolicy.update({
          where: { id: existingId },
          data: {
            name: spec.name,
            actionsJson: spec.actions as unknown as Prisma.InputJsonValue,
            conditionsJson: spec.conditions as Prisma.InputJsonValue | undefined,
            tenantScoped: spec.tenantScoped,
            version: { increment: 1 },
          },
        });
      } else {
        const created = await this.db.permissionPolicy.create({
          data: {
            projectId,
            name: spec.name,
            role: spec.role,
            resource: spec.resource,
            actionsJson: spec.actions as unknown as Prisma.InputJsonValue,
            effect: spec.effect,
            conditionsJson: spec.conditions as Prisma.InputJsonValue | undefined,
            tenantScoped: spec.tenantScoped,
            modelSide: spec.modelSide,
          },
        });
        policySignatureMap.set(sig, created.id);
      }
    };

    // EXPECTED policies from TargetProfile actors
    if (targetProfile) {
      for (const actor of targetProfile.actors) {
        await upsertPolicy({
          name: `Expected Actor Scope: ${actor.name} (${actor.role})`,
          role: actor.role,
          resource: actor.tenantId ? `tenant:${actor.tenantId}` : '*',
          actions: actor.permissions.length > 0 ? actor.permissions : ['read'],
          effect: 'ALLOW',
          tenantScoped: Boolean(actor.tenantId),
          modelSide: 'EXPECTED',
          conditions: {
            actorId: actor.id,
            tenantId: actor.tenantId ?? null,
            authType: actor.authStrategy.type,
          },
        });
      }
    }

    // ACTUAL policies from API endpoints (@RequirePermission / @UseGuards / @LuiReadTool)
    for (const api of apiNodes) {
      const props = asRecord(api.propertiesJson);
      const permsAll = asStringArray(props.permissionsAll);
      const permsAny = asStringArray(props.permissionsAny);
      const perms = Array.from(new Set([...permsAll, ...permsAny, ...asStringArray(props.permissions)]));
      const isAiTool = Boolean(props.luiReadTool);

      if (perms.length > 0) {
        await upsertPolicy({
          name: `API Guard: ${api.key}`,
          role: perms.join('|'),
          resource: typeof props.path === 'string' ? props.path : api.key,
          actions: [typeof props.httpMethod === 'string' ? props.httpMethod : 'CALL'],
          effect: 'ALLOW',
          tenantScoped: true,
          modelSide: 'ACTUAL',
          conditions: {
            permissionsAll: permsAll,
            permissionsAny: permsAny,
            luiReadTool: isAiTool,
            filePath: api.filePath,
          },
        });
      } else if (isAiTool) {
        await upsertPolicy({
          name: `AI Read Tool Whitelist: ${api.key}`,
          role: 'ai-agent-readonly',
          resource: typeof props.path === 'string' ? props.path : api.key,
          actions: ['READ'],
          effect: 'ALLOW',
          tenantScoped: true,
          modelSide: 'ACTUAL',
          conditions: { luiReadTool: true, filePath: api.filePath },
        });
      }
    }

    // ACTUAL policies from Vue Router meta.requiredPermissions
    for (const route of routeNodes) {
      const props = asRecord(route.propertiesJson);
      const reqPerms = asStringArray(props.requiredPermissions);
      if (reqPerms.length > 0) {
        await upsertPolicy({
          name: `UI Route Guard: ${route.key}`,
          role: reqPerms.join('|'),
          resource: route.key,
          actions: ['NAVIGATE', 'VIEW'],
          effect: 'ALLOW',
          tenantScoped: true,
          modelSide: 'ACTUAL',
          conditions: { requiredPermissions: reqPerms, filePath: route.filePath },
        });
      }
    }

    // ------------------------------------------------------------------
    // MODEL 5 & 6: BusinessRule (EXPECTED vs ACTUAL) + Drift Detection
    // Enforces strict separation between specification-derived EXPECTED rules
    // (trustLevel: HIGH) and implementation-derived ACTUAL rules (trustLevel: MEDIUM
    // when corroborated by a counterpart, else PENDING_CONFIRMATION).
    // Cross-checks both inventories to flag DRIFT_DETECTED with bilingual driftReason.
    // ------------------------------------------------------------------
    const actualInventory: ActualInventorySpec = {
      endpoints: apiNodes.map((n) => {
        const props = asRecord(n.propertiesJson);
        return {
          method: typeof props.httpMethod === 'string' ? props.httpMethod : n.key.split(':')[0] ?? 'GET',
          path: typeof props.path === 'string' ? props.path : n.key.replace(/^[A-Z]+:/, ''),
          fullKey: n.key,
          permissions: asStringArray(props.permissions),
        };
      }),
      tables: tableNodes.map((n) => n.key),
      views: viewNodes.map((n) => n.key),
    };

    // Build EXPECTED reference specifications from persisted Requirements so the drift
    // detector can compare every documented endpoint, table, and view against actual code.
    // Respects document-level `markedRetired` flags as well as per-reference retirement flags.
    const expectedRefSpecs: ExpectedReferenceSpec[] = [];
    for (const req of requirements) {
      const meta = asRecord(req.metadataJson);
      const endpoints: ExpectedReferenceSpec['endpoints'] = [];
      const tables: ExpectedReferenceSpec['tables'] = [];
      const views: ExpectedReferenceSpec['views'] = [];

      const docMarkedRetired = Boolean(meta.markedRetired);

      // Parse structured `endpointRefs` extracted from Markdown docs & OpenAPI specs
      if (Array.isArray(meta.endpointRefs)) {
        for (const item of meta.endpointRefs) {
          const rec = asRecord(item);
          if (typeof rec.path === 'string') {
            endpoints.push({
              method: typeof rec.method === 'string' ? rec.method : undefined,
              path: rec.path,
              markedRetired: Boolean(rec.markedRetired),
              context: typeof rec.context === 'string' ? rec.context : undefined,
            });
          }
        }
      }
      // Also parse inline `METHOD:/path` strings captured on individual rule candidate lines
      for (const epStr of asStringArray(meta.referencedEndpoints)) {
        const parts = epStr.match(/^(GET|POST|PUT|DELETE|PATCH):(.+)$/i);
        endpoints.push({
          method: parts?.[1]?.toUpperCase(),
          path: parts ? parts[2] : epStr,
          markedRetired: docMarkedRetired,
        });
      }

      // Parse documented SQL table & view references (preserving `VIEW` vs `TABLE` distinction)
      if (Array.isArray(meta.entityRefs)) {
        for (const item of meta.entityRefs) {
          const rec = asRecord(item);
          if (typeof rec.name === 'string') {
            if (rec.kind === 'VIEW') {
              views.push({
                name: rec.name,
                markedRetired: Boolean(rec.markedRetired),
                context: typeof rec.context === 'string' ? rec.context : undefined,
              });
            } else {
              tables.push({
                name: rec.name,
                markedRetired: Boolean(rec.markedRetired),
                context: typeof rec.context === 'string' ? rec.context : undefined,
              });
            }
          }
        }
      }
      for (const tbl of asStringArray(meta.referencedTables)) {
        tables.push({ name: tbl, markedRetired: docMarkedRetired });
      }
      for (const vw of asStringArray(meta.referencedViews)) {
        views.push({ name: vw, markedRetired: docMarkedRetired });
      }

      expectedRefSpecs.push({
        code: req.code,
        name: req.title,
        sourceUri: req.sourceUri,
        endpoints,
        tables,
        views,
      });
    }

    // Run Expected-vs-Actual drift detection
    const drifts: DriftEvidenceItem[] = detectExpectedVsActualDrift(
      expectedRefSpecs,
      actualInventory,
    );
    const driftsByRuleCode = new Map<string, DriftEvidenceItem[]>();
    for (const drift of drifts) {
      const list = driftsByRuleCode.get(drift.ruleCode) ?? [];
      list.push(drift);
      driftsByRuleCode.set(drift.ruleCode, list);
    }

    // Helper for idempotent rule upsert keyed by `(projectId, code, modelSide)`.
    // Governance invariant: once a human engineer explicitly approves a rule
    // (`approvalStatus === 'APPROVED'`), subsequent automated re-scans preserve
    // both `APPROVED` status and `HIGH` trust rather than regressing it to draft.
    const existingRules = await this.db.businessRule.findMany({
      where: { projectId },
      orderBy: { version: 'desc' },
    });
    const latestRuleMap = new Map<string, BusinessRule>();
    for (const r of existingRules) {
      const k = `${r.code}::${r.modelSide}`;
      if (!latestRuleMap.has(k)) {
        latestRuleMap.set(k, r);
      }
    }

    // Updates the latest version row when present, or inserts version 1 on first discovery.
    const upsertRule = async (spec: {
      code: string;
      name: string;
      description: string;
      expression?: string;
      requirementId?: string | null;
      entityId?: string | null;
      sourceType: string;
      trustLevel: string;
      modelSide: 'EXPECTED' | 'ACTUAL';
      approvalStatus: string;
      driftStatus: string;
      confidence: number;
      counterpartRuleId?: string | null;
      metadataJson?: Record<string, unknown>;
    }): Promise<BusinessRule> => {
      const mapKey = `${spec.code}::${spec.modelSide}`;
      const existing = latestRuleMap.get(mapKey);
      if (existing) {
        // Preserve manual APPROVED status when re-running modeling
        const preservedApproval =
          existing.approvalStatus === 'APPROVED' ? 'APPROVED' : spec.approvalStatus;
        const preservedTrust =
          existing.approvalStatus === 'APPROVED' ? 'HIGH' : spec.trustLevel;
        const updated = await this.db.businessRule.update({
          where: { id: existing.id },
          data: {
            name: spec.name,
            description: spec.description,
            expression: spec.expression ?? null,
            requirementId: spec.requirementId ?? existing.requirementId,
            entityId: spec.entityId ?? existing.entityId,
            sourceType: spec.sourceType,
            trustLevel: preservedTrust,
            approvalStatus: preservedApproval,
            driftStatus: spec.driftStatus,
            confidence: spec.confidence,
            counterpartRuleId: spec.counterpartRuleId ?? existing.counterpartRuleId,
            metadataJson: spec.metadataJson as Prisma.InputJsonValue | undefined,
          },
        });
        latestRuleMap.set(mapKey, updated);
        return updated;
      }

      const created = await this.db.businessRule.create({
        data: {
          projectId,
          code: spec.code,
          name: spec.name,
          description: spec.description,
          expression: spec.expression ?? null,
          requirementId: spec.requirementId ?? null,
          entityId: spec.entityId ?? null,
          sourceType: spec.sourceType,
          trustLevel: spec.trustLevel,
          modelSide: spec.modelSide,
          approvalStatus: spec.approvalStatus,
          driftStatus: spec.driftStatus,
          confidence: spec.confidence,
          counterpartRuleId: spec.counterpartRuleId ?? null,
          metadataJson: spec.metadataJson as Prisma.InputJsonValue | undefined,
        },
      });
      latestRuleMap.set(mapKey, created);
      return created;
    };

    const persistedExpectedRules: BusinessRule[] = [];
    const persistedActualRules: BusinessRule[] = [];
    const expectedRuleByArtifact = new Map<string, BusinessRule>();

    // 5a. Persist EXPECTED BusinessRules from Requirements / Docs / OpenAPI
    for (const req of requirements) {
      const reqDrifts = driftsByRuleCode.get(req.code) ?? [];
      const hasDrift = reqDrifts.length > 0;
      const driftReason = summarizeRuleDriftReason(reqDrifts);
      const meta = asRecord(req.metadataJson);
      const refTables = asStringArray(meta.referencedTables);
      const refViews = asStringArray(meta.referencedViews);
      const matchedEntityId =
        entityIdByName.get((refTables[0] ?? refViews[0] ?? '').toLowerCase()) ?? null;

      const rule = await upsertRule({
        code: req.code,
        name: req.title,
        description: req.description ?? req.title,
        expression: Array.isArray(req.acceptanceCriteriaJson)
          ? (req.acceptanceCriteriaJson as string[]).slice(0, 3).join(' ; ')
          : req.title,
        requirementId: req.id,
        entityId: matchedEntityId,
        sourceType: req.sourceType === 'OPENAPI_SPEC' ? 'OPENAPI_SPEC' : 'REQUIREMENT_DOC',
        trustLevel: 'HIGH',
        modelSide: 'EXPECTED',
        approvalStatus: req.priority === 'P0' && !hasDrift ? 'APPROVED' : 'PENDING_REVIEW',
        driftStatus: hasDrift ? 'DRIFT_DETECTED' : 'IN_SYNC',
        confidence: hasDrift ? 0.95 : 0.9,
        metadataJson: {
          sourceUri: req.sourceUri,
          priority: req.priority,
          drifts: reqDrifts,
          ...(driftReason ? { driftReason } : {}),
          referencedEndpoints: meta.referencedEndpoints ?? [],
          referencedTables: refTables,
          referencedViews: refViews,
        },
      });
      persistedExpectedRules.push(rule);

      for (const tbl of [...refTables, ...refViews]) {
        expectedRuleByArtifact.set(tbl.toLowerCase(), rule);
      }
      if (Array.isArray(meta.endpointRefs)) {
        for (const ep of meta.endpointRefs) {
          const rec = asRecord(ep);
          if (typeof rec.path === 'string') {
            expectedRuleByArtifact.set(normalizeRoutePathForDrift(rec.path), rule);
          }
        }
      }
    }

    // 5b. Persist EXPECTED BusinessRules from TargetProfile governance settings:
    // - Read-only database oracle policies (`PROF-DBRO-*`)
    // - Blocked sensitive/destructive mutation path policies (`PROF-BLOCKED-PATHS`)
    // Profile policies carry `confidence: 1.0`, `trustLevel: HIGH`, and `approvalStatus: APPROVED`.
    if (targetProfile) {
      for (const dbOracle of targetProfile.databases) {
        if (dbOracle.readOnly) {
          const rule = await upsertRule({
            code: makeStableCode('PROF-DBRO', dbOracle.id),
            name: `Read-only database oracle policy: ${dbOracle.name}`,
            description: `TargetProfile requires strictly read-only SQL access on ${dbOracle.name} (${dbOracle.dialect})`,
            expression: `sql.mode == 'READ_ONLY' && allowedTables(${(dbOracle.allowedTables ?? []).join(',')})`,
            sourceType: 'POLICY_SPEC',
            trustLevel: 'HIGH',
            modelSide: 'EXPECTED',
            approvalStatus: 'APPROVED',
            driftStatus: 'IN_SYNC',
            confidence: 1.0,
            metadataJson: {
              category: 'INVARIANT',
              databaseId: dbOracle.id,
              dialect: dbOracle.dialect,
              allowedTables: dbOracle.allowedTables ?? [],
            },
          });
          persistedExpectedRules.push(rule);
          totalInvariants += 1;
        }
      }

      if (targetProfile.policies.blockedPaths.length > 0) {
        const rule = await upsertRule({
          code: 'PROF-BLOCKED-PATHS',
          name: 'Blocked mutation/sensitive paths policy',
          description: `TargetProfile forbids automated tests from calling blocked paths: ${targetProfile.policies.blockedPaths.join(', ')}`,
          expression: `path NOT IN [${targetProfile.policies.blockedPaths.join(', ')}]`,
          sourceType: 'POLICY_SPEC',
          trustLevel: 'HIGH',
          modelSide: 'EXPECTED',
          approvalStatus: 'APPROVED',
          driftStatus: 'IN_SYNC',
          confidence: 1.0,
          metadataJson: {
            category: 'INVARIANT',
            blockedPaths: targetProfile.policies.blockedPaths,
          },
        });
        persistedExpectedRules.push(rule);
        totalInvariants += 1;
      }
    }

    // 5c. Persist dedicated EXPECTED Drift Rules for any detected specification drift
    // not already anchored to a standalone Requirement rule, storing concise bilingual
    // Chinese+English `driftReason` directly in `metadataJson`.
    for (const drift of drifts) {
      const alreadyCaptured = persistedExpectedRules.some(
        (r) => r.code === drift.ruleCode && r.driftStatus === 'DRIFT_DETECTED',
      );
      if (!alreadyCaptured) {
        const driftReason = drift.driftReason ?? formatBilingualDriftReason(drift);
        const driftRule = await upsertRule({
          code: makeStableCode('DRIFT', `${drift.ruleCode}_${drift.expectedArtifact}`),
          name: `Expected-vs-Actual Drift: ${drift.expectedArtifact}`,
          description: drift.evidence,
          expression: `expected(${drift.expectedArtifact}) == actual(${drift.actualState})`,
          sourceType: 'REQUIREMENT_DOC',
          trustLevel: 'HIGH',
          modelSide: 'EXPECTED',
          approvalStatus: 'PENDING_REVIEW',
          driftStatus: 'DRIFT_DETECTED',
          confidence: 0.95,
          metadataJson: {
            driftKind: drift.driftKind,
            expectedArtifact: drift.expectedArtifact,
            actualState: drift.actualState,
            sourceUri: drift.sourceUri,
            evidence: drift.evidence,
            driftReason,
          },
        });
        persistedExpectedRules.push(driftRule);
      }
    }

    // 5d. Persist ACTUAL BusinessRules from DB Schema (UNIQUE KEY constraints & AI safe views).
    // Trust-hierarchy rule: ACTUAL schema rules are linked to any matching EXPECTED counterpart
    // (`trustLevel: MEDIUM`), or flagged `PENDING_CONFIRMATION` until human review approves them.
    for (const tblNode of tableNodes) {
      const props = asRecord(tblNode.propertiesJson);
      const uniqueKeys = Array.isArray(props.uniqueKeys)
        ? (props.uniqueKeys as Array<{ name?: string; columns?: string[] }>)
        : [];
      const entityId = entityIdByName.get(tblNode.key.toLowerCase()) ?? null;
      const counterpart = expectedRuleByArtifact.get(tblNode.key.toLowerCase());

      // Emit one ACTUAL BusinessRule per SQL UNIQUE KEY constraint so regression tests
      // can verify duplicate-key rejection on critical business identifiers.
      for (const uk of uniqueKeys) {
        if (!uk.columns || uk.columns.length === 0) continue;
        const ruleCode = makeStableCode('ACT-UK', `${tblNode.key}_${uk.name ?? uk.columns.join('_')}`);
        const rule = await upsertRule({
          code: ruleCode,
          name: `DB Unique Constraint: ${tblNode.key}.${uk.name ?? 'uk'}`,
          description: `Database schema enforces uniqueness on ${tblNode.key}(${uk.columns.join(', ')})`,
          expression: `UNIQUE(${tblNode.key}: ${uk.columns.join(', ')})`,
          entityId,
          sourceType: 'DB_SCHEMA',
          trustLevel: counterpart ? 'MEDIUM' : 'PENDING_CONFIRMATION',
          modelSide: 'ACTUAL',
          approvalStatus: 'PENDING_REVIEW',
          driftStatus: 'IN_SYNC',
          confidence: 0.85,
          counterpartRuleId: counterpart?.id ?? null,
          metadataJson: {
            category: 'INVARIANT',
            tableName: tblNode.key,
            constraintName: uk.name,
            columns: uk.columns,
            filePath: tblNode.filePath,
          },
        });
        persistedActualRules.push(rule);
      }
    }

    for (const viewNode of viewNodes) {
      const props = asRecord(viewNode.propertiesJson);
      const isAiSafeView = Boolean(props.isAiSafeView);
      const permHints = asStringArray(props.permissionHints);
      const counterpart = expectedRuleByArtifact.get(viewNode.key.toLowerCase());

      const rule = await upsertRule({
        code: makeStableCode('ACT-VIEW', viewNode.key),
        name: isAiSafeView
          ? `AI Safe View Contract: ${viewNode.key}`
          : `SQL View Contract: ${viewNode.key}`,
        description: `Actual SQL view ${viewNode.key} reads from [${asStringArray(props.baseTables).join(', ')}]${permHints.length > 0 ? ` with sensitive permission hints [${permHints.join(', ')}]` : ''}`,
        expression: `VIEW(${viewNode.key}) READ_ONLY`,
        entityId: entityIdByName.get(viewNode.key.toLowerCase()) ?? null,
        sourceType: 'DB_SCHEMA',
        trustLevel: counterpart ? 'MEDIUM' : 'PENDING_CONFIRMATION',
        modelSide: 'ACTUAL',
        approvalStatus: 'PENDING_REVIEW',
        driftStatus: 'IN_SYNC',
        confidence: 0.85,
        counterpartRuleId: counterpart?.id ?? null,
        metadataJson: {
          category: 'INVARIANT',
          viewName: viewNode.key,
          isAiSafeView,
          baseTables: props.baseTables ?? [],
          permissionHints: permHints,
          filePath: viewNode.filePath,
        },
      });
      persistedActualRules.push(rule);
    }

    // 5e. Persist ACTUAL BusinessRules from Code Controllers (RBAC guards & `@LuiReadTool`).
    // Unprotected public read endpoints are skipped to avoid noisy low-value rules.
    for (const apiNode of apiNodes) {
      const props = asRecord(apiNode.propertiesJson);
      const perms = asStringArray(props.permissions);
      const isAiTool = Boolean(props.luiReadTool);
      const routePath = typeof props.path === 'string' ? props.path : apiNode.key;
      if (perms.length === 0 && !isAiTool) continue;

      const counterpart = expectedRuleByArtifact.get(normalizeRoutePathForDrift(routePath));
      const rule = await upsertRule({
        code: makeStableCode('ACT-API', apiNode.key),
        name: isAiTool
          ? `AI Read Tool Whitelist: ${apiNode.key}`
          : `Endpoint Permission Guard: ${apiNode.key}`,
        description: isAiTool
          ? `Controller exposes ${apiNode.key} as a @LuiReadTool read-only endpoint`
          : `Controller enforces permissions [${perms.join(', ')}] on ${apiNode.key}`,
        expression: isAiTool
          ? `LuiReadTool(${apiNode.key}) && readonly == true`
          : `hasPermission(${perms.join(' | ')}) -> allow(${apiNode.key})`,
        sourceType: 'CODE_STATIC',
        trustLevel: counterpart ? 'MEDIUM' : 'PENDING_CONFIRMATION',
        modelSide: 'ACTUAL',
        approvalStatus: 'PENDING_REVIEW',
        driftStatus: 'IN_SYNC',
        confidence: 0.8,
        counterpartRuleId: counterpart?.id ?? null,
        metadataJson: {
          endpoint: apiNode.key,
          path: routePath,
          permissions: perms,
          luiReadTool: isAiTool,
          filePath: apiNode.filePath,
        },
      });
      persistedActualRules.push(rule);
    }

    // Mirror BusinessRule nodes into KnowledgeGraph for semantic search & impact radius
    const ruleGraphNodes: KnowledgeNodeInput[] = [
      ...persistedExpectedRules,
      ...persistedActualRules,
    ].map((r) => {
      const rMeta = asRecord(r.metadataJson);
      const driftReason = typeof rMeta.driftReason === 'string' ? rMeta.driftReason : undefined;
      return {
        nodeType: 'BUSINESS_RULE',
        key: `${r.modelSide}:${r.code}`,
        label: r.name,
        summary: r.description ?? r.name,
        propertiesJson: {
          ruleId: r.id,
          code: r.code,
          modelSide: r.modelSide,
          trustLevel: r.trustLevel,
          approvalStatus: r.approvalStatus,
          driftStatus: r.driftStatus,
          ...(driftReason ? { driftReason } : {}),
        },
      };
    });

    if (ruleGraphNodes.length > 0) {
      await this.graphService.upsertNodes(projectId, null, ruleGraphNodes);
    }

    // Query authoritative final counts directly from PostgreSQL so summary KPIs
    // match what Console Web and Release Gate queries observe immediately after modeling.
    const [
      entityCount,
      stateMachineCount,
      policyCount,
      expectedRuleCount,
      actualRuleCount,
      driftedRuleCount,
      featureCount,
    ] = await Promise.all([
      this.db.businessEntity.count({ where: { projectId } }),
      this.db.stateMachine.count({ where: { projectId } }),
      this.db.permissionPolicy.count({ where: { projectId } }),
      this.db.businessRule.count({ where: { projectId, modelSide: 'EXPECTED' } }),
      this.db.businessRule.count({ where: { projectId, modelSide: 'ACTUAL' } }),
      this.db.businessRule.count({
        where: { projectId, driftStatus: { not: 'IN_SYNC' } },
      }),
      this.db.feature.count({ where: { projectId } }),
    ]);

    return {
      projectId,
      entities: entityCount,
      stateMachines: stateMachineCount,
      permissionPolicies: policyCount,
      actions: actionCatalog.length,
      invariants: totalInvariants,
      expectedRules: expectedRuleCount,
      actualRules: actualRuleCount,
      driftCount: Math.max(drifts.length, driftedRuleCount),
      features: featureCount || existingFeatures.length,
      drifts,
      actionCatalog: actionCatalog.slice(0, 200),
      builtAt: new Date().toISOString(),
    };
  }

  /**
   * Approves a BusinessRule, promotes its trust level to HIGH, records approver audit metadata,
   * and increments its version safely respecting `(projectId, code, modelSide, version)` uniqueness.
   */
  async approveBusinessRule(ruleId: string, approvedBy: string): Promise<BusinessRule> {
    const existing = await this.db.businessRule.findUnique({
      where: { id: ruleId },
    });
    if (!existing) {
      throw new Error(`BusinessRule not found: ${ruleId}`);
    }

    // Compute strictly monotonic next version across all historical rows for `(code, modelSide)`
    // so the composite unique index `@@unique([projectId, code, modelSide, version])` never collides.
    const latestForCode = await this.db.businessRule.findFirst({
      where: {
        projectId: existing.projectId,
        code: existing.code,
        modelSide: existing.modelSide,
      },
      orderBy: { version: 'desc' },
      select: { version: true },
    });
    const nextVersion = Math.max(existing.version, latestForCode?.version ?? existing.version) + 1;

    // Preserve existing rule metadata (including `driftReason` / `drifts`) while appending approval audit trail
    const currentMeta = asRecord(existing.metadataJson);
    const updatedMeta = {
      ...currentMeta,
      approvedBy,
      approvedAt: new Date().toISOString(),
      previousVersion: existing.version,
    };

    const updated = await this.db.businessRule.update({
      where: { id: ruleId },
      data: {
        approvalStatus: 'APPROVED',
        trustLevel: 'HIGH',
        version: nextVersion,
        metadataJson: updatedMeta as Prisma.InputJsonValue,
      },
    });

    // Keep KnowledgeGraph mirror node synchronized
    await this.graphService.upsertNodes(existing.projectId, null, [
      {
        nodeType: 'BUSINESS_RULE',
        key: `${updated.modelSide}:${updated.code}`,
        label: updated.name,
        summary: updated.description ?? updated.name,
        propertiesJson: {
          ruleId: updated.id,
          code: updated.code,
          modelSide: updated.modelSide,
          trustLevel: updated.trustLevel,
          approvalStatus: updated.approvalStatus,
          driftStatus: updated.driftStatus,
          approvedBy,
          version: updated.version,
        },
      },
    ]);

    return updated;
  }
}
