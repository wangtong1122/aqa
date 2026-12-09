/**
 * @module @aqa/fixture-factory
 *
 * Deterministic test-data fixture dependency resolver, provisioner, and
 * reverse-order (LIFO) cleanup orchestrator.
 *
 * Key guarantees:
 * 1. **Topological Ordering & Cycle Detection**: Parses `${fixture.<id>...}`
 *    template references and explicit `$dependsOn` hints to construct a DAG,
 *    throwing `FixtureCycleError` if any circular reference exists.
 * 2. **Transactional Rollback**: If fixture #k fails during provisioning,
 *    fixtures #k-1..#0 are automatically rolled back in strict reverse order.
 * 3. **LIFO Teardown**: `cleanupFixtures` always tears down child records
 *    before parent records to satisfy foreign-key constraints.
 */
import { randomUUID } from 'node:crypto';
import type { TestFixtureSpec } from '@aqa/test-dsl';

/**
 * Thrown when fixture declarations contain a circular dependency chain
 * (e.g., `fixtureA -> fixtureB -> fixtureA`).
 */
export class FixtureCycleError extends Error {
  /** Machine-readable error code. */
  public readonly code = 'FIXTURE_DEPENDENCY_CYCLE' as const;
  /** Ordered list of fixture IDs forming the detected cycle. */
  public readonly cycle: string[];

  constructor(cycle: string[]) {
    super(`Circular fixture dependency detected: ${cycle.join(' -> ')}`);
    this.name = 'FixtureCycleError';
    this.cycle = cycle;
  }
}

/**
 * Thrown when a fixture provider fails during materialization after rolling
 * back any previously provisioned sibling fixtures.
 */
export class FixtureProvisionError extends Error {
  /** Machine-readable error code. */
  public readonly code = 'FIXTURE_PROVISION_ERROR' as const;
  /** Identifier of the fixture that failed to provision. */
  public readonly fixtureId: string;

  constructor(fixtureId: string, message: string) {
    super(`Failed to provision fixture '${fixtureId}': ${message}`);
    this.name = 'FixtureProvisionError';
    this.fixtureId = fixtureId;
  }
}

/**
 * Runtime context passed into `FixtureFactory.provisionFixtures` and custom
 * provider callbacks so fixtures can read and publish execution variables.
 */
export interface FixtureExecutionContext {
  /** Optional parent test run identifier. */
  runId?: string;
  /** Optional parent project identifier. */
  projectId?: string;
  /** Execution variable map/object updated with `fixture` / `fixtures` entries. */
  variables?: Map<string, unknown> | Record<string, unknown>;
  /** Arbitrary runner metadata passed through to providers. */
  metadata?: Record<string, unknown>;
}

/**
 * Materialized fixture instance tracked for downstream interpolation and LIFO cleanup.
 */
export interface ProvisionedFixture {
  /** Unique fixture identifier declared in Test DSL. */
  id: string;
  /** Fixture provider category (`entity`, `user`, `db-seed`, etc.). */
  type: string;
  /** Lifecycle scope determining when teardown should occur. */
  scope: 'test' | 'suite' | 'run';
  /** Whether this fixture should be torn down during `cleanupFixtures`. */
  cleanup: boolean;
  /** Materialized entity attributes exposed as `${fixture.<id>.<field>}`. */
  data: Record<string, unknown>;
  /** ISO-8601 provisioning timestamp. */
  provisionedAt: string;
  /** Optional provider-supplied asynchronous teardown callback. */
  cleanupHandler?: () => Promise<void>;
  /** Optional provider metadata for audit logging. */
  metadata?: Record<string, unknown>;
}

/**
 * Pluggable provider function responsible for materializing a specific fixture
 * `type` (e.g., creating an isolated entity via API or deterministic stub).
 */
export type FixtureProvider = (
  fixture: TestFixtureSpec,
  resolvedData: Record<string, unknown>,
  context: FixtureExecutionContext
) => Promise<{
  data: Record<string, unknown>;
  cleanup?: () => Promise<void>;
  metadata?: Record<string, unknown>;
}>;

