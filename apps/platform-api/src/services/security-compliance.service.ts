import {
  BadRequestException,
  Inject,
  Injectable,
  NotFoundException,
} from '@nestjs/common';
import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { ApiRunner } from '@aqa/api-runner';
import {
  prisma,
  type Defect,
  type Prisma,
  type SecurityAuditRun,
  type SecurityComplianceRule,
} from '@aqa/database';
import { DatabaseRunner } from '@aqa/database-runner';
import { QualityEvolutionEngine } from '@aqa/engine-evolution';
import { PolicyEngine } from '@aqa/policy-engine';
import type { ActorSession } from '@aqa/runner-sdk';
import {
  BUILTIN_SECURITY_COMPLIANCE_RULES,
  runCorporateSecurityAudit,
  type CorporateComplianceRuleDefinition,
  type CorporateSecurityFinding,
  type ReadOnlyDbQueryFn,
} from '@aqa/security-runner';
import {
  SECURITY_CHECK_KINDS,
  SECURITY_DOMAINS,
  SECURITY_SEVERITIES,
  SecurityComplianceRuleInputSchema,
  type SecurityCheckKind,
  type SecurityComplianceRuleInput,
  type SecurityDomain,
  type SecuritySeverity,
  type TargetDatabaseOracle,
  type TargetProfile,
} from '@aqa/shared-types';
import { ZodError } from 'zod';
import { ProjectProfileService } from './project-profile.service';

/**
 * Request body accepted by `PATCH /api/v1/security/rules/:ruleId` for modifying
 * an existing security & corporate compliance rule or toggling its `enabled` flag.
 */
export interface UpdateSecurityRuleDto {
  /** Updated human-readable policy name. */
  name?: string;
  /** Updated compliance domain (`PRIVILEGE_ESCALATION | CRYPTO_STANDARD | ...`). */
  domain?: SecurityDomain | string;
  /** Updated executable check engine mechanism (`CODE_REGEX | SQL_SCHEMA | ...`). */
  checkKind?: SecurityCheckKind | string;
  /** Updated severity tier (`CRITICAL | HIGH | MEDIUM | LOW`). */
  severity?: SecuritySeverity | string;
  /** Updated corporate/regulatory standard section citation. */
  standardRef?: string | null;
  /** Updated compliance rationale and scope narrative. */
  description?: string | null;
  /** Updated check-kind-specific declarative JSON configuration payload. */
  configJson?: Record<string, unknown>;
  /** Updated engineering remediation guidance. */
  remediation?: string | null;
  /** Toggle enabling or disabling this rule during security audits. */
  enabled?: boolean;
}

/**
 * Request body accepted by `POST /api/v1/projects/:id/security/audit` to launch
 * an on-demand 3-pillar corporate security & compliance audit.
 */
export interface TriggerSecurityAuditDto {
  /** Optional subset of security domains to audit; audits all enabled domains when omitted. */
  domains?: (SecurityDomain | string)[];
  /** Optional subset of rule codes to evaluate. */
  ruleCodes?: string[];
  /** Optional linked `TestRun.id` when invoked inside an execution campaign. */
  testRunId?: string;
  /** Whether to execute live HTTP/RBAC/DB runtime probes (defaults to `true`). */
  includeRuntimeChecks?: boolean;
  /** Automatically convert CRITICAL failing findings into deduplicated Defects. */
  createDefectsOnCritical?: boolean;
  /** Alias for `createDefectsOnCritical` matching `SecurityAuditTriggerInputSchema`. */
  syncDefects?: boolean;
}

/**
 * Default exclusion list always merged into repository static walks so the
 * security scanner never indexes the AQA platform itself or build artifacts.
 */
const MANDATORY_STATIC_EXCLUDES = [
  'node_modules',
  '.git',
  'dist',
  'target',
  'qaq',
  '.codegraph',
  '.turbo',
  '.runtime',
  'logs',
];

/**
 * Authenticates all actors declared in `targetProfile.actors` via `@aqa/api-runner`
 * (supporting `finops-aes-sms`, `cookie`, `bearer`, `basic`, `api-key`, `none`)
 * with graceful per-actor degradation so offline SUTs still complete static audits.
 *
 * @param profile - Parsed `TargetProfile` for the audited project
 * @param apiRunner - Shared `ApiRunner` instance executing login handshakes
 * @returns Array of authenticated `ActorSession` objects enriched with actor metadata
 */
