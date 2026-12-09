import type { DriftEvidenceItem } from './types';

/**
 * Expected artifact references extracted from a single requirement document or OpenAPI spec.
 * Fed into {@link detectExpectedVsActualDrift} as the authoritative `EXPECTED` side.
 */
export interface ExpectedReferenceSpec {
  code: string;
  name: string;
  sourceUri?: string | null;
  endpoints: Array<{ method?: string; path: string; markedRetired?: boolean; context?: string }>;
  tables: Array<{ name: string; markedRetired?: boolean; context?: string }>;
  views: Array<{ name: string; markedRetired?: boolean; context?: string }>;
}

/**
 * Observed implementation inventory harvested from live Spring/NestJS controllers and
 * SQL/Prisma DDL. Fed into {@link detectExpectedVsActualDrift} as the `ACTUAL` side.
 */
export interface ActualInventorySpec {
  endpoints: Array<{ method: string; path: string; fullKey: string; permissions?: string[] }>;
  tables: string[];
  views: string[];
}

/**
 * Normalizes an API route path for drift comparison by stripping HTTP method prefixes,
 * origins, query strings, and unifying `{id}` / `:id` placeholders into `:param`.
 */
export function normalizeRoutePathForDrift(raw: string): string {
  const withoutMethod = raw.replace(/^(GET|POST|PUT|DELETE|PATCH|ALL):/i, '').trim();
  return withoutMethod
    .replace(/^https?:\/\/[^/]+/i, '')
    .split('?')[0]
    .replace(/\{[^}]+\}/g, ':param')
    .replace(/:[a-zA-Z0-9_]+/g, ':param')
    .replace(/\/+/g, '/')
    .replace(/\/$/, '')
    .toLowerCase();
}

/**
 * Formats a concise, actionable bilingual (Chinese + English) `driftReason` string
 * tailored to each {@link DriftEvidenceItem.driftKind} for persistence in
 * `BusinessRule.metadataJson.driftReason` and display in Cockpit/Reports.
 */
export function formatBilingualDriftReason(
  drift: Pick<DriftEvidenceItem, 'driftKind' | 'expectedArtifact' | 'actualState' | 'sourceUri'>,
): string {
  const artifact = drift.expectedArtifact;
  const actual = drift.actualState;
  const srcSuffix = drift.sourceUri ? `（来源: ${drift.sourceUri}）` : '';

  switch (drift.driftKind) {
    case 'MISSING_ENDPOINT_IN_ACTUAL':
      return `文档声明接口 ${artifact}${srcSuffix} 在实际控制器代码中未实现（${actual}），请确认接口是否已下线或补齐后端路由 / Documented endpoint ${artifact} is missing in actual controllers (${actual}); confirm deprecation or implement the route.`;
    case 'RETIRED_ENDPOINT_STILL_EXPOSED':
      return `文档已标记接口 ${artifact}${srcSuffix} 下线，但实际控制器仍暴露（${actual}），请及时下线冗余接口或更新文档 / Endpoint ${artifact} is marked retired in docs yet still exposed (${actual}); remove the route or update specification.`;
    case 'MISSING_VIEW_IN_ACTUAL':
      return `文档引用视图 ${artifact}${srcSuffix} 在实际 SQL Schema 中缺失，请核对视图是否已下线或补建安全视图 / Documented SQL view ${artifact} is absent in actual schema; verify removal or recreate the view.`;
    case 'MISSING_TABLE_IN_ACTUAL':
      return `文档引用数据表 ${artifact}${srcSuffix} 在实际数据库 Schema 中不存在，请同步设计文档或核查迁移脚本 / Documented table ${artifact} is missing in actual DB schema; sync docs or verify migrations.`;
    case 'RETIRED_ENTITY_REFERENCED':
      return `规则仍引用已下线或变更的数据对象 ${artifact}${srcSuffix}（${actual}），请清理过期引用并更新回归断言 / Rule references retired or altered entity ${artifact} (${actual}); remove stale references and refresh regression assertions.`;
    case 'PERMISSION_GUARD_MISMATCH':
      return `接口权限守卫与预期规范不一致（${artifact} -> ${actual}），请核验 RBAC 策略 / Permission guard deviates from expected policy (${artifact} -> ${actual}); verify RBAC configuration.`;
    case 'CONSTRAINT_MISMATCH':
      return `数据约束与预期规范不一致（${artifact} -> ${actual}），请对齐数据库与文档约束 / Schema constraint deviates from specification (${artifact} -> ${actual}); align DB and spec constraints.`;
  }
}