/**
 * Aggregated result returned by `FixtureFactory.cleanupFixtures`.
 */
export interface FixtureCleanupResult {
  /** IDs of fixtures whose cleanup succeeded (in LIFO order). */
  cleanedIds: string[];
  /** IDs of fixtures skipped because `cleanup: false`. */
  skippedIds: string[];
  /** Non-fatal cleanup errors captured so remaining fixtures still attempt teardown. */
  errors: Array<{ fixtureId: string; message: string }>;
}

/** Matches `${fixture.<id>...}` or `${fixtures.<id>...}` dependency expressions. */
const FIXTURE_REF_REGEX =
  /\$\{(?:fixtures?)\.([a-zA-Z_][a-zA-Z0-9_-]*)(?:\.[^}]*)?\}/g;
/** Matches a standalone template expression where raw non-string types should be preserved. */
const EXACT_TEMPLATE_REGEX =
  /^\$\{([a-zA-Z_][a-zA-Z0-9_.-]*(?:\[\d+\][a-zA-Z0-9_.-]*)*)\}$/;
/** Matches embedded template tokens inside larger strings. */
const INLINE_TEMPLATE_REGEX =
  /\$\{([a-zA-Z_][a-zA-Z0-9_.-]*(?:\[\d+\][a-zA-Z0-9_.-]*)*)\}/g;

/**
 * Recursively scans a fixture's `source` and `data` definitions to discover
 * all upstream fixture IDs referenced via `${fixture.<id>...}` or `$dependsOn`.
 */
function extractFixtureDependencies(
  fixture: TestFixtureSpec,
  knownIds: ReadonlySet<string>
): string[] {
  const deps = new Set<string>();

  const scan = (val: unknown) => {
    if (typeof val === 'string') {
      FIXTURE_REF_REGEX.lastIndex = 0;
      let match: RegExpExecArray | null;
      while ((match = FIXTURE_REF_REGEX.exec(val)) !== null) {
        const refId = match[1];
        if (knownIds.has(refId)) {
          deps.add(refId);
        }
      }
    } else if (Array.isArray(val)) {
      for (const item of val) scan(item);
    } else if (val !== null && typeof val === 'object') {
      for (const [k, v] of Object.entries(val as Record<string, unknown>)) {
        // Support explicit `$dependsOn: ['parentFixtureId']` ordering hints
        if (k === '$dependsOn' && Array.isArray(v)) {
          for (const d of v) {
            if (typeof d === 'string' && knownIds.has(d)) {
              deps.add(d);
            }
          }
        } else {
          scan(v);
        }
      }
    }
  };

  if (fixture.source) {
    scan(fixture.source);
  }
  scan(fixture.data);

  return Array.from(deps);
}

/**
 * Resolves a dot/bracket property path (plus built-in `${uuid}` and `${now}`
 * helpers) against the active fixture variable scope.
 */
function resolvePath(
  pathExpr: string,
  root: Record<string, unknown>
): { found: boolean; value: unknown } {
  if (pathExpr === 'uuid') {
    return { found: true, value: randomUUID() };
  }
  if (pathExpr === 'now') {
    return { found: true, value: new Date().toISOString() };
  }
  const segments = pathExpr
    .replace(/\[(\d+)\]/g, '.$1')
    .split('.')
    .filter(Boolean);
  let cur: unknown = root;
  for (const seg of segments) {
    if (cur === null || cur === undefined) {
      return { found: false, value: undefined };
    }
    if (Array.isArray(cur)) {
      const idx = Number(seg);
      if (!Number.isInteger(idx) || idx < 0 || idx >= cur.length) {
        return { found: false, value: undefined };
      }
      cur = cur[idx];
    } else if (typeof cur === 'object') {
      const rec = cur as Record<string, unknown>;
      if (!Object.prototype.hasOwnProperty.call(rec, seg)) {
        return { found: false, value: undefined };
      }
      cur = rec[seg];
    } else {
      return { found: false, value: undefined };
    }
  }
  return { found: true, value: cur };
}