async function authenticateProfileActors(
  profile: TargetProfile,
  apiRunner: ApiRunner
): Promise<ActorSession[]> {
  if (!profile.actors || profile.actors.length === 0) {
    return [];
  }

  // Resolve primary gateway/API base URL for relative login endpoints
  const gatewayBaseUrl =
    profile.endpoints.find((ep) => ep.kind === 'api')?.baseUrl ??
    profile.environments[0]?.apiBaseUrl ??
    profile.environments[0]?.baseUrl;

  const settled = await Promise.allSettled(
    profile.actors.map(async (actor) => {
      const { session } = await apiRunner.authenticateActor({
        actorId: actor.id,
        role: actor.role,
        tenantId: actor.tenantId,
        authStrategy: actor.authStrategy,
        credentials: actor.credentials,
        defaultHeaders: actor.defaultHeaders,
        gatewayBaseUrl,
        companyId: actor.credentials?.companyId ?? actor.tenantId,
        timeoutMs: 8_000,
      });

      // Attach actor credentials metadata (deptId, canViewRawRate, permissions) so
      // horizontal isolation & PII raw-rate redline checks inspect exact actor privileges.
      return {
        ...session,
        metadata: {
          ...(session.metadata ?? {}),
          name: actor.name,
          permissions: actor.permissions,
          ...(actor.credentials?.deptId ? { deptId: actor.credentials.deptId } : {}),
          ...(actor.credentials?.canViewRawRate !== undefined
            ? { canViewRawRate: actor.credentials.canViewRawRate }
            : {}),
        },
      } satisfies ActorSession;
    })
  );

  const sessions: ActorSession[] = [];
  for (const res of settled) {
    if (res.status === 'fulfilled') {
      sessions.push(res.value);
    }
  }
  return sessions;
}

/**
 * Creates a strictly read-only SQL callback wired into `runCorporateSecurityAudit`
 * (`SEC-CRYPTO-003` password-hash verification). Every query passes through BOTH
 * `PolicyEngine.assertReadOnlySql` AND `DatabaseRunner.executeReadOnlyQuery`
 * (which opens MySQL/PostgreSQL sessions in `READ ONLY` transactions).
 *
 * @param databases - Read-only database oracles configured in `TargetProfile.databases`
 * @param dbRunner - `DatabaseRunner` configured with `PolicyEngine` read-only SQL guard
 * @param policyEngine - Central `PolicyEngine` enforcing pre-connection SQL validation
 */
function buildReadOnlyDbQueryCallback(
  databases: readonly TargetDatabaseOracle[],
  dbRunner: DatabaseRunner,
  policyEngine: PolicyEngine
): ReadOnlyDbQueryFn | undefined {
  const sqlDatabases = databases.filter(
    (d) => d.dialect === 'mysql' || d.dialect === 'postgres'
  );
  if (sqlDatabases.length === 0) {
    return undefined;
  }

  return async (dbName: string, sql: string): Promise<Record<string, unknown>[]> => {
    // Enforce pre-connection read-only SQL policy before opening any DB socket
    policyEngine.assertReadOnlySql(sql);

    const normalized = dbName.trim().toLowerCase();
    const matched =
      sqlDatabases.find(
        (d) =>
          d.id.toLowerCase() === normalized ||
          (d.database && d.database.toLowerCase() === normalized) ||
          d.name.toLowerCase() === normalized
      ) ?? (normalized === 'default' ? sqlDatabases[0] : undefined);

    if (!matched) {
      throw new Error(`Read-only database oracle '${dbName}' not configured in TargetProfile`);
    }

    const dialect: 'mysql' | 'postgres' =
      matched.dialect === 'postgres' ? 'postgres' : 'mysql';

    const { rows } = await dbRunner.executeReadOnlyQuery(
      {
        id: matched.id,
        dialect,
        connectionUri: matched.connectionUri,
        host: matched.host ?? '127.0.0.1',
        port: matched.port ?? (dialect === 'postgres' ? 5432 : 3306),
        database: matched.database,
        user: matched.user,
        password: matched.password,
        maxRows: Math.min(matched.maxRows ?? 50, 100),
      },
      sql
    );
    return rows;
  };
}

/**
 * Formats Zod validation failures into a concise, human-readable error string.
 */