/**
 * Matches a documented expected endpoint against the actual controller inventory using
 * normalized path equality / suffix matching plus optional HTTP verb verification.
 */
function findMatchingActualEndpoint(
  expectedPath: string,
  expectedMethod: string | undefined,
  actualEndpoints: ActualInventorySpec['endpoints'],
): ActualInventorySpec['endpoints'][number] | undefined {
  const normExpected = normalizeRoutePathForDrift(expectedPath);
  if (!normExpected || normExpected === '/') return undefined;

  return actualEndpoints.find((act) => {
    const normActual = normalizeRoutePathForDrift(act.path);
    const pathMatches =
      normActual === normExpected ||
      normActual.endsWith(normExpected) ||
      normExpected.endsWith(normActual);
    if (!pathMatches) return false;
    if (expectedMethod && act.method && act.method !== 'ALL') {
      return act.method.toUpperCase() === expectedMethod.toUpperCase();
    }
    return true;
  });
}

/**
 * Pure Expected-vs-Actual drift detector comparing documented endpoints, views,
 * and tables in `EXPECTED` requirements/docs against `ACTUAL` discovered controllers/schema.
 *
 * Two-pass algorithm:
 * 1. Pass 1 builds global maps of artifacts explicitly marked retired/deprecated anywhere
 *    in the documentation set so cross-document stale references are diagnosed accurately.
 * 2. Pass 2 compares each requirement's endpoints, views, and tables against `actual`,
 *    emitting deduplicated {@link DriftEvidenceItem}s with bilingual `driftReason` text.
 */