/**
 * Recursively interpolates `${...}` placeholders inside fixture `data` while
 * stripping control keys (`$dependsOn`) and preserving native types for exact matches.
 */
function interpolateValue<T>(value: T, scope: Record<string, unknown>): T {
  const walk = (input: unknown): unknown => {
    if (typeof input === 'string') {
      const exact = EXACT_TEMPLATE_REGEX.exec(input);
      if (exact) {
        const res = resolvePath(exact[1], scope);
        return res.found ? res.value : input;
      }
      INLINE_TEMPLATE_REGEX.lastIndex = 0;
      return input.replace(INLINE_TEMPLATE_REGEX, (full, expr: string) => {
        const res = resolvePath(expr, scope);
        if (!res.found) return full;
        if (res.value === null || res.value === undefined) return '';
        return typeof res.value === 'object'
          ? JSON.stringify(res.value)
          : String(res.value);
      });
    }
    if (Array.isArray(input)) {
      return input.map((item) => walk(item));
    }
    if (input !== null && typeof input === 'object') {
      const out: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(input as Record<string, unknown>)) {
        // Strip internal DAG-ordering directives before passing payload to providers
        if (k === '$dependsOn') continue;
        out[k] = walk(v);
      }
      return out;
    }
    return input;
  };
  return walk(value) as T;
}

/**
 * Orchestrates dependency-ordered provisioning and reverse-order cleanup for
 * Test DSL fixture specifications.
 */
export class FixtureFactory {
  private readonly providers = new Map<string, FixtureProvider>();

  /**
   * Registers a custom materialization provider for a given fixture `type`.
   * Unregistered fixture types fall back to a deterministic in-memory stub.
   */
  registerProvider(type: string, provider: FixtureProvider): void {
    this.providers.set(type, provider);
  }

  /**
   * Topologically sorts fixtures respecting `${fixture.<id>...}` references and
   * `$dependsOn` hints using 3-color DFS (`0=unvisited, 1=visiting, 2=visited`).
   *
   * @param fixtures Unordered fixture specifications from a Test DSL document.
   * @returns Dependency-ordered list where every parent precedes its dependents.
   * @throws {FixtureCycleError} If any cycle is encountered on the DFS recursion stack.
   */
  resolveDependencyOrder(
    fixtures: readonly TestFixtureSpec[]
  ): TestFixtureSpec[] {
    const byId = new Map<string, TestFixtureSpec>();
    for (const fx of fixtures) {
      byId.set(fx.id, fx);
    }
    const knownIds = new Set(byId.keys());
    const depsMap = new Map<string, string[]>();
    for (const fx of fixtures) {
      depsMap.set(fx.id, extractFixtureDependencies(fx, knownIds));
    }

    // 3-color DFS state: 0 = unvisited, 1 = on active recursion stack, 2 = finalized
    const state = new Map<string, 0 | 1 | 2>();
    const ordered: TestFixtureSpec[] = [];
    const stack: string[] = [];

    const visit = (id: string) => {
      const st = state.get(id) ?? 0;
      if (st === 2) return;
      if (st === 1) {
        const cycleStart = stack.indexOf(id);
        const cycle = [...stack.slice(cycleStart), id];
        throw new FixtureCycleError(cycle);
      }
      state.set(id, 1);
      stack.push(id);

      const deps = depsMap.get(id) ?? [];
      for (const depId of deps) {
        visit(depId);
      }

      stack.pop();
      state.set(id, 2);
      const spec = byId.get(id);
      if (spec) ordered.push(spec);
    };

    for (const fx of fixtures) {
      visit(fx.id);
    }

    return ordered;
  }