function formatZodError(err: ZodError): string {
  return err.issues
    .map((issue) => `${issue.path.join('.') || 'body'}: ${issue.message}`)
    .join('; ');
}

/**
 * Core backend service managing the Security & Corporate Compliance Module:
 * 1. Auto-seeding the 14 built-in enterprise security rules on first project access.
 * 2. Extensible corporate compliance rule CRUD (protecting built-in baselines from deletion).
 * 3. Executing live 3-pillar audits (RBAC privilege escalation, crypto/privacy standards,
 *    corporate governance & AI security) via `@aqa/security-runner` + `@aqa/api-runner` +
 *    read-only `@aqa/database-runner`.
 * 4. Persisting `SecurityAuditRun` snapshots and converting findings into deduplicated Defects.
 */
@Injectable()
export class SecurityComplianceService {
  private readonly policyEngine = new PolicyEngine();
  private readonly evolutionEngine = new QualityEvolutionEngine();
  private readonly databaseRunner = new DatabaseRunner({
    policyEngine: {
      assertReadOnlySql: (sql: string) => this.policyEngine.assertReadOnlySql(sql),
    },
    defaultMaxRows: 50,
  });

  constructor(
    @Inject(ProjectProfileService)
    private readonly projectService: ProjectProfileService
  ) {}

  /**
   * Ensures all 14 built-in corporate security & compliance rules are seeded into
   * PostgreSQL for `projectId` when the project's rule catalog is currently empty.
   * Uses `upsert` on `(projectId, code)` so concurrent first requests stay race-safe.
   */
  public async ensureBuiltinRulesSeeded(projectId: string): Promise<number> {
    const existingCount = await prisma.securityComplianceRule.count({
      where: { projectId },
    });
    if (existingCount > 0) {
      return 0;
    }

    let seeded = 0;
    for (const rule of BUILTIN_SECURITY_COMPLIANCE_RULES) {
      await prisma.securityComplianceRule.upsert({
        where: {
          projectId_code: {
            projectId,
            code: rule.code,
          },
        },
        create: {
          projectId,
          code: rule.code,
          name: rule.name,
          domain: rule.domain,
          checkKind: rule.checkKind,
          severity: rule.severity ?? 'HIGH',
          standardRef: rule.standardRef ?? null,
          description: rule.description ?? null,
          configJson: (rule.configJson ?? {}) as Prisma.InputJsonValue,
          remediation: rule.remediation ?? null,
          builtIn: true,
          enabled: rule.enabled ?? true,
          version: 1,
        },
        update: {},
      });
      seeded += 1;
    }
    return seeded;
  }

  /**
   * Lists all security & corporate compliance rules for a project, auto-seeding
   * the 14 built-in baseline rules on first access and ordering by built-in status,
   * domain, and rule code.
   */
  public async listRules(projectIdOrSlug: string): Promise<SecurityComplianceRule[]> {
    const project = await this.projectService.resolveProject(projectIdOrSlug);
    await this.ensureBuiltinRulesSeeded(project.id);

    return prisma.securityComplianceRule.findMany({
      where: { projectId: project.id },
      orderBy: [{ builtIn: 'desc' }, { domain: 'asc' }, { code: 'asc' }],
    });
  }

  /**
   * Validates and creates a custom corporate compliance rule (`builtIn: false`).
   * Rejects duplicate `(projectId, code)` keys or malformed schemas with HTTP 400.
   */
  public async createRule(
    projectIdOrSlug: string,
    input: SecurityComplianceRuleInput
  ): Promise<SecurityComplianceRule> {
    const project = await this.projectService.resolveProject(projectIdOrSlug);

    let parsed;
    try {
      parsed = SecurityComplianceRuleInputSchema.parse({
        ...input,
        builtIn: false,
      });
    } catch (err) {
      if (err instanceof ZodError) {
        throw new BadRequestException(
          `Invalid security compliance rule payload: ${formatZodError(err)}`
        );
      }
      throw new BadRequestException(err instanceof Error ? err.message : String(err));
    }

    const existing = await prisma.securityComplianceRule.findUnique({
      where: {
        projectId_code: {
          projectId: project.id,
          code: parsed.code,
        },
      },
    });
    if (existing) {
      throw new BadRequestException(
        `安全规范编码 '${parsed.code}' 在当前项目中已存在，请使用唯一编码`
      );
    }

    return prisma.securityComplianceRule.create({
      data: {
        projectId: project.id,
        code: parsed.code,
        name: parsed.name,
        domain: parsed.domain,
        checkKind: parsed.checkKind,
        severity: parsed.severity,
        standardRef: parsed.standardRef ?? null,
        description: parsed.description ?? null,
        configJson: (parsed.configJson ?? {}) as Prisma.InputJsonValue,
        remediation: parsed.remediation ?? null,
        builtIn: false,
        enabled: parsed.enabled ?? true,
        version: 1,
      },
    });
  }