export function detectExpectedVsActualDrift(
  expectedSpecs: ExpectedReferenceSpec[],
  actual: ActualInventorySpec,
): DriftEvidenceItem[] {
  const drifts: DriftEvidenceItem[] = [];
  const seenDriftKeys = new Set<string>();

  const actualTableSet = new Set(actual.tables.map((t) => t.toLowerCase()));
  const actualViewSet = new Set(actual.views.map((v) => v.toLowerCase()));

  // Pass 1: Track artifacts explicitly documented as retired anywhere in docs
  const retiredEntityNotes = new Map<string, string>();
  const retiredEndpointNotes = new Map<string, string>();

  for (const spec of expectedSpecs) {
    for (const v of spec.views) {
      if (v.markedRetired) {
        retiredEntityNotes.set(v.name.toLowerCase(), spec.sourceUri ?? spec.code);
      }
    }
    for (const t of spec.tables) {
      if (t.markedRetired) {
        retiredEntityNotes.set(t.name.toLowerCase(), spec.sourceUri ?? spec.code);
      }
    }
    for (const ep of spec.endpoints) {
      if (ep.markedRetired) {
        retiredEndpointNotes.set(normalizeRoutePathForDrift(ep.path), spec.sourceUri ?? spec.code);
      }
    }
  }

  /** Helper that attaches bilingual `driftReason` and pushes a deduplicated drift item. */
  const recordDrift = (
    dedupKey: string,
    item: Omit<DriftEvidenceItem, 'driftReason'>,
  ): void => {
    if (seenDriftKeys.has(dedupKey)) return;
    seenDriftKeys.add(dedupKey);
    drifts.push({
      ...item,
      driftReason: formatBilingualDriftReason(item),
    });
  };

  // Pass 2: Verify every documented endpoint, view, and table against actual code/schema
  for (const spec of expectedSpecs) {
    // 1. Check documented endpoints against actual controller routes
    for (const ep of spec.endpoints) {
      const normPath = normalizeRoutePathForDrift(ep.path);
      if (!normPath || normPath === '/') continue;

      const label = ep.method ? `${ep.method.toUpperCase()} ${ep.path}` : ep.path;
      const matched = findMatchingActualEndpoint(ep.path, ep.method, actual.endpoints);

      if (ep.markedRetired) {
        if (matched) {
          recordDrift(`${spec.code}::RETIRED_EP::${normPath}`, {
            ruleCode: spec.code,
            ruleName: spec.name,
            driftStatus: 'DRIFT_DETECTED',
            driftKind: 'RETIRED_ENDPOINT_STILL_EXPOSED',
            expectedArtifact: label,
            actualState: `Still exposed as ${matched.fullKey}`,
            sourceUri: spec.sourceUri,
            evidence: `Document (${spec.sourceUri ?? spec.code}) marks endpoint "${label}" as retired/deprecated, but controller still exposes "${matched.fullKey}".`,
          });
        }
      } else if (!matched && actual.endpoints.length > 0) {
        const retiredBy = retiredEndpointNotes.get(normPath);
        recordDrift(`${spec.code}::MISSING_EP::${normPath}`, {
          ruleCode: spec.code,
          ruleName: spec.name,
          driftStatus: 'DRIFT_DETECTED',
          driftKind: 'MISSING_ENDPOINT_IN_ACTUAL',
          expectedArtifact: label,
          actualState: retiredBy
            ? `Not found in actual controllers (marked retired in ${retiredBy})`
            : 'Not found in any actual controller',
          sourceUri: spec.sourceUri,
          evidence: `Expected endpoint "${label}" documented in "${spec.sourceUri ?? spec.code}" was not discovered among ${actual.endpoints.length} actual controller endpoints.`,
        });
      }
    }

    // 2. Check documented views (especially governed `v_ai_*` views) against actual SQL views
    for (const view of spec.views) {
      const lowerName = view.name.toLowerCase();
      const existsInActual = actualViewSet.has(lowerName);

      if (!view.markedRetired && !existsInActual && actual.views.length > 0) {
        const retiredDoc = retiredEntityNotes.get(lowerName);
        recordDrift(`${spec.code}::MISSING_VIEW::${lowerName}`, {
          ruleCode: spec.code,
          ruleName: spec.name,
          driftStatus: 'DRIFT_DETECTED',
          driftKind: retiredDoc ? 'RETIRED_ENTITY_REFERENCED' : 'MISSING_VIEW_IN_ACTUAL',
          expectedArtifact: view.name,
          actualState: retiredDoc
            ? `Retired/dropped (noted in ${retiredDoc}); active views: [${actual.views.join(', ')}]`
            : `Missing in actual SQL schema; active views: [${actual.views.join(', ')}]`,
          sourceUri: spec.sourceUri,
          evidence: `Document (${spec.sourceUri ?? spec.code}) references view "${view.name}", which does not exist in actual SQL views (${actual.views.join(', ')}).`,
        });
      } else if (view.markedRetired && existsInActual) {
        recordDrift(`${spec.code}::RETIRED_VIEW_EXISTS::${lowerName}`, {
          ruleCode: spec.code,
          ruleName: spec.name,
          driftStatus: 'DRIFT_DETECTED',
          driftKind: 'RETIRED_ENTITY_REFERENCED',
          expectedArtifact: view.name,
          actualState: `View "${view.name}" still exists in SQL schema`,
          sourceUri: spec.sourceUri,
          evidence: `Document (${spec.sourceUri ?? spec.code}) states view "${view.name}" is retired/removed, yet CREATE VIEW "${view.name}" still exists in actual SQL DDL.`,
        });
      }
    }

    // 3. Check documented tables against actual SQL/Prisma tables
    for (const table of spec.tables) {
      const lowerName = table.name.toLowerCase();
      const existsInActual = actualTableSet.has(lowerName);

      if (!table.markedRetired && !existsInActual && actual.tables.length > 0) {
        const retiredDoc = retiredEntityNotes.get(lowerName);
        recordDrift(`${spec.code}::MISSING_TABLE::${lowerName}`, {
          ruleCode: spec.code,
          ruleName: spec.name,
          driftStatus: 'DRIFT_DETECTED',
          driftKind: retiredDoc ? 'RETIRED_ENTITY_REFERENCED' : 'MISSING_TABLE_IN_ACTUAL',
          expectedArtifact: table.name,
          actualState: retiredDoc
            ? `Retired/dropped (noted in ${retiredDoc})`
            : 'Not found in actual SQL/Prisma schema',
          sourceUri: spec.sourceUri,
          evidence: `Document (${spec.sourceUri ?? spec.code}) references table "${table.name}", which is absent from actual discovered tables.`,
        });
      }
    }
  }

  return drifts;
}