  /**
   * Provisions all declared fixtures in topological order, publishing each
   * fixture's resolved data into `context.variables.fixture.<id>` immediately
   * so downstream fixtures can interpolate parent IDs.
   *
   * Automatically rolls back any already-provisioned fixtures in reverse order
   * if an error occurs mid-flight.
   */
  async provisionFixtures(
    fixtures: readonly TestFixtureSpec[],
    context: FixtureExecutionContext = {}
  ): Promise<ProvisionedFixture[]> {
    const ordered = this.resolveDependencyOrder(fixtures);
    const provisioned: ProvisionedFixture[] = [];

    const baseVars: Record<string, unknown> =
      context.variables instanceof Map
        ? Object.fromEntries(context.variables.entries())
        : { ...(context.variables ?? {}) };

    const fixtureDataMap: Record<string, unknown> = {
      ...(typeof baseVars.fixture === 'object' && baseVars.fixture !== null
        ? (baseVars.fixture as Record<string, unknown>)
        : {}),
    };

    try {
      for (const spec of ordered) {
        const scope: Record<string, unknown> = {
          ...baseVars,
          fixture: fixtureDataMap,
          fixtures: fixtureDataMap,
        };
        const resolvedData = interpolateValue(spec.data ?? {}, scope);
        const provider = this.providers.get(spec.type);

        let finalData: Record<string, unknown>;
        let cleanupHandler: (() => Promise<void>) | undefined;
        let metadata: Record<string, unknown> | undefined;

        if (provider) {
          const result = await provider(spec, resolvedData, context);
          finalData = result.data;
          cleanupHandler = result.cleanup;
          metadata = result.metadata;
        } else {
          // Default deterministic in-memory fixture materializer for unit/offline tests
          finalData = {
            id:
              typeof resolvedData.id === 'string'
                ? resolvedData.id
                : `${spec.id}_${randomUUID().slice(0, 8)}`,
            ...resolvedData,
          };
        }

        const record: ProvisionedFixture = {
          id: spec.id,
          type: spec.type,
          scope: spec.scope ?? 'test',
          cleanup: spec.cleanup ?? true,
          data: finalData,
          provisionedAt: new Date().toISOString(),
          cleanupHandler,
          metadata,
        };

        provisioned.push(record);
        fixtureDataMap[spec.id] = finalData;

        // Publish updated fixture namespace into execution context for both singular & plural aliases
        if (context.variables instanceof Map) {
          context.variables.set('fixture', { ...fixtureDataMap });
          context.variables.set('fixtures', { ...fixtureDataMap });
        } else if (context.variables) {
          context.variables.fixture = { ...fixtureDataMap };
          context.variables.fixtures = { ...fixtureDataMap };
        }
      }
    } catch (err) {
      // Reverse-order rollback of already-provisioned fixtures prevents orphaned test records
      if (provisioned.length > 0) {
        await this.cleanupFixtures(provisioned, context);
      }
      if (err instanceof FixtureProvisionError || err instanceof FixtureCycleError) {
        throw err;
      }
      throw new FixtureProvisionError(
        ordered[provisioned.length]?.id ?? 'unknown',
        err instanceof Error ? err.message : String(err)
      );
    }

    return provisioned;
  }

  /**
   * Cleans up provisioned fixtures in strict reverse (LIFO) order so dependent
   * child records are always deleted before their parent records.
   *
   * Cleanup errors are collected rather than short-circuiting so remaining
   * parent resources still receive best-effort teardown.
   */
  async cleanupFixtures(
    provisioned: readonly ProvisionedFixture[],
    _context: FixtureExecutionContext = {}
  ): Promise<FixtureCleanupResult> {
    const cleanedIds: string[] = [];
    const skippedIds: string[] = [];
    const errors: Array<{ fixtureId: string; message: string }> = [];

    for (let i = provisioned.length - 1; i >= 0; i -= 1) {
      const fx = provisioned[i];
      if (!fx.cleanup) {
        skippedIds.push(fx.id);
        continue;
      }
      try {
        if (fx.cleanupHandler) {
          await fx.cleanupHandler();
        }
        cleanedIds.push(fx.id);
      } catch (err) {
        errors.push({
          fixtureId: fx.id,
          message: err instanceof Error ? err.message : String(err),
        });
      }
    }

    return { cleanedIds, skippedIds, errors };
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/fixture-factory' as const;