  /**
   * Updates editable fields on a `SecurityComplianceRule` (including toggling
   * `enabled` on built-in or custom rules) and increments optimistic `version`.
   */
  public async updateRule(
    ruleId: string,
    patch: UpdateSecurityRuleDto
  ): Promise<SecurityComplianceRule> {
    const existing = await prisma.securityComplianceRule.findUnique({
      where: { id: ruleId },
    });
    if (!existing) {
      throw new NotFoundException(`SecurityComplianceRule '${ruleId}' not found`);
    }

    // Validate optional enum overrides strictly against @aqa/shared-types constants
    const nextDomain = patch.domain ? patch.domain.toUpperCase().trim() : undefined;
    if (nextDomain && !(SECURITY_DOMAINS as readonly string[]).includes(nextDomain)) {
      throw new BadRequestException(
        `Invalid security domain '${patch.domain}'. Allowed: ${SECURITY_DOMAINS.join(', ')}`
      );
    }

    const nextCheckKind = patch.checkKind
      ? patch.checkKind.toUpperCase().trim()
      : undefined;
    if (
      nextCheckKind &&
      !(SECURITY_CHECK_KINDS as readonly string[]).includes(nextCheckKind)
    ) {
      throw new BadRequestException(
        `Invalid security checkKind '${patch.checkKind}'. Allowed: ${SECURITY_CHECK_KINDS.join(', ')}`
      );
    }

    const nextSeverity = patch.severity ? patch.severity.toUpperCase().trim() : undefined;
    if (
      nextSeverity &&
      !(SECURITY_SEVERITIES as readonly string[]).includes(nextSeverity)
    ) {
      throw new BadRequestException(
        `Invalid security severity '${patch.severity}'. Allowed: ${SECURITY_SEVERITIES.join(', ')}`
      );
    }

    if (
      patch.configJson !== undefined &&
      (patch.configJson === null ||
        typeof patch.configJson !== 'object' ||
        Array.isArray(patch.configJson))
    ) {
      throw new BadRequestException('configJson must be a JSON object');
    }

    return prisma.securityComplianceRule.update({
      where: { id: ruleId },
      data: {
        ...(patch.name !== undefined ? { name: patch.name.trim() } : {}),
        ...(nextDomain !== undefined ? { domain: nextDomain } : {}),
        ...(nextCheckKind !== undefined ? { checkKind: nextCheckKind } : {}),
        ...(nextSeverity !== undefined ? { severity: nextSeverity } : {}),
        ...(patch.standardRef !== undefined ? { standardRef: patch.standardRef } : {}),
        ...(patch.description !== undefined ? { description: patch.description } : {}),
        ...(patch.configJson !== undefined
          ? { configJson: patch.configJson as Prisma.InputJsonValue }
          : {}),
        ...(patch.remediation !== undefined ? { remediation: patch.remediation } : {}),
        ...(patch.enabled !== undefined ? { enabled: Boolean(patch.enabled) } : {}),
        version: { increment: 1 },
      },
    });
  }

  /**
   * Deletes a custom `SecurityComplianceRule`; blocks deletion of built-in
   * baseline rules with HTTP 400 so official compliance policies are disabled
   * via toggle rather than lost.
   */
  public async deleteRule(
    ruleId: string
  ): Promise<{ deleted: true; id: string; code: string }> {
    const existing = await prisma.securityComplianceRule.findUnique({
      where: { id: ruleId },
    });
    if (!existing) {
      throw new NotFoundException(`SecurityComplianceRule '${ruleId}' not found`);
    }
    if (existing.builtIn) {
      throw new BadRequestException('内置安全规范不可删除，可通过停用开关禁用');
    }

    await prisma.securityComplianceRule.delete({ where: { id: ruleId } });
    return { deleted: true, id: existing.id, code: existing.code };
  }

  /**
   * Executes a full or domain-scoped Corporate Security & Compliance Audit:
   * - Auto-seeds the 14 built-in rules if the project has none yet.
   * - Authenticates configured `TargetProfile.actors` via `@aqa/api-runner`.
   * - Wires a strictly read-only SQL callback backed by `@aqa/database-runner` +
   *   `PolicyEngine.assertReadOnlySql`.
   * - Invokes `runCorporateSecurityAudit` from `@aqa/security-runner`.
   * - Persists `SecurityAuditRun` in PostgreSQL and optionally converts CRITICAL
   *   violations into deduplicated `Defect` records.
   */
  public async runAudit(
    projectIdOrSlug: string,
    input: TriggerSecurityAuditDto = {}
  ): Promise<SecurityAuditRun> {
    const project = await this.projectService.resolveProject(projectIdOrSlug);
    const profile = this.projectService.extractTargetProfile(project);

    // Validate requested domain filters before running any probes
    let normalizedDomains: SecurityDomain[] | undefined;
    if (Array.isArray(input.domains) && input.domains.length > 0) {
      normalizedDomains = input.domains.map((d) => {
        const upper = String(d).toUpperCase().trim();
        if (!(SECURITY_DOMAINS as readonly string[]).includes(upper)) {
          throw new BadRequestException(
            `Invalid security domain '${d}'. Allowed: ${SECURITY_DOMAINS.join(', ')}`
          );
        }
        return upper as SecurityDomain;
      });
    }

    await this.ensureBuiltinRulesSeeded(project.id);
    const dbRules = await prisma.securityComplianceRule.findMany({
      where: {
        projectId: project.id,
        enabled: true,
        ...(Array.isArray(input.ruleCodes) && input.ruleCodes.length > 0
          ? { code: { in: input.ruleCodes } }
          : {}),
      },
      orderBy: [{ builtIn: 'desc' }, { domain: 'asc' }, { code: 'asc' }],
    });

    // Convert Prisma rows into engine rule definitions
    const ruleDefs: CorporateComplianceRuleDefinition[] = dbRules.map((r) => ({
      id: r.id,
      code: r.code,
      name: r.name,
      domain: r.domain,
      checkKind: r.checkKind,
      severity: r.severity,
      standardRef: r.standardRef,
      description: r.description,
      configJson: r.configJson,
      remediation: r.remediation,
      builtIn: r.builtIn,
      enabled: r.enabled,
    }));

    // Resolve target repository local path and merge mandatory AQA exclusion directories
    const primaryRepo = project.repositories[0];
    const candidateRepoPath =
      primaryRepo?.localPath ?? profile.repositories[0]?.localPath;
    const repoPath =
      candidateRepoPath && existsSync(candidateRepoPath)
        ? candidateRepoPath
        : undefined;

    const repoExcludes = Array.isArray(primaryRepo?.excludePathsJson)
      ? primaryRepo.excludePathsJson.filter((v): v is string => typeof v === 'string')
      : profile.repositories[0]?.excludePaths ?? [];
    const excludePaths = Array.from(
      new Set([...MANDATORY_STATIC_EXCLUDES, ...repoExcludes])
    );

    const includeRuntimeChecks = input.includeRuntimeChecks !== false;

    // Authenticate configured target actors via ApiRunner when runtime checks are active
    const apiRunner = new ApiRunner({
      policyEngine: this.policyEngine,
      allowedHosts: profile.policies.allowedHosts,
      defaultTimeoutMs: 8_000,
    });
    const actorSessions = includeRuntimeChecks
      ? await authenticateProfileActors(profile, apiRunner)
      : [];

    // Wire strictly read-only SQL callback for DB password-hash format sampling
    const queryReadOnlyDb = includeRuntimeChecks
      ? buildReadOnlyDbQueryCallback(
          profile.databases,
          this.databaseRunner,
          this.policyEngine
        )
      : undefined;

    // Execute all enabled built-in and custom compliance checks across the 3 pillars
    const auditResult = await runCorporateSecurityAudit({
      projectId: project.id,
      repoPath,
      excludePaths,
      targetProfile: profile,
      rules: ruleDefs,
      domains: normalizedDomains,
      actorSessions,
      queryReadOnlyDb,
      includeRuntimeChecks,
    });

    // Persist complete audit snapshot into PostgreSQL (`SecurityAuditRun`)
    const persistedRun = await prisma.securityAuditRun.create({
      data: {
        projectId: project.id,
        testRunId: input.testRunId ?? null,
        domainsJson: auditResult.auditedDomains as unknown as Prisma.InputJsonValue,
        totalChecks: auditResult.totalChecks,
        passedChecks: auditResult.passedChecks,
        failedChecks: auditResult.failedChecks,
        warningChecks: auditResult.warningChecks,
        complianceScore: auditResult.complianceScore,
        verdict: auditResult.verdict,
        findingsJson: auditResult.findings as unknown as Prisma.InputJsonValue,
        summaryJson: auditResult.summary as unknown as Prisma.InputJsonValue,
        startedAt: new Date(auditResult.startedAt),
        finishedAt: new Date(auditResult.finishedAt),
      },
    });

    // Optionally promote CRITICAL failures directly into deduplicated Defect records
    if (input.createDefectsOnCritical || input.syncDefects) {
      const criticalFails = auditResult.findings.filter(
        (f) => f.status === 'FAIL' && f.severity === 'CRITICAL'
      );
      for (const finding of criticalFails) {
        await this.persistFindingAsDefect(project.id, persistedRun.id, finding);
      }
    }

    return persistedRun;
  }

  /**
   * Lists persisted `SecurityAuditRun` snapshots for a project, newest first.
   */
  public async listRuns(projectIdOrSlug: string): Promise<SecurityAuditRun[]> {
    const project = await this.projectService.resolveProject(projectIdOrSlug);
    return prisma.securityAuditRun.findMany({
      where: { projectId: project.id },
      orderBy: { createdAt: 'desc' },
      take: 50,
    });
  }

  /**
   * Retrieves a single `SecurityAuditRun` with full findings, RBAC matrix, and
   * cryptographic/privacy compliance breakdown.
   */
  public async getRun(runId: string): Promise<SecurityAuditRun> {
    const run = await prisma.securityAuditRun.findUnique({
      where: { id: runId },
    });
    if (!run) {
      throw new NotFoundException(`SecurityAuditRun '${runId}' not found`);
    }
    return run;
  }

  /**
   * Converts a specific failing or warning finding inside a `SecurityAuditRun`
   * into a deduplicated `Defect` (`category: 'SECURITY_PERMISSION'`, `source: 'AUTO'`)
   * carrying complete compliance evidence, location, standard reference, and remediation.
   */
  public async createDefectFromFinding(
    runId: string,
    ruleCode: string
  ): Promise<{ defect: Defect; deduplicated: boolean }> {
    const run = await this.getRun(runId);
    const findings = Array.isArray(run.findingsJson)
      ? (run.findingsJson as unknown as CorporateSecurityFinding[])
      : [];

    const normalizedCode = decodeURIComponent(ruleCode).trim();
    // Prefer a failing/warning finding when multiple entries exist for the same ruleCode
    const matched =
      findings.find(
        (f) =>
          (f.ruleCode === normalizedCode || f.id === normalizedCode) &&
          f.status !== 'PASS'
      ) ??
      findings.find((f) => f.ruleCode === normalizedCode || f.id === normalizedCode);

    if (!matched) {
      throw new NotFoundException(
        `Security finding '${normalizedCode}' not found in SecurityAuditRun '${runId}'`
      );
    }
    if (matched.status === 'PASS') {
      throw new BadRequestException(
        `安全检查项 '${matched.ruleCode}' 当前结论为 PASS，无需转为缺陷`
      );
    }

    return this.persistFindingAsDefect(run.projectId, run.id, matched);
  }

  /**
   * Internal deduplicated Defect persistence helper shared by both on-demand
   * 1-click finding conversion and `createDefectsOnCritical` auto-promotion.
   */
  private async persistFindingAsDefect(
    projectId: string,
    securityRunId: string,
    finding: CorporateSecurityFinding
  ): Promise<{ defect: Defect; deduplicated: boolean }> {
    const locationStr =
      finding.location ??
      finding.target ??
      finding.endpoint ??
      (finding.filePath
        ? `${finding.filePath}${finding.lineNumber ? `:${finding.lineNumber}` : ''}`
        : 'project');

    // Deterministic SHA-256 fingerprint scoped by project + ruleCode + location
    // so repeated conversions merge cleanly into the existing Defect record.
    const fingerprint = createHash('sha256')
      .update(`sec:${projectId}:${finding.ruleCode}:${locationStr}`)
      .digest('hex')
      .slice(0, 32);

    const existing = await prisma.defect.findFirst({
      where: { projectId, fingerprint },
    });

    const remediation =
      finding.remediation ??
      `请依据安全规范 ${finding.standardRef ?? finding.ruleCode} 修复该违规项`;
    const evidenceText = [
      finding.description,
      finding.evidence ? `实测证据: ${finding.evidence}` : null,
      finding.standardRef ? `规范出处: ${finding.standardRef}` : null,
      locationStr ? `定位: ${locationStr}` : null,
    ]
      .filter(Boolean)
      .join('\n');

    if (existing) {
      // Merge occurrence metadata in place while preserving existing triage history
      const prevTrace =
        existing.apiTraceJson &&
        !Array.isArray(existing.apiTraceJson) &&
        typeof existing.apiTraceJson === 'object'
          ? (existing.apiTraceJson as Record<string, unknown>)
          : {};
      const prevOcc =
        prevTrace._occurrence && typeof prevTrace._occurrence === 'object'
          ? (prevTrace._occurrence as Record<string, unknown>)
          : {};
      const nextCount =
        typeof prevOcc.occurrenceCount === 'number' ? prevOcc.occurrenceCount + 1 : 2;
      const nowIso = new Date().toISOString();

      const updated = await prisma.defect.update({
        where: { id: existing.id },
        data: {
          actualBehavior: evidenceText,
          preventionRule: remediation,
          apiTraceJson: {
            ...prevTrace,
            securityAuditRunId: securityRunId,
            ruleCode: finding.ruleCode,
            domain: finding.domain,
            standardRef: finding.standardRef ?? null,
            evidence: finding.evidence ?? null,
            location: locationStr,
            _occurrence: {
              ...prevOcc,
              occurrenceCount: nextCount,
              lastSeenAt: nowIso,
            },
          } as Prisma.InputJsonValue,
          version: { increment: 1 },
        },
      });
      return { defect: updated, deduplicated: true };
    }

    // Ensure canonical defect patterns exist so the security defect links cleanly
    await this.evolutionEngine.seedDefaultDefectPatterns(projectId);
    const secPattern = await prisma.defectPattern.findFirst({
      where: { projectId, category: 'SECURITY_PERMISSION', enabled: true },
      orderBy: { occurrenceCount: 'desc' },
    });

    const nowIso = new Date().toISOString();
    const created = await prisma.defect.create({
      data: {
        projectId,
        defectPatternId: secPattern?.id ?? null,
        fingerprint,
        title: `[${finding.ruleCode}] ${finding.title}`,
        description: evidenceText,
        category: 'SECURITY_PERMISSION',
        severity: finding.severity ?? 'HIGH',
        status: 'OPEN',
        source: 'AUTO',
        reportedBy: 'aqa-security-compliance',
        affectedModule: finding.domain,
        preventionRule: remediation,
        occurredAt: new Date(),
        oracleLayer: 'SECURITY_PERMISSION',
        expectedBehavior: `满足安全与合规规范 [${finding.ruleCode}] ${finding.ruleName}${finding.standardRef ? `（${finding.standardRef}）` : ''}`,
        actualBehavior: evidenceText,
        rootCause: remediation,
        confidence: finding.status === 'FAIL' ? 0.92 : 0.78,
        reproducedVerified: finding.status === 'FAIL',
        apiTraceJson: {
          securityAuditRunId: securityRunId,
          ruleCode: finding.ruleCode,
          ruleName: finding.ruleName,
          domain: finding.domain,
          checkKind: finding.checkKind,
          standardRef: finding.standardRef ?? null,
          location: locationStr,
          evidence: finding.evidence ?? null,
          endpoint: finding.endpoint ?? null,
          httpStatus: finding.httpStatus ?? null,
          _occurrence: {
            occurrenceCount: 1,
            firstSeenAt: nowIso,
            lastSeenAt: nowIso,
          },
        } as Prisma.InputJsonValue,
        suspectedCodeJson: finding.filePath
          ? ([
              {
                filePath: finding.filePath,
                lineNumber: finding.lineNumber,
                reason: `${finding.ruleCode}: ${finding.title}`,
              },
            ] as Prisma.InputJsonValue)
          : undefined,
      },
    });

    return { defect: created, deduplicated: false };
  }
}
