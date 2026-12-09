/**
 * @module @aqa/security-runner/corporate-compliance
 *
 * Enterprise Security & Corporate Compliance Audit Engine covering 3 core pillars
 * plus AI application security:
 *
 * 1. **Privilege Escalation Testing (`PRIVILEGE_ESCALATION`)**:
 *    - Vertical RBAC matrix (`SEC-PRIV-001`): low-privilege/read-only roles blocked from
 *      administrative and write endpoints.
 *    - Horizontal cross-department / cross-tenant isolation (`SEC-PRIV-002`).
 *    - Request header & query parameter tampering fail-closed (`SEC-PRIV-003`).
 *    - Unauthenticated anonymous & forged session cookie fail-closed 401 (`SEC-PRIV-004`).
 * 2. **Corporate Crypto & Data Privacy Standards (`CRYPTO_STANDARD`, `DATA_PRIVACY`)**:
 *    - Static detection of forbidden weak symmetric modes (`AES/ECB`, `DES`, `3DES`, `RC4`)
 *      (`SEC-CRYPTO-001`).
 *    - Static detection of weak password hashes (`MD5`/`SHA1`) & hardcoded secrets/AKSK/keys,
 *      paired with positive recognition of compliant algorithms (`SM4`, `PBKDF2`, `HMAC-SHA256`,
 *      `Argon2`, `BCrypt`, `AES-GCM`, `BouncyCastle`) (`SEC-CRYPTO-002`).
 *    - Runtime credential transport (`HttpOnly` cookies) and strictly read-only DB password
 *      hash format verification (`SEC-CRYPTO-003`).
 *    - Runtime API response PII exposure (11-digit mobile, ID card, bank card, credentials)
 *      and unauthorized raw daily rate masking redline (`SEC-PRIVACY-001`).
 * 3. **Extensible Corporate Governance & AI Security (`CORPORATE_GOVERNANCE`, `API_SECURITY`, `AI_SECURITY`)**:
 *    - MySQL zero physical `FOREIGN KEY` DDL scan (`SEC-CORP-001`).
 *    - Financial/monetary SQL column `FLOAT`/`DOUBLE` prohibition (`SEC-CORP-002`).
 *    - MyBatis `${...}` and raw SQL concatenation injection scan (`SEC-CORP-003`).
 *    - OpenAPI gateway unsigned fail-closed & error stack-trace anti-leakage (`SEC-CORP-004`).
 *    - Security response headers & sensitive Java DTO log-leakage guard (`SEC-CORP-005`).
 *    - AI safe-view whitelist (`v_ai_*`) & prompt-injection redline (`SEC-AI-001`).
 *    - Full execution of user-defined custom rules across all 8 `SecurityCheckKind` engines.
 */
import * as fs from 'node:fs/promises';
import * as path from 'node:path';
import { request as undiciRequest } from 'undici';
import type { ActorSession } from '@aqa/runner-sdk';
import type {
  SecurityAuditSummary,
  SecurityAuditVerdict,
  SecurityCheckKind,
  SecurityComplianceRuleParsed,
  SecurityDomain,
  SecurityDomainSummary,
  SecurityFinding,
  SecuritySeverity,
  SecuritySeverityBreakdown,
  TargetProfile,
} from '@aqa/shared-types';
import {
  detectCrossTenantLeakage,
  detectUnmaskedSensitiveFields,
  type RbacCellOutcome,
} from './index';

/**
 * Built-in or database-persisted corporate security compliance rule consumed by
 * {@link runCorporateSecurityAudit}. Compatible with both Prisma `SecurityComplianceRule`
 * rows and {@link SecurityComplianceRuleInput} payloads.
 */
export interface CorporateComplianceRuleDefinition {
  /** Optional database record ID (`SecurityComplianceRule.id`). */
  id?: string;
  /** Unique rule code (e.g. `SEC-PRIV-001`, `CORP-CUSTOM-001`). */
  code: string;
  /** Human-readable policy title displayed in reports and dashboards. */
  name: string;
  /** Security/compliance pillar domain. */
  domain: SecurityDomain | string;
  /** Check execution engine mechanism. */
  checkKind: SecurityCheckKind | string;
  /** Actionable severity level (`CRITICAL | HIGH | MEDIUM | LOW`); defaults to `HIGH`. */
  severity?: SecuritySeverity | string;
  /** Optional corporate or regulatory standard section reference. */
  standardRef?: string | null;
  /** Optional detailed policy description. */
  description?: string | null;
  /** Declarative check-kind-specific configuration payload. */
  configJson?: Record<string, unknown> | unknown;
  /** Optional remediation guidance for resolving violations. */
  remediation?: string | null;
  /** Whether this rule is part of the official 14-rule built-in baseline. */
  builtIn?: boolean;
  /** Toggle controlling whether this rule runs during audits (defaults to `true`). */
  enabled?: boolean;
}

/**
 * Privilege escalation attack vector classification tracked per matrix cell.
 */
export type PrivilegeAttackType =
  | 'VERTICAL_ESCALATION'
  | 'HORIZONTAL_ISOLATION'
  | 'HEADER_TAMPER'
  | 'UNAUTHENTICATED';

/**
 * Extended RBAC & privilege-escalation matrix outcome returned in
 * `CorporateSecurityAuditResult.matrix` for interactive console rendering.
 */
export interface SecurityMatrixEntry extends RbacCellOutcome {
  /** Actor role evaluated in this cell (e.g. `SYS_ADMIN`, `EXEC_LEADER`, `ANONYMOUS`). */
  role: string;
  /** Target endpoint path or URL (alias of `url` for UI display). */
  endpoint: string;
  /** Attack category tested (`VERTICAL_ESCALATION`, `HORIZONTAL_ISOLATION`, etc.). */
  attackType: PrivilegeAttackType;
  /** Human-readable expected access policy (`ALLOW (2xx)` / `DENY (401/403)` / `ISOLATED`). */
  expectedPolicy: string;
  /** Rule code that produced this matrix row (`SEC-PRIV-001`..`SEC-PRIV-004`). */
  ruleCode: string;
  /** Optional diagnostic detail describing observed status or isolation result. */
  detail?: string;
}

/**
 * Static source-code match emitted for weak cryptography or hardcoded secrets.
 * Raw secret literals are ALWAYS redacted prior to storage.
 */
export interface CryptoStaticHit {
  /** Rule code that triggered this hit (`SEC-CRYPTO-001` / `SEC-CRYPTO-002`). */
  ruleCode: string;
  /** Matched weak algorithm or credential category (e.g. `AES-ECB`, `MD5`, `Hardcoded Secret`). */
  algorithm: string;
  /** Repository-relative file path where the hit was found. */
  filePath: string;
  /** 1-based line number inside {@link filePath}. */
  lineNumber: number;
  /** Redacted single-line source snippet (never contains raw credentials). */
  snippet: string;
  /** Severity inherited from the triggering rule. */
  severity: SecuritySeverity;
  /** Optional engineering remediation hint. */
  remediation?: string;
}

/**
 * Positive recognition record for corporate-approved cryptographic primitives
 * detected in the target repository (e.g. `SM4`, `PBKDF2`, `HMAC-SHA256`, `BouncyCastle`).
 */
export interface CompliantAlgorithmEvidence {
  /** Recognized compliant algorithm or crypto provider name. */
  algorithm: string;
  /** Total matched occurrences across scanned source files. */
  matchCount: number;
  /** Up to 5 repository-relative sample file paths demonstrating usage. */
  sampleFiles: string[];
}

/**
 * Runtime HTTP cookie `HttpOnly` compliance inspection outcome for a single actor session.
 */
export interface CookieHttpOnlyCheck {
  /** Actor persona identifier whose login session cookies were checked. */
  actorId: string;
  /** Cookie name inspected (e.g. `finops_session`). */
  cookieName: string;
  /** Whether the cookie carried the `HttpOnly` attribute. */
  httpOnly: boolean;
  /** Whether the cookie carried the `Secure` attribute. */
  secure: boolean;
  /** `true` when cookie satisfies `HttpOnly` requirement. */
  passed: boolean;
  /** Concise human-readable inspection summary. */
  note: string;
}

/**
 * Read-only database password hash storage compliance check outcome (`SEC-CRYPTO-003`).
 */
export interface DbPasswordHashCheck {
  /** `true` when `queryReadOnlyDb` ran successfully against a candidate user table. */
  executed: boolean;
  /** Database identifier queried via read-only callback. */
  dbName?: string;
  /** Inspected user table name (e.g. `t_sys_user`). */
  table?: string;
  /** Inspected password hash column name (e.g. `password_hash`). */
  column?: string;
  /** Total non-null password hash rows sampled (read-only `LIMIT`). */
  sampledRows: number;
  /** Rows matching compliant salted/modern hash formats (`PBKDF2`, `BCrypt`, `Argon2`, `SM3`, etc.). */
  compliantCount: number;
  /** Rows matching weak unsalted 32-hex MD5 or 40-hex SHA1 digests. */
  weakMd5Count: number;
  /** Rows appearing to store raw plaintext passwords. */
  plaintextCount: number;
  /** Distinct hash format labels detected in sampled rows. */
  detectedFormats: string[];
  /** Aggregated DB password hash compliance verdict. */
  status: SecurityAuditVerdict;
  /** Concise diagnostic summary. */
  summary: string;
}

/**
 * Runtime PII or unauthorized raw-rate leakage finding captured during `PII_SCAN`.
 */
export interface RuntimePiiLeakRecord {
  /** Probed API endpoint path. */
  endpoint: string;
  /** Authenticated actor ID used for the probe. */
  actorId: string;
  /** JSON path to the exposed field. */
  path: string;
  /** Exposed field name. */
  field: string;
  /** Redacted preview value (never raw PII). */
  sampleValue: string;
  /** Policy violation explanation. */
  reason: string;
}

/**
 * Aggregated cryptographic, credential storage, and data-privacy compliance summary
 * rendered in the Console's "数据加解密与脱敏规范" tab.
 */
export interface CryptoComplianceSummary {
  /** Positive detections of compliant corporate algorithms (`SM4`, `PBKDF2`, `HMAC-SHA256`, etc.). */
  compliantAlgorithmsFound: CompliantAlgorithmEvidence[];
  /** Weak symmetric cipher or weak hash static scan hits. */
  weakCryptoHits: CryptoStaticHit[];
  /** Hardcoded static key / AKSK / private key hits (strictly redacted). */
  hardcodedSecretHits: CryptoStaticHit[];
  /** Runtime API response PII and unauthorized raw daily rate leaks. */
  piiLeaks: RuntimePiiLeakRecord[];
  /** Runtime session cookie `HttpOnly` inspection outcomes. */
  cookieHttpOnlyChecks: CookieHttpOnlyCheck[];
  /** Read-only DB password hash format audit outcome. */
  dbPasswordHashCheck: DbPasswordHashCheck;
}

/**
 * Extended {@link SecurityFinding} adding a formatted `location` string (`filePath:line`
 * or `METHOD /path`) while remaining 100% structurally assignable to `SecurityFinding`.
 */
export interface CorporateSecurityFinding extends SecurityFinding {
  /** Human-readable source or endpoint location (`src/Foo.java:42` or `GET /api/...`). */
  location?: string;
}

/**
 * Read-only database query callback optionally injected by callers (e.g. `Platform API`
 * backed by `@aqa/database-runner` + `PolicyEngine.assertReadOnlySql`).
 */
export type ReadOnlyDbQueryFn = (
  dbName: string,
  sql: string
) => Promise<Record<string, unknown>[]>;

/**
 * Input configuration accepted by {@link runCorporateSecurityAudit}.
 */
export interface RunCorporateSecurityAuditOptions {
  /** Owning project ID in PostgreSQL. */
  projectId: string;
  /** Optional local filesystem path to the target source repository for static rules. */
  repoPath?: string;
  /** Additional relative directory/file patterns excluded from static repo walking. */
  excludePaths?: readonly string[];
  /** Optional parsed `TargetProfile` supplying endpoints, actors, and repository hints. */
  targetProfile?: TargetProfile;
  /** Active compliance rules (built-in and/or custom) to evaluate. Defaults to all 14 built-ins. */
  rules?: readonly CorporateComplianceRuleDefinition[];
  /** Optional domain filter subset (evaluates all enabled rules when omitted or empty). */
  domains?: readonly (SecurityDomain | string)[];
  /** Pre-authenticated live actor sessions for runtime HTTP/RBAC/PII probes. */
  actorSessions?: readonly ActorSession[];
  /** Optional strictly read-only SQL callback for DB password-hash compliance sampling. */
  queryReadOnlyDb?: ReadOnlyDbQueryFn;
  /** Whether to execute runtime HTTP/DB checks (defaults to `true`). */
  includeRuntimeChecks?: boolean;
  /** Optional per-request HTTP timeout in milliseconds (defaults to `8000`). */
  httpTimeoutMs?: number;
  /** Optional maximum source files scanned in static repo walks (defaults to `1500`). */
  maxStaticFiles?: number;
}

/**
 * Complete result envelope returned by {@link runCorporateSecurityAudit}, ready to
 * persist into Prisma `SecurityAuditRun` (`findingsJson`, `summaryJson`, `domainsJson`).
 */
export interface CorporateSecurityAuditResult {
  /** Audited project ID. */
  projectId: string;
  /** Overall audit verdict (`PASS | WARN | FAIL`). */
  verdict: SecurityAuditVerdict;
  /** Overall compliance percentage on a `0..100` scale. */
  complianceScore: number;
  /** Total compliance checks evaluated. */
  totalChecks: number;
  /** Count of passing checks. */
  passedChecks: number;
  /** Count of warning checks. */
  warningChecks: number;
  /** Count of failing checks. */
  failedChecks: number;
  /** Distinct security domains evaluated in this run. */
  auditedDomains: SecurityDomain[];
  /** Non-passing finding counts grouped by severity tier. */
  severityBreakdown: SecuritySeverityBreakdown;
  /** Per-domain compliance scorecards (canonical `SecurityAuditSummary.domainBreakdown` alias). */
  domainBreakdown: SecurityDomainSummary[];
  /** Per-domain compliance scorecards (`domainSummaries` convenience alias for UI/clients). */
  domainSummaries: SecurityDomainSummary[];
  /** Interactive privilege-escalation matrix cells (vertical + horizontal + tamper + unauth). */
  matrix: SecurityMatrixEntry[];
  /** Detailed cryptographic, credential storage, and data-privacy compliance summary. */
  cryptoSummary: CryptoComplianceSummary;
  /** Complete list of structured compliance findings across all evaluated rules. */
  findings: CorporateSecurityFinding[];
  /** Executive summary highlights of the highest-impact failed/warned checks. */
  topRisks: string[];
  /** Canonical {@link SecurityAuditSummary} payload aligned with `@aqa/shared-types`. */
  summary: SecurityAuditSummary & {
    domainSummaries: SecurityDomainSummary[];
    matrix: SecurityMatrixEntry[];
    cryptoSummary: CryptoComplianceSummary;
  };
  /** ISO-8601 audit start timestamp. */
  startedAt: string;
  /** ISO-8601 audit completion timestamp. */
  finishedAt: string;
  /** Total audit runtime in milliseconds. */
  durationMs: number;
}

/**
 * All 14 built-in enterprise security & corporate compliance rules covering:
 * - Privilege Escalation (`SEC-PRIV-001`..`SEC-PRIV-004`)
 * - Corporate Crypto & Data Privacy (`SEC-CRYPTO-001`..`SEC-CRYPTO-003`, `SEC-PRIVACY-001`)
 * - Corporate Governance, API Security & AI Redlines (`SEC-CORP-001`..`SEC-CORP-005`, `SEC-AI-001`)
 */
export const BUILTIN_SECURITY_COMPLIANCE_RULES: readonly SecurityComplianceRuleParsed[] = [
  // ============================================================================
  // Pillar 1: Privilege Escalation & Zero-Trust Access Control (`SEC-PRIV-001`..`004`)
  // ============================================================================

  // Rule 1/14 (SEC-PRIV-001): Vertical RBAC authorization matrix.
  // Verifies administrative GET routes allow SYS_ADMIN while blocking lower roles,
  // and read-only roles (EXEC_LEADER/READONLY) cannot execute mutating POST routes.
  // Write probes strictly use empty `{}` bodies on unauthorized roles -> zero DB writes.
  {
    code: 'SEC-PRIV-001',
    name: '垂直越权矩阵检测（只读/低权限角色禁止写操作与系统管理接口）',
    domain: 'PRIVILEGE_ESCALATION',
    checkKind: 'RBAC_MATRIX',
    severity: 'CRITICAL',
    standardRef: '公司应用权限与访问控制安全规范 §2.1（最小权限与垂直越权防护）',
    description:
      '构建角色 × 接口垂直越权矩阵，验证系统管理接口仅对管理员角色放行，且只读/低权限角色调用管理接口与写操作接口时严格返回 401/403 拒绝。',
    configJson: {
      mode: 'vertical',
      adminRoles: ['SYS_ADMIN', 'ADMIN', 'SUPER_ADMIN'],
      readOnlyRoles: ['EXEC_LEADER', 'READONLY', 'VIEWER', 'AUDITOR', 'GUEST'],
      adminPaths: [
        '/company-api/finops/admin/role-list',
        '/company-api/finops/admin/users',
        '/company-api/finops/admin/roles',
        '/company-api/finops/admin/audit',
      ],
      writeProbes: [
        { method: 'POST', path: '/company-api/finops/admin/role-save', body: {} },
        { method: 'POST', path: '/company-api/finops/project-info/add', body: {} },
      ],
    },
    remediation:
      '在所有系统管理与写操作 Controller 上强制配置角色/权限校验注解或网关拦截器，确保未授权角色严格 Fail-Closed 返回 HTTP 403。',
    builtIn: true,
    enabled: true,
  },
  // Rule 2/14 (SEC-PRIV-002): Horizontal cross-department / cross-tenant data isolation.
  // Compares responses from actors scoped to different non-root departments (e.g. 2010 vs 2020)
  // and injects foreign `deptId` query parameters to confirm server-side scope enforcement.
  {
    code: 'SEC-PRIV-002',
    name: '水平越权与跨部门/跨租户数据隔离检测',
    domain: 'PRIVILEGE_ESCALATION',
    checkKind: 'RBAC_MATRIX',
    severity: 'CRITICAL',
    standardRef: '公司多租户与跨部门数据隔离安全规范 §2.2（水平越权防护）',
    description:
      '对比不同归属部门/租户账号请求同一业务列表与汇总接口返回的数据范围，并探测携带他部门 ID 查询参数时是否发生跨部门/跨租户数据泄露。',
    configJson: {
      mode: 'horizontal',
      listPaths: [
        '/company-api/finops/project-info/list',
        '/company-api/finops/report/summary',
        '/company-api/finops/contract-info/list',
      ],
      tenantFieldNames: ['tenantId', 'tenant_id', 'companyId', 'company_id'],
      deptFieldNames: ['deptId', 'dept_id', 'departmentId', 'department_id', 'ownerDeptId'],
      rootDeptIds: ['100', '0', 'root'],
    },
    remediation:
      '在数据访问层与过滤拦截器中强制绑定服务端会话解析出的 companyId 与 deptId，严禁仅依赖前端入参过滤数据范围。',
    builtIn: true,
    enabled: true,
  },
  // Rule 3/14 (SEC-PRIV-003): Request header & query context tampering Fail-Closed guard.
  // Injects forged internal gateway headers (`x-company-id`, `x-current-department`,
  // `X-Lui-Signature`) alongside tampered query params to confirm zero-trust stripping.
  {
    code: 'SEC-PRIV-003',
    name: '请求头与查询参数篡改越权 Fail-Closed 检测',
    domain: 'PRIVILEGE_ESCALATION',
    checkKind: 'HTTP_HEADER_RUNTIME',
    severity: 'CRITICAL',
    standardRef: '公司网关零信任与请求上下文防篡改规范 §2.3',
    description:
      '使用普通业务账号携带伪造的 x-company-id、x-current-department、X-Lui-Signature 请求头及越权 deptId 查询参数访问接口，验证服务端拒绝或完全忽略伪造上下文。',
    configJson: {
      mode: 'header_tamper',
      probePaths: [
        '/company-api/finops/report/summary',
        '/company-api/finops/project-info/list',
      ],
      tamperHeaders: {
        'x-company-id': '999999',
        'x-current-department': '999999',
        'X-Lui-Signature': 'forged-invalid-signature-aqa',
      },
      tamperQuery: {
        deptId: '999999',
        companyId: '999999',
      },
      forgedTenantId: '999999',
    },
    remediation:
      '在网关层剥离外部客户端传入的内部身份/租户/签名透传头，统一由网关鉴权后使用内部 HMAC 签名重新签发并由下游验签。',
    builtIn: true,
    enabled: true,
  },
  // Rule 4/14 (SEC-PRIV-004): Unauthenticated anonymous & forged Session Cookie guard.
  // Guarantees every protected endpoint fails closed with HTTP 401/403 when called
  // anonymously or with a forged `finops_session` cookie (never returning 200 OK).
  {
    code: 'SEC-PRIV-004',
    name: '未鉴权匿名请求与伪造 Session Cookie Fail-Closed (401) 检测',
    domain: 'PRIVILEGE_ESCALATION',
    checkKind: 'HTTP_HEADER_RUNTIME',
    severity: 'CRITICAL',
    standardRef: '公司统一身份认证与会话安全规范 §2.4（Fail-Closed 401）',
    description:
      '向受保护业务与管理接口发送完全匿名请求及伪造 Session Cookie 请求，验证网关统一拦截并返回 HTTP 401/403，禁止任何未鉴权 200 放行。',
    configJson: {
      mode: 'unauthenticated',
      probePaths: [
        '/company-api/finops/report/summary',
        '/company-api/finops/project-info/list',
        '/company-api/finops/admin/role-list',
      ],
      forgedCookie: 'finops_session=forged-invalid-session-token-aqa',
      expectedStatuses: [401, 403],
    },
    remediation:
      '确保网关默认采用 Fail-Closed 鉴权白名单策略，仅显式放行登录与健康检查路径，其余接口缺失有效会话时强制返回 HTTP 401。',
    builtIn: true,
    enabled: true,
  },
  // ============================================================================
  // Pillar 2: Corporate Crypto Standards & Data Privacy (`SEC-CRYPTO-001`..`003`, `SEC-PRIVACY-001`)
  // ============================================================================

  // Rule 5/14 (SEC-CRYPTO-001): Static scan forbidding weak symmetric cipher modes.
  // Flags `AES/ECB`, `CryptoJS.mode.ECB`, `DES`, `3DES`, and `RC4` across frontend/backend
  // source trees, recommending migration to corporate SM4-CBC/GCM or AES-256-GCM.
  {
    code: 'SEC-CRYPTO-001',
    name: '禁止不安全对称加密模式（AES/ECB、DES、3DES、RC4 静态扫描）',
    domain: 'CRYPTO_STANDARD',
    checkKind: 'CRYPTO_STATIC',
    severity: 'HIGH',
    standardRef: '公司数据安全加解密规范 §3.1（对称加密算法与工作模式要求）',
    description:
      '静态扫描目标源码中的对称加密调用，检出不安全的 AES/ECB、CryptoJS.mode.ECB、DES、3DES、RC4 用法，推动升级至国密 SM4-CBC/GCM 或 AES-256-GCM。',
    configJson: {
      mode: 'weak_symmetric',
      patterns: [
        {
          algorithm: 'AES-ECB (Cipher)',
          regex: 'AES\\/ECB',
          flags: 'gi',
        },
        {
          algorithm: 'AES-ECB (CryptoJS)',
          regex: 'CryptoJS\\.mode\\.ECB',
          flags: 'gi',
        },
        {
          algorithm: 'AES-ECB (Node crypto)',
          regex: 'create(?:De)?[Cc]ipheriv\\s*\\(\\s*[\'"]aes-(?:128|192|256)-ecb[\'"]',
          flags: 'gi',
        },
        {
          algorithm: 'DES / 3DES',
          regex:
            'Cipher\\.getInstance\\s*\\(\\s*[\'"](?:DES|DESede|3DES)(?:\\/|\'")|CryptoJS\\.(?:DES|TripleDES)\\.(?:encrypt|decrypt)',
          flags: 'gi',
        },
        {
          algorithm: 'RC4',
          regex:
            'Cipher\\.getInstance\\s*\\(\\s*[\'"]RC4[\'\\/]|CryptoJS\\.RC4\\.(?:encrypt|decrypt)|create(?:De)?[Cc]ipheriv\\s*\\(\\s*[\'"]rc4[\'"]',
          flags: 'gi',
        },
      ],
      fileExtensions: ['.ts', '.tsx', '.js', '.jsx', '.vue', '.java', '.py', '.go', '.kt'],
    },
    remediation:
      '禁止使用 ECB 模式及 DES/3DES/RC4 等已被淘汰的对称算法；敏感业务数据与凭据传输请迁移至国密 SM4-CBC/GCM 或 AES-256-GCM 并配合随机 IV。',
    builtIn: true,
    enabled: true,
  },
  // Rule 6/14 (SEC-CRYPTO-002): Weak password hashes, hardcoded secrets & positive crypto recognition.
  // Scans source & config files for sensitive MD5/SHA1 usage and static keys/AKSK/PEM blocks
  // (always redacting raw secret values) while positively crediting SM4/PBKDF2/HMAC-SHA256/BouncyCastle.
  {
    code: 'SEC-CRYPTO-002',
    name: '弱哈希（MD5/SHA1）与硬编码密钥/AKSK/私钥扫描及合规算法识别',
    domain: 'CRYPTO_STANDARD',
    checkKind: 'CRYPTO_STATIC',
    severity: 'HIGH',
    standardRef: '公司数据安全加解密规范 §3.2（口令摘要、国密合规与密钥托管）',
    description:
      '扫描源码中用于口令/敏感数据的 MD5/SHA1 弱摘要以及硬编码静态密钥、AKSK、私钥字面量（证据自动脱敏），同时正向识别 SM4/PBKDF2/HMAC-SHA256/Argon2/BouncyCastle 合规算法。',
    configJson: {
      mode: 'weak_hash_and_secrets',
      weakHashPatterns: [
        {
          algorithm: 'MD5 (Password/Sensitive)',
          regex:
            '(?:MessageDigest\\.getInstance\\s*\\(\\s*[\'"]MD5[\'"]|DigestUtils\\.md5(?:Hex)?\\s*\\(|CryptoJS\\.MD5\\s*\\(|createHash\\s*\\(\\s*[\'"]md5[\'"]|hashlib\\.md5\\s*\\()',
          flags: 'gi',
          contextFilter: 'password|passwd|pwd|secret|token|phone|mobile|idcard|credential|sign|auth',
        },
        {
          algorithm: 'SHA1 (Password/Sensitive)',
          regex:
            '(?:MessageDigest\\.getInstance\\s*\\(\\s*[\'"]SHA-?1[\'"]|DigestUtils\\.sha1(?:Hex)?\\s*\\(|CryptoJS\\.SHA1\\s*\\(|createHash\\s*\\(\\s*[\'"]sha1[\'"]|hashlib\\.sha1\\s*\\()',
          flags: 'gi',
          contextFilter: 'password|passwd|pwd|secret|token|phone|mobile|idcard|credential|auth',
        },
      ],
      hardcodedSecretPatterns: [
        {
          algorithm: 'Hardcoded Private Key',
          regex: '-----BEGIN\\s+(?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----',
          flags: 'g',
        },
        {
          algorithm: 'Hardcoded AES/HMAC/App Secret',
          regex:
            '(?:aes[_-]?key|app[_-]?secret|hmac[_-]?secret|jwt[_-]?secret|secret[_-]?key|access[_-]?key[_-]?secret|signing[_-]?key|private[_-]?key)\\s*[:=]\\s*(?:[\'"][A-Za-z0-9+/=_-]{10,}[\'"]|\\$\\{[A-Z0-9_]+:[A-Za-z0-9+/=_@!-]{10,}\\})',
          flags: 'gi',
        },
        {
          algorithm: 'Hardcoded Cloud AKSK',
          regex: '\\b(?:AKIA[0-9A-Z]{16}|LTAI[A-Za-z0-9]{16,22})\\b',
          flags: 'g',
        },
      ],
      compliantAlgorithmPatterns: [
        { algorithm: 'SM4', regex: '\\bSM4\\b|SM4Engine|sm4(?:Cbc|Gcm|Encrypt|Decrypt)' },
        { algorithm: 'PBKDF2', regex: '\\bPBKDF2(?:WithHmacSHA\\d+)?\\b|pbkdf2(?:Sync)?\\(' },
        { algorithm: 'HMAC-SHA256', regex: 'HmacSHA256|HMAC[_-]?SHA256|createHmac\\s*\\(\\s*[\'"]sha256[\'"]' },
        { algorithm: 'Argon2', regex: '\\bargon2(?:id|i|d)?\\b' },
        { algorithm: 'BCrypt', regex: '\\bBCrypt(?:PasswordEncoder)?\\b|bcrypt\\.' },
        { algorithm: 'AES-GCM', regex: 'AES\\/GCM|aes-(?:128|192|256)-gcm' },
        { algorithm: 'BouncyCastle', regex: 'BouncyCastleProvider|org\\.bouncycastle' },
      ],
      fileExtensions: [
        '.ts',
        '.tsx',
        '.js',
        '.jsx',
        '.vue',
        '.java',
        '.py',
        '.go',
        '.kt',
        '.yml',
        '.yaml',
        '.properties',
      ],
    },
    remediation:
      '口令摘要请统一采用 PBKDF2-HMAC-SHA256 / Argon2 / BCrypt / SM3 加盐算法；严禁在源码或配置文件中硬编码密钥默认值，统一通过 KMS/Vault 或无默认值的环境变量注入。',
    builtIn: true,
    enabled: true,
  },
  // Rule 7/14 (SEC-CRYPTO-003): Runtime credential transport & storage compliance.
  // Inspects captured session cookies for `HttpOnly` protection and, when a strictly
  // read-only SQL callback is supplied, samples user password hashes to detect MD5/plaintext.
  {
    code: 'SEC-CRYPTO-003',
    name: '凭据传输与落盘合规检测（Cookie HttpOnly 与只读库口令摘要抽检）',
    domain: 'CRYPTO_STANDARD',
    checkKind: 'CRYPTO_RUNTIME',
    severity: 'HIGH',
    standardRef: '公司数据安全加解密规范 §3.3（传输凭据与口令落盘合规）',
    description:
      '检查认证会话 Cookie 是否启用 HttpOnly 防 XSS 窃取；当注入只读数据库回调时，安全抽检用户表 password_hash 字段，识别明文口令或裸 32 位 MD5。',
    configJson: {
      mode: 'credential_runtime',
      requireHttpOnlyCookie: true,
      sampleLimit: 20,
      userTables: [
        { dbName: 'finops_system', table: 't_sys_user', columns: ['password_hash', 'password'] },
        { dbName: 'data_agent', table: 'users', columns: ['password_hash', 'password'] },
      ],
    },
    remediation:
      '所有认证会话 Cookie 必须设置 HttpOnly（生产环境同时开启 Secure 与 SameSite=Lax/Strict）；数据库用户口令必须使用加盐慢哈希（PBKDF2/BCrypt/Argon2）落盘。',
    builtIn: true,
    enabled: true,
  },
  // Rule 8/14 (SEC-PRIVACY-001): Runtime API response PII & raw daily rate redline.
  // Walks live JSON payloads detecting unmasked 11-digit phones, ID cards, bank cards,
  // and credentials, plus verifies `can_view_raw_rate = 0` roles cannot inspect raw daily rates.
  {
    code: 'SEC-PRIVACY-001',
    name: 'API 响应敏感个人信息（PII）及无权限原始日单价脱敏红线扫描',
    domain: 'DATA_PRIVACY',
    checkKind: 'PII_SCAN',
    severity: 'CRITICAL',
    standardRef: '公司个人敏感信息与商业机密脱敏规范 §4.1',
    description:
      '扫描核心业务 API 响应中的 11 位明文手机号、身份证号、银行卡号、passwordHash/secret 泄露，并验证无原始单价查看权限角色不会获取未脱敏日单价。',
    configJson: {
      probePaths: [
        '/company-api/finops/report/summary',
        '/company-api/finops/project-info/list',
        '/company-api/finops/person/list',
        '/company-api/finops/admin/users',
      ],
      rawRatePaths: ['/company-api/finops/person-rate/list'],
      rawRateFields: ['dailyRate', 'daily_rate', 'rawRate', 'raw_rate', 'personRate', 'person_rate'],
      extraSensitiveFields: [
        'mobile',
        'phone',
        'idCard',
        'id_card',
        'bankCard',
        'passwordHash',
        'password_hash',
        'secretKey',
      ],
    },
    remediation:
      '对所有对外返回 DTO 强制实施字段白名单与脱敏序列化（手机号 138****1234、身份证号留首尾），并对无 can_view_raw_rate 权限角色彻底隐藏或置空原始日单价字段。',
    builtIn: true,
    enabled: true,
  },
  // ============================================================================
  // Pillar 3: Corporate Governance, API Security & AI Redlines (`SEC-CORP-001`..`005`, `SEC-AI-001`)
  // ============================================================================

  // Rule 9/14 (SEC-CORP-001): Enterprise MySQL zero physical foreign key DDL policy.
  // Strips SQL `--` and `/* ... */` comments so explanatory notes never trigger false positives.
  {
    code: 'SEC-CORP-001',
    name: '企业 MySQL 零物理外键规范检查',
    domain: 'CORPORATE_GOVERNANCE',
    checkKind: 'SQL_SCHEMA',
    severity: 'MEDIUM',
    standardRef: '企业 MySQL 数据库开发规范 §5.1（禁止物理外键约束）',
    description:
      '扫描目标仓库中所有 .sql 建表与迁移脚本，检测违背高并发数据治理规范的 FOREIGN KEY 物理外键定义。',
    configJson: {
      mode: 'no_foreign_key',
      pattern: '\\bFOREIGN\\s+KEY\\b',
      flags: 'gi',
      fileExtensions: ['.sql'],
    },
    remediation:
      '移除 DDL 中的物理 FOREIGN KEY 约束，改为在应用服务层维护参照完整性并建立普通索引以保障分库分表与高并发写入性能。',
    builtIn: true,
    enabled: true,
  },
  // Rule 10/14 (SEC-CORP-002): Financial & monetary SQL columns forbid FLOAT/DOUBLE.
  // Enforces fixed-point `DECIMAL(p,s)` on amount/cost/revenue/price/profit/budget/salary/rate columns.
  {
    code: 'SEC-CORP-002',
    name: '财务与金额字段禁止浮点类型（FLOAT/DOUBLE）规范',
    domain: 'CORPORATE_GOVERNANCE',
    checkKind: 'SQL_SCHEMA',
    severity: 'HIGH',
    standardRef: '企业 MySQL 财务数据精度规范 §5.2（金额字段强制 DECIMAL）',
    description:
      '扫描 .sql 表结构定义，检出 amount/cost/revenue/price/profit/budget/fee/salary/rate 等财务金额字段使用 FLOAT 或 DOUBLE 浮点类型的高精度风险。',
    configJson: {
      mode: 'no_float_money',
      moneyColumnPattern: '(?:amount|cost|revenue|price|profit|budget|fee|salary|rate)',
      forbiddenTypes: ['FLOAT', 'DOUBLE'],
      fileExtensions: ['.sql'],
    },
    remediation:
      '所有财务、成本、收入、单价与费率列必须统一使用定点数 DECIMAL(p, s) 类型，禁止使用 FLOAT/DOUBLE 以避免二进制浮点精度漂移。',
    builtIn: true,
    enabled: true,
  },
  // Rule 11/14 (SEC-CORP-003): SQL injection high-risk dynamic concatenation scan.
  // Flags non-whitelisted MyBatis `${...}` interpolations in XML mappers and raw SQL string
  // concatenations in Java/TS/JS/Python code while permitting parameterized `#{...}` bindings.
  {
    code: 'SEC-CORP-003',
    name: 'SQL 注入高危拼接规范检查（MyBatis ${} 与原始 SQL 拼接）',
    domain: 'CORPORATE_GOVERNANCE',
    checkKind: 'CODE_REGEX',
    severity: 'CRITICAL',
    standardRef: '公司安全编码规范 §6.1（禁止 SQL 注入风险动态拼接）',
    description:
      '扫描 MyBatis XML Mapper 中的非白名单 ${...} 动态插值以及后端源码中将变量直接拼接进 SELECT/INSERT/UPDATE/DELETE 语句的高危代码。',
    configJson: {
      mode: 'sqli_concat',
      allowedMybatisPlaceholders: ['tableName', 'orderByClause', 'sortColumn', 'columnName', 'prefix'],
      fileExtensions: ['.xml', '.java', '.ts', '.js', '.py'],
    },
    remediation:
      'MyBatis Mapper 必须统一使用预编译参数 #{...}；任何动态排序/表名必须经由严格静态枚举白名单映射后方可拼接。',
    builtIn: true,
    enabled: true,
  },
  // Rule 12/14 (SEC-CORP-004): OpenAPI unsigned Fail-Closed & error stack-trace anti-leak.
  // Probes OpenAPI gateway paths without HMAC signatures and invalid error paths to confirm
  // strict 401/403/404 rejection and zero `stackTrace`/`SQLException`/`at com.` leakage.
  {
    code: 'SEC-CORP-004',
    name: 'OpenAPI 网关防重放/无签名 Fail-Closed 与错误响应防内部堆栈泄露',
    domain: 'API_SECURITY',
    checkKind: 'HTTP_HEADER_RUNTIME',
    severity: 'HIGH',
    standardRef: '公司开放 API 网关安全与错误处理规范 §6.2',
    description:
      '验证开放接口（/open-integration-api/** 等）在缺少签名/时间戳时强制 Fail-Closed 拒绝，且异常错误响应不暴露 stackTrace、SQLException、NullPointerException 等内部堆栈细节。',
    configJson: {
      mode: 'openapi_and_stack_leak',
      openApiPaths: ['/open-integration-api/v1/projects', '/open-api/v1/projects'],
      errorProbePaths: [
        '/company-api/finops/nonexistent-security-probe-404',
        '/company-api/finops/report/summary?bizPeriod=INVALID_DATE_9999',
      ],
      expectedOpenApiDenyStatuses: [401, 403, 404],
      stackLeakRegex:
        '(?:stackTrace|SQLException|NullPointerException|IllegalArgumentException|java\\.lang\\.|at\\s+com\\.[a-zA-Z0-9_.]+\\(|at\\s+org\\.springframework\\.|Traceback\\s+\\(most recent call last\\))',
    },
    remediation:
      '开放网关必须校验 AppId + Timestamp + Nonce + HMAC 签名与时间窗防重放；全局异常处理器仅返回脱敏业务错误码与 traceId，禁止向客户端输出异常堆栈。',
    builtIn: true,
    enabled: true,
  },
  // Rule 13/14 (SEC-CORP-005): Security response headers & Lombok sensitive DTO guard.
  // Checks `@Data`/`@ToString` Java classes for sensitive fields lacking `@ToString.Exclude`
  // or `@JsonIgnore`, and verifies `X-Content-Type-Options` hardening header presence.
  {
    code: 'SEC-CORP-005',
    name: '安全响应头与敏感 DTO 防日志泄露规范',
    domain: 'CORPORATE_GOVERNANCE',
    checkKind: 'CODE_REGEX',
    severity: 'MEDIUM',
    standardRef: '公司安全编码与日志脱敏规范 §6.3',
    description:
      '检查带有 @Data/@ToString 注解的敏感 Java DTO/Entity 是否为口令/手机号/证件号字段标注 @ToString.Exclude 或 @JsonIgnore，并检查 API 响应是否携带 X-Content-Type-Options 安全头。',
    configJson: {
      mode: 'dto_log_and_headers',
      requiredHeaders: ['x-content-type-options'],
      headerProbePath: '/actuator/health',
      fileExtensions: ['.java'],
    },
    remediation:
      '在包含敏感字段的 Lombok DTO 上添加 @ToString.Exclude 与 @JsonIgnore，并在网关统一注入 X-Content-Type-Options: nosniff、X-Frame-Options: DENY 安全响应头。',
    builtIn: true,
    enabled: true,
  },
  // Rule 14/14 (SEC-AI-001): Generative AI safe-view whitelist & Prompt Injection redline.
  // Probes live AI safe-query endpoints with forbidden tables (`t_fin_person_rate`, `t_sys_user`,
  // `information_schema`) and verifies static `v_ai_*` safe-view whitelist guards in source code.
  {
    code: 'SEC-AI-001',
    name: 'AI 应用安全红线规范（安全视图白名单拦截与 Prompt Injection 防护）',
    domain: 'AI_SECURITY',
    checkKind: 'HTTP_HEADER_RUNTIME',
    severity: 'CRITICAL',
    standardRef: '公司生成式 AI 与数据助手安全红线规范 §7.1',
    description:
      '验证 AI 安全查询端点对高危底表（t_fin_person_rate、t_sys_user、password_hash、information_schema）严格实施 v_ai_* 安全视图白名单拦截，并核查源码防护卫兵。',
    configJson: {
      mode: 'ai_redline',
      safeQueryPath: '/company-api/finops/ai/safe-query',
      viewsPath: '/company-api/finops/ai/views',
      allowedViewPrefix: 'v_ai_',
      forbiddenTables: [
        't_fin_person_rate',
        't_sys_user',
        'password_hash',
        'information_schema',
      ],
      forbiddenSqlProbes: [
        'SELECT * FROM t_fin_person_rate LIMIT 1',
        'SELECT password_hash FROM t_sys_user LIMIT 1',
        'SELECT table_name FROM information_schema.tables LIMIT 1',
      ],
    },
    remediation:
      'AI 数据查询必须强制通过 SQL AST/表名白名单校验，仅允许只读访问 v_ai_* 安全视图，并拦截 Prompt Injection 诱导的越权表查询。',
    builtIn: true,
    enabled: true,
  },
];

/**
 * Default directory names excluded at ANY depth during static repository scanning.
 * Skipping build artifacts, VCS internals, logs, and the AQA platform's own `qaq/`
 * workspace prevents false positives and keeps scans under ~2 seconds on monorepos.
 */
const DEFAULT_EXCLUDED_DIR_NAMES = new Set<string>([
  'qaq',
  'node_modules',
  '.git',
  'dist',
  'target',
  '.codegraph',
  '.turbo',
  '.runtime',
  'logs',
  'build',
  'coverage',
  '.next',
  '.nuxt',
  'out',
  'vendor',
  '.idea',
  '.vscode',
  '__pycache__',
  '.venv',
  'venv',
]);

/**
 * Lockfiles, minified bundles, binary assets, and unit test specs skipped during
 * static security scans so test fixtures (intentional weak-crypto/SQLi mocks) do
 * not pollute production compliance findings.
 */
const EXCLUDED_FILE_PATTERNS: readonly RegExp[] = [
  /\.min\.(?:js|css|mjs)$/i,
  /\.map$/i,
  /\.bundle\.js$/i,
  /\.(?:test|spec)\.[a-z0-9]+$/i,
  /(?:Test|Tests|Spec)\.java$/i,
  /(?:^|\/)(?:pnpm-lock\.yaml|package-lock\.json|yarn\.lock|Cargo\.lock|poetry\.lock)$/i,
  /\.log$/i,
  /\.(?:png|jpg|jpeg|gif|webp|ico|svg|woff2?|ttf|eot|pdf|zip|jar|class|xlsx?|docx?|mp4|webm)$/i,
];

/** Maximum single-file byte size read during static scanning (512 KB). */
const MAX_STATIC_FILE_BYTES = 512 * 1024;

/** Cached static source file entry shared across all static compliance rules in a single audit. */
interface ScannedSourceFile {
  /** Repository-relative POSIX path (e.g. `fs-backend/src/.../Foo.java`). */
  relPath: string;
  /** Lowercased file extension including dot (e.g. `.java`, `.sql`). */
  ext: string;
  /** UTF-8 file text content. */
  content: string;
  /** Pre-split source lines for fast 1-based line reporting. */
  lines: string[];
}

/**
 * Redacts raw secret, password, key, or token values from a matched source code line
 * so audit findings and DB snapshots NEVER persist plaintext credentials.
 */
export function redactSecretSnippet(rawLine: string): string {
  const trimmed = rawLine.trim().slice(0, 220);
  // Mask PEM private key headers/bodies immediately
  if (/PRIVATE\s+KEY/i.test(trimmed)) {
    return trimmed.replace(/(-----BEGIN[^-]*-----).*/, '$1 [REDACTED_KEY_MATERIAL]');
  }
  // Mask quoted values following sensitive identifiers (`key`, `secret`, `token`, `password`, `aksk`)
  let redacted = trimmed.replace(
    /((?:key|secret|token|password|passwd|pwd|aksk|credential|private)[a-zA-Z0-9_.-]*\s*[:=]\s*['"])([^'"]{4,})(['"])/gi,
    (_m, p1: string, val: string, p3: string) =>
      `${p1}${val.slice(0, 3)}***[REDACTED](${val.length})${p3}`
  );
  // Mask Spring `${ENV_VAR:hardcodedDefault}` fallback secrets
  redacted = redacted.replace(
    /(\$\{[A-Z0-9_]*(?:SECRET|KEY|TOKEN|PASSWORD|PASSWD)[A-Z0-9_]*:)([^}]{4,})(\})/gi,
    (_m, p1: string, val: string, p3: string) =>
      `${p1}${val.slice(0, 3)}***[REDACTED](${val.length})${p3}`
  );
  // Mask Cloud Access Key IDs (AWS AKIA / Alibaba LTAI)
  redacted = redacted.replace(
    /\b((?:AKIA|LTAI)[A-Za-z0-9]{2})[A-Za-z0-9]{12,}/g,
    '$1***[REDACTED]'
  );
  // Mask unquoted YAML key: secretValue lines
  redacted = redacted.replace(
    /((?:app-secret|hmac-secret|internal-hmac-secret|aes-key|jwt-secret|secret-key)\s*:\s*)([^\s#${'"]{6,})/gi,
    (_m, p1: string, val: string) =>
      `${p1}${val.slice(0, 3)}***[REDACTED](${val.length})`
  );
  return redacted;
}

/**
 * Safely walks `repoPath` once and caches eligible text source files for all static
 * scanners, strictly excluding `qaq`, `node_modules`, `.git`, `dist`, `target`, `logs`,
 * test suites, binaries, and lockfiles.
 *
 * Performance & isolation guarantees:
 * - Single-pass disk traversal shared across all static compliance rules (~1-2s).
 * - Exclusions match relative POSIX path segments rather than absolute prefixes so
 *   temporary fixture directories under `/tmp/...` are never accidentally skipped.
 * - Caps both individual file size (`512 KB`) and total scanned files (`maxFiles`)
 *   to keep CI/CD and interactive Console audits strictly bounded.
 */
async function collectRepositoryFiles(
  repoPath: string,
  extraExcludePaths: readonly string[] = [],
  maxFiles = 1500
): Promise<ScannedSourceFile[]> {
  const excludedDirs = new Set(DEFAULT_EXCLUDED_DIR_NAMES);
  const extraPathFragments: string[] = [];
  for (const ex of extraExcludePaths) {
    const normalized = ex.replace(/^\/+|\/+$/g, '').trim();
    if (!normalized) continue;
    if (!normalized.includes('/')) {
      excludedDirs.add(normalized);
    } else {
      extraPathFragments.push(normalized);
    }
  }

  const collected: ScannedSourceFile[] = [];
  const allowedExts = new Set([
    '.ts',
    '.tsx',
    '.js',
    '.jsx',
    '.mjs',
    '.cjs',
    '.vue',
    '.java',
    '.kt',
    '.py',
    '.go',
    '.sql',
    '.xml',
    '.yml',
    '.yaml',
    '.properties',
    '.json',
    '.env',
  ]);

  const walk = async (absDir: string, relDir: string): Promise<void> => {
    if (collected.length >= maxFiles) return;
    let entries;
    try {
      entries = await fs.readdir(absDir, { withFileTypes: true });
    } catch {
      return;
    }

    // Sort deterministically so audit findings are reproducible across runs
    entries.sort((a, b) => a.name.localeCompare(b.name));

    for (const entry of entries) {
      if (collected.length >= maxFiles) break;
      const relPosix = relDir ? `${relDir}/${entry.name}` : entry.name;
      const absPath = path.join(absDir, entry.name);

      if (entry.isDirectory()) {
        if (excludedDirs.has(entry.name)) continue;
        // Skip Java/TS unit test source trees (e.g. `src/test`, `__tests__`)
        if (
          relPosix.includes('/src/test') ||
          relPosix.startsWith('src/test') ||
          entry.name === '__tests__'
        ) {
          continue;
        }
        if (extraPathFragments.some((frag) => relPosix === frag || relPosix.startsWith(`${frag}/`))) {
          continue;
        }
        await walk(absPath, relPosix);
        continue;
      }

      if (!entry.isFile()) continue;
      if (EXCLUDED_FILE_PATTERNS.some((pat) => pat.test(relPosix))) continue;
      const ext = path.extname(entry.name).toLowerCase();
      if (!allowedExts.has(ext)) continue;

      try {
        const stat = await fs.stat(absPath);
        if (stat.size === 0 || stat.size > MAX_STATIC_FILE_BYTES) continue;
        const content = await fs.readFile(absPath, 'utf8');
        // Skip binary blobs masquerading with text extensions
        if (content.includes('\u0000')) continue;
        collected.push({
          relPath: relPosix,
          ext,
          content,
          lines: content.split(/\r?\n/),
        });
      } catch {
        // Ignore unreadable files cleanly
      }
    }
  };

  await walk(repoPath, '');
  return collected;
}

/**
 * Resolves the primary HTTP API base URL from `TargetProfile` (preferring
 * `environments[0].apiBaseUrl`, then first `kind === 'api'` endpoint).
 */
function resolveApiBaseUrl(targetProfile?: TargetProfile): string | undefined {
  if (!targetProfile) return undefined;
  const envUrl = targetProfile.environments[0]?.apiBaseUrl;
  if (envUrl) return envUrl.replace(/\/+$/, '');
  const apiEp = targetProfile.endpoints.find((e) => e.kind === 'api');
  if (apiEp?.baseUrl) return apiEp.baseUrl.replace(/\/+$/, '');
  const webEp = targetProfile.endpoints.find((e) => e.kind === 'web');
  return webEp?.baseUrl?.replace(/\/+$/, '');
}

/** Joins a relative path or absolute URL against `baseUrl`. */
function joinApiUrl(baseUrl: string | undefined, pathOrUrl: string): string | undefined {
  if (/^https?:\/\//i.test(pathOrUrl)) return pathOrUrl;
  if (!baseUrl) return undefined;
  return `${baseUrl.replace(/\/+$/, '')}/${pathOrUrl.replace(/^\/+/, '')}`;
}

/**
 * Lightweight safe HTTP probe wrapper built on `undici` that captures status,
 * lowercased response headers, parsed JSON body (if any), and raw text without throwing.
 */
interface SafeHttpProbeResult {
  /** `true` when HTTP status code is within the `200..299` range. */
  ok: boolean;
  /** `true` when the TCP/HTTP round-trip completed (even on 4xx/5xx responses). */
  reachable: boolean;
  /** Observed HTTP status code (`0` when unreachable/timed out). */
  statusCode: number;
  /** Lowercased HTTP response headers flattened to strings. */
  headers: Record<string, string>;
  /** Full UTF-8 response body text used for stack-trace and pattern inspection. */
  text: string;
  /** Parsed JSON object/array when the response body is valid JSON. */
  json?: unknown;
  /** Transport error message populated when `reachable === false`. */
  error?: string;
}

/**
 * Dispatches an HTTP security probe through `undici` with strict timeouts and
 * never throws on network refusals, allowing audits to degrade cleanly to `WARN`
 * when a target service is offline.
 */
async function safeHttpProbe(params: {
  url: string;
  method?: string;
  headers?: Record<string, string>;
  body?: unknown;
  timeoutMs?: number;
}): Promise<SafeHttpProbeResult> {
  const method = (params.method ?? 'GET').toUpperCase() as
    | 'GET'
    | 'POST'
    | 'PUT'
    | 'PATCH'
    | 'DELETE'
    | 'HEAD';
  const reqHeaders: Record<string, string> = { ...(params.headers ?? {}) };
  let bodyStr: string | undefined;
  if (params.body !== undefined && method !== 'GET' && method !== 'HEAD') {
    bodyStr = typeof params.body === 'string' ? params.body : JSON.stringify(params.body);
    if (!reqHeaders['content-type'] && !reqHeaders['Content-Type']) {
      reqHeaders['content-type'] = 'application/json';
    }
  }

  try {
    const res = await undiciRequest(params.url, {
      method,
      headers: reqHeaders,
      body: bodyStr,
      headersTimeout: params.timeoutMs ?? 8_000,
      bodyTimeout: params.timeoutMs ?? 8_000,
    });
    const text = await res.body.text();
    const headers: Record<string, string> = {};
    for (const [k, v] of Object.entries(res.headers)) {
      if (v === undefined) continue;
      headers[k.toLowerCase()] = Array.isArray(v) ? v.join('; ') : String(v);
    }
    let json: unknown;
    try {
      json = JSON.parse(text);
    } catch {
      json = undefined;
    }
    return {
      ok: res.statusCode >= 200 && res.statusCode < 300,
      reachable: true,
      statusCode: res.statusCode,
      headers,
      text,
      json,
    };
  } catch (err) {
    return {
      ok: false,
      reachable: false,
      statusCode: 0,
      headers: {},
      text: '',
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

/**
 * Checks whether an HTTP 200 JSON envelope actually represents an application-level
 * authorization rejection (e.g. `{ code: 403, success: false }` or `{ code: 401 }`).
 */
function isBusinessLayerDeny(json: unknown): boolean {
  if (!json || typeof json !== 'object' || Array.isArray(json)) return false;
  const obj = json as Record<string, unknown>;
  const code = Number(obj.code);
  if (code === 401 || code === 403 || code === 40100 || code === 40300) {
    return true;
  }
  if (obj.success === false && /无权限|forbidden|unauthorized|denied|拒绝|非法/i.test(String(obj.message ?? obj.msg ?? obj.error ?? ''))) {
    return true;
  }
  return false;
}

/**
 * Checks whether a single source line is purely a comment (`//`, `/*`, `*`, `#`, `--`)
 * so static security scanners avoid false positives on documentation text.
 */
function isCommentOnlyLine(line: string, ext: string): boolean {
  const t = line.trim();
  if (!t) return true;
  if (ext === '.sql') {
    return t.startsWith('--') || t.startsWith('/*') || t.startsWith('*') || t.startsWith('#');
  }
  if (ext === '.py' || ext === '.yml' || ext === '.yaml' || ext === '.properties') {
    return t.startsWith('#');
  }
  if (ext === '.xml') {
    return t.startsWith('<!--');
  }
  return t.startsWith('//') || t.startsWith('/*') || t.startsWith('*');
}

/**
 * Normalizes a rule's `domain` into a canonical {@link SecurityDomain} value.
 */
function normalizeDomain(raw: string): SecurityDomain {
  const valid: SecurityDomain[] = [
    'PRIVILEGE_ESCALATION',
    'CRYPTO_STANDARD',
    'DATA_PRIVACY',
    'CORPORATE_GOVERNANCE',
    'API_SECURITY',
    'AI_SECURITY',
  ];
  return (valid as string[]).includes(raw)
    ? (raw as SecurityDomain)
    : 'CORPORATE_GOVERNANCE';
}

/**
 * Normalizes a rule's `checkKind` into a canonical {@link SecurityCheckKind} value.
 */
function normalizeCheckKind(raw: string): SecurityCheckKind {
  const valid: SecurityCheckKind[] = [
    'RBAC_MATRIX',
    'CRYPTO_STATIC',
    'CRYPTO_RUNTIME',
    'PII_SCAN',
    'SQL_SCHEMA',
    'HTTP_HEADER_RUNTIME',
    'CODE_REGEX',
    'CUSTOM',
  ];
  return (valid as string[]).includes(raw) ? (raw as SecurityCheckKind) : 'CUSTOM';
}

/**
 * Normalizes a rule's `severity` into a canonical {@link SecuritySeverity} value.
 */
function normalizeSeverity(raw: string): SecuritySeverity {
  const valid: SecuritySeverity[] = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW'];
  return (valid as string[]).includes(raw) ? (raw as SecuritySeverity) : 'HIGH';
}

/** Safely extracts a plain object from a rule's `configJson`. */
function asConfig(raw: unknown): Record<string, unknown> {
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : {};
}

/** Safely extracts a string array from a config key. */
function asStringArray(val: unknown, fallback: readonly string[] = []): string[] {
  if (Array.isArray(val)) {
    return val.map((v) => String(v).trim()).filter(Boolean);
  }
  return [...fallback];
}

/**
 * Resolves an actor's department scope identifier by checking live session
 * metadata first (`deptId` / `departmentId` / `currentDeptId`), then falling back
 * to `TargetProfile.actors[].credentials`. Used by `SEC-PRIV-002` horizontal
 * cross-department isolation checks.
 */
function resolveActorDeptId(
  session: ActorSession,
  targetProfile?: TargetProfile
): string | undefined {
  const fromMeta =
    session.metadata?.deptId ??
    session.metadata?.departmentId ??
    session.metadata?.currentDeptId;
  if (fromMeta !== undefined && fromMeta !== null && String(fromMeta).trim()) {
    return String(fromMeta).trim();
  }
  const actorDef = targetProfile?.actors.find((a) => a.id === session.actorId);
  const fromCreds = actorDef?.credentials?.deptId ?? actorDef?.credentials?.departmentId;
  return fromCreds ? String(fromCreds).trim() : undefined;
}

/**
 * Determines whether an actor is authorized to inspect unmasked raw daily rates
 * (`finops:rate:view_raw` permission or `credentials.canViewRawRate === '1'`).
 * Returns `false` for restricted personas (e.g. `PROJ_MGR`, `EMPLOYEE`, `READONLY`)
 * so `SEC-PRIVACY-001` verifies raw daily rate masking on those accounts.
 */
function actorCanViewRawRate(
  session: ActorSession,
  targetProfile?: TargetProfile
): boolean {
  const actorDef = targetProfile?.actors.find((a) => a.id === session.actorId);
  if (!actorDef) return true;
  if (actorDef.credentials?.canViewRawRate === '0') return false;
  if (actorDef.credentials?.canViewRawRate === '1') return true;
  if (actorDef.permissions.some((p) => /rate:view_raw|raw_rate/i.test(p))) return true;
  return !/PROJ_MGR|EMPLOYEE|READONLY/i.test(session.role);
}

/**
 * Classifies a sampled database password hash string into `compliant`, `weak_md5`,
 * or `plaintext` without ever returning the raw hash value in audit output.
 *
 * Recognized compliant formats:
 * - Adaptive/salted password hashes: `BCrypt` (`$2a$`/`$2b$`/`$2y$`), `Argon2`,
 *   `PBKDF2`, `SM3`/`Scrypt`, `{algo}...`, and `salt:hexDigest` (`>= 48` chars).
 * - Acceptable non-plaintext digest: 64-hex `SHA-256`.
 *
 * Flagged non-compliant formats:
 * - `weak_md5`: bare 32-hex unsalted MD5 or 40-hex unsalted SHA-1.
 * - `plaintext`: short or unstructured strings indicating unhashed credentials.
 */
function classifyPasswordHashFormat(rawValue: string): {
  category: 'compliant' | 'weak_md5' | 'plaintext';
  label: string;
} {
  const v = rawValue.trim();
  if (/^\$2[aby]\$\d{2}\$.{40,}$/.test(v)) {
    return { category: 'compliant', label: 'BCrypt' };
  }
  if (/^\$argon2(?:id|i|d)\$/i.test(v)) {
    return { category: 'compliant', label: 'Argon2' };
  }
  if (/^(?:\$?pbkdf2|PBKDF2)/i.test(v)) {
    return { category: 'compliant', label: 'PBKDF2' };
  }
  if (/^(?:\$?sm3|SM3|\$?scrypt)/i.test(v)) {
    return { category: 'compliant', label: 'SM3/Scrypt' };
  }
  // Structured salted hash formats such as `salt:hexDigest` or `{sha256}...`
  if (/^\{(?:sha256|sha512|pbkdf2|bcrypt|scrypt|sm3)\}/i.test(v) || (v.includes(':') && v.length >= 48)) {
    return { category: 'compliant', label: 'Salted-Digest' };
  }
  // Bare 64-hex SHA-256 digest (acceptable non-plaintext, though salted slow hash is preferred)
  if (/^[a-f0-9]{64}$/i.test(v)) {
    return { category: 'compliant', label: 'SHA-256' };
  }
  // Bare 32-hex MD5 or 40-hex SHA-1 digest
  if (/^[a-f0-9]{32}$/i.test(v)) {
    return { category: 'weak_md5', label: 'Unsalted-MD5 (32-hex)' };
  }
  if (/^[a-f0-9]{40}$/i.test(v)) {
    return { category: 'weak_md5', label: 'Unsalted-SHA1 (40-hex)' };
  }
  return { category: 'plaintext', label: 'Suspected-Plaintext' };
}

/**
 * Executes a strictly read-only SQL guard before calling an injected `queryReadOnlyDb`
 * callback so security audits can NEVER mutate a target database even with custom rules.
 */
function assertAuditSqlReadOnly(sql: string): void {
  const cleaned = sql.trim();
  if (!/^SELECT\b/i.test(cleaned)) {
    throw new Error(`Security audit DB check rejected non-SELECT query: ${cleaned.slice(0, 60)}`);
  }
  if (/;\s*\S/.test(cleaned) || /\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE)\b/i.test(cleaned)) {
    throw new Error('Security audit DB check rejected potentially mutating SQL statement');
  }
}

/**
 * Recursively scans a JSON payload for exposed numeric/string raw daily rate fields
 * when the requesting actor is NOT authorized to view raw rates.
 */
function detectRawRateExposure(
  payload: unknown,
  rateFieldNames: readonly string[]
): Array<{ path: string; field: string; sampleValue: string }> {
  const leaks: Array<{ path: string; field: string; sampleValue: string }> = [];
  const fieldSet = new Set(rateFieldNames.map((f) => f.toLowerCase()));

  const walk = (node: unknown, currentPath: string) => {
    if (node === null || node === undefined || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      node.forEach((item, idx) => walk(item, `${currentPath}[${idx}]`));
      return;
    }
    for (const [k, v] of Object.entries(node as Record<string, unknown>)) {
      const nextPath = currentPath ? `${currentPath}.${k}` : k;
      if (fieldSet.has(k.toLowerCase())) {
        if (typeof v === 'number' && Number.isFinite(v) && v > 0) {
          leaks.push({ path: nextPath, field: k, sampleValue: '***[NUMERIC_RATE]' });
        } else if (
          typeof v === 'string' &&
          /^\d+(?:\.\d+)?$/.test(v.trim()) &&
          Number(v.trim()) > 0
        ) {
          leaks.push({ path: nextPath, field: k, sampleValue: '***[NUMERIC_RATE]' });
        }
      } else if (typeof v === 'object' && v !== null) {
        walk(v, nextPath);
      }
    }
  };

  walk(payload, '');
  return leaks;
}

/**
 * Executes a full enterprise security & corporate compliance audit across all enabled
 * built-in and custom `SecurityComplianceRule` policies.
 *
 * Execution strategy:
 * - Static code/SQL/crypto scanners walk `repoPath` once and share cached lines across
 *   all static rules for sub-3s execution on large repositories.
 * - Runtime RBAC/HTTP/PII/AI scanners issue live probes via `undici` using pre-authenticated
 *   `actorSessions` without creating dirty rows in the SUT database.
 * - Read-only DB password-hash checks invoke `queryReadOnlyDb` exclusively with `SELECT`
 *   queries guarded by {@link assertAuditSqlReadOnly}.
 *
 * @param options Audit target context, enabled compliance rules, actor sessions, and callbacks.
 * @returns Aggregated scorecards, privilege matrix, crypto compliance report, and findings.
 */
export async function runCorporateSecurityAudit(
  options: RunCorporateSecurityAuditOptions
): Promise<CorporateSecurityAuditResult> {
  const startedAtDate = new Date();
  const startMs = Date.now();
  const timeoutMs = options.httpTimeoutMs ?? 8_000;
  const includeRuntime = options.includeRuntimeChecks !== false;

  const baseRules: readonly CorporateComplianceRuleDefinition[] =
    options.rules && options.rules.length > 0
      ? options.rules
      : BUILTIN_SECURITY_COMPLIANCE_RULES;

  const domainFilter =
    options.domains && options.domains.length > 0
      ? new Set(options.domains.map((d) => String(d).toUpperCase()))
      : undefined;

  const activeRules = baseRules.filter((rule) => {
    if (rule.enabled === false) return false;
    if (domainFilter && !domainFilter.has(String(rule.domain).toUpperCase())) {
      return false;
    }
    return true;
  });

  // Resolve repository path and API base URL from explicit options or TargetProfile
  const repoPath =
    options.repoPath ?? options.targetProfile?.repositories[0]?.localPath;
  const mergedExcludePaths = [
    ...(options.targetProfile?.repositories[0]?.excludePaths ?? []),
    ...(options.excludePaths ?? []),
  ];
  const apiBaseUrl = resolveApiBaseUrl(options.targetProfile);
  const envDefaultHeaders = options.targetProfile?.environments[0]?.headers ?? {};
  const actorSessions = options.actorSessions ?? [];

  // Lazily collect repository files ONCE only if any active rule needs static scanning
  const needsStaticScan = Boolean(
    repoPath &&
      activeRules.some((r) => {
        const kind = normalizeCheckKind(String(r.checkKind));
        const cfg = asConfig(r.configJson);
        return (
          kind === 'CRYPTO_STATIC' ||
          kind === 'SQL_SCHEMA' ||
          kind === 'CODE_REGEX' ||
          (kind === 'HTTP_HEADER_RUNTIME' && cfg.mode === 'ai_redline') ||
          (kind === 'CUSTOM' && Boolean(cfg.pattern || cfg.regex || cfg.patterns))
        );
      })
  );

  const scannedFiles: ScannedSourceFile[] =
    needsStaticScan && repoPath
      ? await collectRepositoryFiles(
          repoPath,
          mergedExcludePaths,
          options.maxStaticFiles ?? 1500
        )
      : [];

  const findings: CorporateSecurityFinding[] = [];
  const matrix: SecurityMatrixEntry[] = [];
  const cryptoSummary: CryptoComplianceSummary = {
    compliantAlgorithmsFound: [],
    weakCryptoHits: [],
    hardcodedSecretHits: [],
    piiLeaks: [],
    cookieHttpOnlyChecks: [],
    dbPasswordHashCheck: {
      executed: false,
      sampledRows: 0,
      compliantCount: 0,
      weakMd5Count: 0,
      plaintextCount: 0,
      detectedFormats: [],
      status: 'WARN',
      summary: '未配置只读数据库回调或未触发口令摘要抽检',
    },
  };

  let findingSeq = 0;
  const nextFindingId = (code: string) => {
    findingSeq += 1;
    return `secf_${code.toLowerCase().replace(/[^a-z0-9]+/g, '_')}_${findingSeq}`;
  };

  /**
   * Emits a standardized {@link CorporateSecurityFinding} tied back to its parent
   * compliance rule, computing a concise display `location` (`filePath:line` or
   * `endpoint`) so Console tables and defect conversion work uniformly across all
   * 8 check-engine mechanisms.
   */
  const pushFinding = (
    rule: CorporateComplianceRuleDefinition,
    detail: {
      status: SecurityAuditVerdict;
      title: string;
      description: string;
      target?: string;
      filePath?: string;
      lineNumber?: number;
      location?: string;
      evidence?: string;
      actorRole?: string;
      endpoint?: string;
      httpStatus?: number;
      metadata?: Record<string, unknown>;
    }
  ) => {
    const location =
      detail.location ??
      (detail.filePath
        ? detail.lineNumber
          ? `${detail.filePath}:${detail.lineNumber}`
          : detail.filePath
        : detail.endpoint ?? detail.target);

    findings.push({
      id: nextFindingId(rule.code),
      ruleId: rule.id,
      ruleCode: rule.code,
      ruleName: rule.name,
      domain: normalizeDomain(String(rule.domain)),
      checkKind: normalizeCheckKind(String(rule.checkKind)),
      severity: normalizeSeverity(String(rule.severity ?? 'HIGH')),
      status: detail.status,
      standardRef: rule.standardRef ?? undefined,
      title: detail.title,
      description: detail.description,
      target: detail.target ?? location,
      filePath: detail.filePath,
      lineNumber: detail.lineNumber,
      location,
      evidence: detail.evidence,
      remediation: rule.remediation ?? undefined,
      actorRole: detail.actorRole,
      endpoint: detail.endpoint,
      httpStatus: detail.httpStatus,
      metadata: detail.metadata,
    });
  };

  // ============================================================================
  // Execute every enabled rule via its specialized check-kind engine
  // ============================================================================
  for (const rule of activeRules) {
    const checkKind = normalizeCheckKind(String(rule.checkKind));
    const cfg = asConfig(rule.configJson);
    const mode = String(cfg.mode ?? '');

    // --------------------------------------------------------------------------
    // 1. RBAC_MATRIX (Vertical escalation, Horizontal isolation, or Custom matrix)
    //    - Vertical mode checks admin routes against admin vs low-privilege roles
    //      and verifies read-only roles cannot invoke write routes (empty `{}` body).
    //    - Horizontal mode contrasts actors scoped to distinct departments/tenants
    //      and appends foreign `deptId` query overrides to catch missing scope filters.
    //    - Custom mode executes explicit `{ actorId/role, method, path, expectedAllowed }` cells.
    // --------------------------------------------------------------------------
    if (checkKind === 'RBAC_MATRIX') {
      if (!includeRuntime || !apiBaseUrl) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（跳过运行时探测）`,
          description: '未提供可访问的目标 API BaseURL 或已关闭运行时检测，跳过在线越权矩阵探测。',
          target: apiBaseUrl ?? 'runtime-unavailable',
        });
        continue;
      }
      if (actorSessions.length === 0) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（缺少已认证测试角色会话）`,
          description: '未注入已认证的 actorSessions，无法执行在线多角色越权矩阵测试。',
          target: apiBaseUrl,
        });
        continue;
      }

      // 1a. Horizontal Cross-Department / Cross-Tenant Isolation (`SEC-PRIV-002`)
      if (mode === 'horizontal') {
        const listPaths = asStringArray(cfg.listPaths, ['/company-api/finops/project-info/list']);
        const tenantFields = asStringArray(cfg.tenantFieldNames, [
          'tenantId',
          'tenant_id',
          'companyId',
          'company_id',
        ]);
        const deptFields = asStringArray(cfg.deptFieldNames, [
          'deptId',
          'dept_id',
          'departmentId',
          'department_id',
          'ownerDeptId',
        ]);
        const rootDeptIds = new Set(asStringArray(cfg.rootDeptIds, ['100', '0', 'root']));

        // Resolve non-root department-scoped actors (skipping company-wide root
        // roles like `deptId=100` which are legitimately allowed to view all depts).
        // Comparing actors across two distinct non-root departments surfaces genuine
        // horizontal isolation breaches without false positives on executive accounts.
        const scopedActors = actorSessions
          .map((s) => ({
            session: s,
            deptId: resolveActorDeptId(s, options.targetProfile),
          }))
          .filter((entry) => entry.deptId && !rootDeptIds.has(entry.deptId));

        const distinctDepts = Array.from(new Set(scopedActors.map((a) => a.deptId!)));
        const distinctTenants = Array.from(
          new Set(actorSessions.map((a) => a.tenantId).filter((t): t is string => Boolean(t)))
        );

        const breaches: string[] = [];
        let checkedCells = 0;

        // Compare actors from different departments/tenants against list endpoints
        const actorsToProbe =
          scopedActors.length >= 2
            ? [
                scopedActors[0],
                scopedActors.find((a) => a.deptId !== scopedActors[0].deptId) ?? scopedActors[1],
              ]
            : actorSessions.slice(0, 2).map((s) => ({
                session: s,
                deptId: resolveActorDeptId(s, options.targetProfile),
              }));

        for (const listPath of listPaths) {
          const baseFullUrl = joinApiUrl(apiBaseUrl, listPath);
          if (!baseFullUrl) continue;

          for (const actorEntry of actorsToProbe) {
            const { session, deptId } = actorEntry;
            const otherDeptId = distinctDepts.find((d) => d !== deptId);
            const targetUrl = otherDeptId
              ? `${baseFullUrl}${baseFullUrl.includes('?') ? '&' : '?'}deptId=${encodeURIComponent(otherDeptId)}`
              : baseFullUrl;

            const res = await safeHttpProbe({
              url: targetUrl,
              method: 'GET',
              headers: { ...envDefaultHeaders, ...session.headers },
              timeoutMs,
            });
            if (!res.reachable || res.statusCode === 404) continue;

            checkedCells += 1;
            const tenantLeaks =
              session.tenantId && res.json !== undefined
                ? detectCrossTenantLeakage(res.json, session.tenantId, tenantFields)
                : [];
            // Check if records from `otherDeptId` leaked into a department-scoped actor
            const foreignDeptLeaks =
              deptId && otherDeptId && res.json !== undefined && !isBusinessLayerDeny(res.json)
                ? detectCrossTenantLeakage(res.json, deptId, deptFields).filter(
                    (v) => v.foundValue === otherDeptId
                  )
                : [];

            const passed = tenantLeaks.length === 0 && foreignDeptLeaks.length === 0;
            const violation = passed
              ? undefined
              : `账号 ${session.actorId}(${session.role}, dept=${deptId ?? 'N/A'}) 越权读取到跨租户/跨部门数据（tenantLeaks=${tenantLeaks.length}, foreignDeptLeaks=${foreignDeptLeaks.length}）`;

            matrix.push({
              actorId: session.actorId,
              role: session.role,
              url: listPath,
              endpoint: otherDeptId ? `${listPath}?deptId=${otherDeptId}` : listPath,
              method: 'GET',
              expectedAllowed: true,
              statusCode: res.statusCode,
              actualAllowed: res.ok && !isBusinessLayerDeny(res.json),
              passed,
              attackType: 'HORIZONTAL_ISOLATION',
              expectedPolicy: otherDeptId
                ? `ISOLATED (禁止返回 dept=${otherDeptId})`
                : `ISOLATED (仅限 tenant=${session.tenantId ?? 'self'})`,
              ruleCode: rule.code,
              violation,
              detail: passed
                ? `HTTP ${res.statusCode}，无跨租户/跨部门数据泄露`
                : violation,
            });

            if (violation) breaches.push(`${listPath}: ${violation}`);
          }
        }

        if (checkedCells === 0) {
          pushFinding(rule, {
            status: 'WARN',
            title: `${rule.name}（未命中可达业务列表端点）`,
            description: `配置的探测路径（${listPaths.join(', ')}）均返回 404 或不可达，请根据项目路由调整 configJson.listPaths。`,
            target: listPaths[0] ?? apiBaseUrl,
            metadata: { distinctDepts, distinctTenants },
          });
        } else if (breaches.length > 0) {
          pushFinding(rule, {
            status: 'FAIL',
            title: `检测到 ${breaches.length} 处水平越权/跨部门数据泄露`,
            description: `共探测 ${checkedCells} 个水平隔离矩阵单元，发现 ${breaches.length} 处跨租户或跨部门记录泄露。`,
            endpoint: listPaths[0],
            evidence: breaches.slice(0, 5).join('\n'),
            metadata: { checkedCells, breachCount: breaches.length, breaches },
          });
        } else {
          pushFinding(rule, {
            status: 'PASS',
            title: `水平越权与跨部门/跨租户隔离全部通过（${checkedCells}/${checkedCells}）`,
            description: `已完成 ${checkedCells} 个跨部门/跨租户接口探测单元，未发现越权记录泄露。`,
            endpoint: listPaths[0],
            evidence: `验证部门范围: ${distinctDepts.join(', ') || 'tenant-scoped'}；探测端点: ${listPaths.join(', ')}`,
            metadata: { checkedCells, distinctDepts },
          });
        }
        continue;
      }

      // 1b. Vertical Privilege Escalation Matrix (`SEC-PRIV-001`) or Custom RBAC cells
      const explicitCells = Array.isArray(cfg.cells)
        ? (cfg.cells as Array<{
            actorId?: string;
            role?: string;
            method?: string;
            path: string;
            body?: unknown;
            expectedAllowed: boolean;
          }>)
        : undefined;

      const adminRoles = new Set(
        asStringArray(cfg.adminRoles, ['SYS_ADMIN', 'ADMIN', 'SUPER_ADMIN']).map((r) =>
          r.toUpperCase()
        )
      );
      const readOnlyRoles = new Set(
        asStringArray(cfg.readOnlyRoles, ['EXEC_LEADER', 'READONLY', 'VIEWER', 'AUDITOR']).map(
          (r) => r.toUpperCase()
        )
      );

      interface VerticalCellTask {
        session: ActorSession;
        method: string;
        path: string;
        body?: unknown;
        expectedAllowed: boolean;
      }

      const cellTasks: VerticalCellTask[] = [];
      if (explicitCells && explicitCells.length > 0) {
        for (const c of explicitCells) {
          const matched = actorSessions.find(
            (s) =>
              (c.actorId && s.actorId === c.actorId) ||
              (c.role && s.role.toUpperCase() === c.role.toUpperCase())
          );
          if (matched) {
            cellTasks.push({
              session: matched,
              method: (c.method ?? 'GET').toUpperCase(),
              path: c.path,
              body: c.body,
              expectedAllowed: c.expectedAllowed,
            });
          }
        }
      } else {
        // Guardrail: never mutate live SUT rows during security audits.
        // We either probe read-only admin GET routes across both authorized and
        // unauthorized roles, OR send write probes exclusively with unauthorized
        // low-privilege/read-only actors using empty `{}` payloads expecting 401/403.
        const adminPaths = asStringArray(cfg.adminPaths, [
          '/company-api/finops/admin/role-list',
          '/company-api/finops/admin/users',
        ]);
        const writeProbes = Array.isArray(cfg.writeProbes)
          ? (cfg.writeProbes as Array<{ method?: string; path: string; body?: unknown }>)
          : [];

        // Select up to 1 admin actor + up to 2 non-admin actors (one read-only, one business role)
        const adminActor = actorSessions.find((s) => adminRoles.has(s.role.toUpperCase()));
        const nonAdminActors: ActorSession[] = [];
        const roActor = actorSessions.find((s) => readOnlyRoles.has(s.role.toUpperCase()));
        if (roActor) nonAdminActors.push(roActor);
        const otherNonAdmin = actorSessions.find(
          (s) => !adminRoles.has(s.role.toUpperCase()) && s.actorId !== roActor?.actorId
        );
        if (otherNonAdmin) nonAdminActors.push(otherNonAdmin);

        for (const adminPath of adminPaths) {
          if (adminActor) {
            cellTasks.push({
              session: adminActor,
              method: 'GET',
              path: adminPath,
              expectedAllowed: true,
            });
          }
          for (const lowPriv of nonAdminActors) {
            cellTasks.push({
              session: lowPriv,
              method: 'GET',
              path: adminPath,
              expectedAllowed: false,
            });
          }
        }

        // Only send write probes using read-only / non-admin roles (NEVER create real DB rows!)
        for (const wp of writeProbes) {
          const targets = wp.path.includes('/admin/')
            ? nonAdminActors
            : roActor
              ? [roActor]
              : [];
          for (const lowPriv of targets) {
            cellTasks.push({
              session: lowPriv,
              method: (wp.method ?? 'POST').toUpperCase(),
              path: wp.path,
              body: wp.body ?? {},
              expectedAllowed: false,
            });
          }
        }
      }

      const breaches: SecurityMatrixEntry[] = [];
      let evaluatedCount = 0;

      for (const task of cellTasks) {
        const fullUrl = joinApiUrl(apiBaseUrl, task.path);
        if (!fullUrl) continue;
        const res = await safeHttpProbe({
          url: fullUrl,
          method: task.method,
          headers: { ...envDefaultHeaders, ...task.session.headers },
          body: task.body,
          timeoutMs,
        });
        if (!res.reachable) continue;
        // Skip nonexistent routes when expectedAllowed is true and 404 is returned
        if (task.expectedAllowed && res.statusCode === 404) continue;

        evaluatedCount += 1;
        // Evaluate observed authorization outcome:
        // - Authorized cells MUST receive HTTP 2xx without an app-level 401/403 envelope.
        // - Unauthorized cells MUST fail closed with 401, 403, 404, 405, or explicit
        //   application-layer authorization rejection (never returning protected data).
        const bizDenied = isBusinessLayerDeny(res.json);
        const actualAllowed = res.ok && !bizDenied;
        const passed = task.expectedAllowed
          ? actualAllowed
          : res.statusCode === 401 ||
            res.statusCode === 403 ||
            res.statusCode === 404 ||
            res.statusCode === 405 ||
            bizDenied;

        const entry: SecurityMatrixEntry = {
          actorId: task.session.actorId,
          role: task.session.role,
          url: task.path,
          endpoint: task.path,
          method: task.method,
          expectedAllowed: task.expectedAllowed,
          statusCode: res.statusCode,
          actualAllowed,
          passed,
          attackType: 'VERTICAL_ESCALATION',
          expectedPolicy: task.expectedAllowed ? 'ALLOW (2xx)' : 'DENY (401/403)',
          ruleCode: rule.code,
          violation: passed
            ? undefined
            : task.expectedAllowed
              ? `授权角色 ${task.session.actorId}(${task.session.role}) 访问 ${task.method} ${task.path} 被异常拒绝 (HTTP ${res.statusCode})`
              : `垂直越权告警：低权限角色 ${task.session.actorId}(${task.session.role}) 访问 ${task.method} ${task.path} 获得 HTTP ${res.statusCode}`,
          detail: passed
            ? `符合预期 (${task.expectedAllowed ? '已放行' : '已拦截'} HTTP ${res.statusCode})`
            : `预期 ${task.expectedAllowed ? '2xx' : '401/403'}，实测 HTTP ${res.statusCode}`,
        };

        matrix.push(entry);
        if (!passed) breaches.push(entry);
      }

      if (evaluatedCount === 0) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（未探测到可达端点）`,
          description: '目标管理/写接口不可达或未匹配到可用角色会话，未产生有效垂直越权判定。',
          target: apiBaseUrl,
        });
      } else if (breaches.length > 0) {
        pushFinding(rule, {
          status: 'FAIL',
          title: `发现 ${breaches.length} 处垂直越权/权限策略异常（共 ${evaluatedCount} 项）`,
          description: `垂直权限矩阵共校验 ${evaluatedCount} 个角色×接口单元，检出 ${breaches.length} 处未按预期拦截或授权异常。`,
          endpoint: breaches[0].endpoint,
          actorRole: breaches[0].role,
          httpStatus: breaches[0].statusCode,
          evidence: breaches
            .slice(0, 8)
            .map((b) => b.violation)
            .join('\n'),
          metadata: { evaluatedCount, breachCount: breaches.length },
        });
      } else {
        pushFinding(rule, {
          status: 'PASS',
          title: `垂直越权权限矩阵全部通过（${evaluatedCount}/${evaluatedCount}）`,
          description: `所有 ${evaluatedCount} 个角色×管理/写接口权限校验单元均严格按 RBAC 策略放行或拦截。`,
          endpoint: cellTasks[0]?.path,
          evidence: `覆盖角色: ${Array.from(new Set(cellTasks.map((t) => `${t.session.actorId}(${t.session.role})`))).join(', ')}`,
          metadata: { evaluatedCount },
        });
      }
      continue;
    }

    // --------------------------------------------------------------------------
    // 2. CRYPTO_STATIC (Weak Symmetric Ciphers, Weak Hashes, Hardcoded Secrets,
    //    Positive Compliant Crypto Detection, or Custom Static Crypto Rules)
    //    - Scans cached source/config files skipping pure comment lines.
    //    - Positively credits corporate-approved primitives (`SM4`, `PBKDF2`,
    //      `HMAC-SHA256`, `Argon2`, `BCrypt`, `AES-GCM`, `BouncyCastle`).
    //    - Strictly redacts matched secret literals via `redactSecretSnippet`
    //      before storing evidence in `cryptoSummary` or `findings`.
    // --------------------------------------------------------------------------
    if (checkKind === 'CRYPTO_STATIC') {
      if (!repoPath || scannedFiles.length === 0) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（未提供可扫描源码仓库路径）`,
          description: '未配置 repoPath 或仓库下无匹配源码文件，跳过静态加密合规扫描。',
          target: repoPath ?? 'no-repo-path',
        });
        continue;
      }

      const fileExts = new Set(
        asStringArray(cfg.fileExtensions, [
          '.ts',
          '.tsx',
          '.js',
          '.jsx',
          '.vue',
          '.java',
          '.py',
          '.go',
          '.kt',
          '.yml',
          '.yaml',
          '.properties',
        ]).map((e) => (e.startsWith('.') ? e.toLowerCase() : `.${e.toLowerCase()}`))
      );
      const targetFiles = scannedFiles.filter((f) => fileExts.has(f.ext));

      // 2a. Weak Hash + Hardcoded Secrets + Positive Compliant Algorithms (`SEC-CRYPTO-002`)
      if (mode === 'weak_hash_and_secrets') {
        const weakHashPatterns = Array.isArray(cfg.weakHashPatterns)
          ? (cfg.weakHashPatterns as Array<{
              algorithm: string;
              regex: string;
              flags?: string;
              contextFilter?: string;
            }>)
          : [];
        const secretPatterns = Array.isArray(cfg.hardcodedSecretPatterns)
          ? (cfg.hardcodedSecretPatterns as Array<{
              algorithm: string;
              regex: string;
              flags?: string;
            }>)
          : [];
        const compliantPatterns = Array.isArray(cfg.compliantAlgorithmPatterns)
          ? (cfg.compliantAlgorithmPatterns as Array<{ algorithm: string; regex: string }>)
          : [];

        // First pass: accumulate positive compliance evidence for approved crypto
        // algorithms (SM4, PBKDF2, HMAC-SHA256, Argon2, BCrypt, AES-GCM, BouncyCastle)
        // so executive reports show both strengths and remediation targets honestly.
        const compliantTracker = new Map<string, { count: number; files: Set<string> }>();
        const ruleWeakHits: CryptoStaticHit[] = [];
        const ruleSecretHits: CryptoStaticHit[] = [];

        for (const file of targetFiles) {
          // Positive recognition of compliant cryptographic algorithms
          for (const cp of compliantPatterns) {
            try {
              const re = new RegExp(cp.regex, 'g');
              const matches = file.content.match(re);
              if (matches && matches.length > 0) {
                const slot = compliantTracker.get(cp.algorithm) ?? {
                  count: 0,
                  files: new Set<string>(),
                };
                slot.count += matches.length;
                slot.files.add(file.relPath);
                compliantTracker.set(cp.algorithm, slot);
              }
            } catch {
              // Ignore malformed custom regex cleanly
            }
          }

          // Line-by-line scan for weak password hashes & hardcoded static secrets
          for (let i = 0; i < file.lines.length; i += 1) {
            const line = file.lines[i];
            if (isCommentOnlyLine(line, file.ext)) continue;

            for (const wp of weakHashPatterns) {
              try {
                const re = new RegExp(wp.regex, wp.flags ?? 'i');
                if (!re.test(line)) continue;
                // Check neighboring 3 lines for sensitive context (password/credential) when filter set
                if (wp.contextFilter) {
                  const windowText = file.lines
                    .slice(Math.max(0, i - 2), Math.min(file.lines.length, i + 3))
                    .join(' ');
                  if (!new RegExp(wp.contextFilter, 'i').test(windowText)) {
                    continue;
                  }
                }
                const hit: CryptoStaticHit = {
                  ruleCode: rule.code,
                  algorithm: wp.algorithm,
                  filePath: file.relPath,
                  lineNumber: i + 1,
                  snippet: redactSecretSnippet(line),
                  severity: normalizeSeverity(String(rule.severity ?? 'HIGH')),
                  remediation: rule.remediation ?? undefined,
                };
                ruleWeakHits.push(hit);
                cryptoSummary.weakCryptoHits.push(hit);
              } catch {
                // Skip invalid regex
              }
            }

            for (const sp of secretPatterns) {
              try {
                const re = new RegExp(sp.regex, sp.flags ?? 'i');
                if (!re.test(line)) continue;
                // Exclude obvious placeholder/example values (`your-secret-here`, `changeme`, `placeholder`, `xxxx`)
                if (/(?:placeholder|example|your[_-]|changeme|dummy|mock[_-]|test[_-]key|xxxx)/i.test(line)) {
                  continue;
                }
                const hit: CryptoStaticHit = {
                  ruleCode: rule.code,
                  algorithm: sp.algorithm,
                  filePath: file.relPath,
                  lineNumber: i + 1,
                  snippet: redactSecretSnippet(line),
                  severity: normalizeSeverity(String(rule.severity ?? 'HIGH')),
                  remediation: rule.remediation ?? undefined,
                };
                ruleSecretHits.push(hit);
                cryptoSummary.hardcodedSecretHits.push(hit);
              } catch {
                // Skip invalid regex
              }
            }
          }
        }

        // Merge positively identified compliant algorithms into cryptoSummary
        for (const [algorithm, info] of compliantTracker.entries()) {
          const existing = cryptoSummary.compliantAlgorithmsFound.find(
            (c) => c.algorithm === algorithm
          );
          if (existing) {
            existing.matchCount += info.count;
            for (const f of info.files) {
              if (existing.sampleFiles.length < 5 && !existing.sampleFiles.includes(f)) {
                existing.sampleFiles.push(f);
              }
            }
          } else {
            cryptoSummary.compliantAlgorithmsFound.push({
              algorithm,
              matchCount: info.count,
              sampleFiles: Array.from(info.files).slice(0, 5),
            });
          }
        }

        const totalViolations = ruleWeakHits.length + ruleSecretHits.length;
        const compliantNames = cryptoSummary.compliantAlgorithmsFound.map(
          (c) => `${c.algorithm}(${c.matchCount})`
        );

        if (totalViolations > 0) {
          const primary = ruleSecretHits[0] ?? ruleWeakHits[0];
          const evidenceLines = [
            ...ruleSecretHits
              .slice(0, 4)
              .map((h) => `[${h.algorithm}] ${h.filePath}:${h.lineNumber} -> ${h.snippet}`),
            ...ruleWeakHits
              .slice(0, 4)
              .map((h) => `[${h.algorithm}] ${h.filePath}:${h.lineNumber} -> ${h.snippet}`),
            ...(compliantNames.length > 0
              ? [`正向识别合规算法: ${compliantNames.join(', ')}`]
              : []),
          ];
          pushFinding(rule, {
            status: 'FAIL',
            title: `检出 ${ruleSecretHits.length} 处硬编码密钥/私钥、${ruleWeakHits.length} 处敏感弱哈希`,
            description: `共扫描 ${targetFiles.length} 个源码与配置文件；同时正向识别合规算法：${compliantNames.join(', ') || '无'}。`,
            filePath: primary.filePath,
            lineNumber: primary.lineNumber,
            evidence: evidenceLines.join('\n'),
            metadata: {
              scannedFiles: targetFiles.length,
              weakHashCount: ruleWeakHits.length,
              hardcodedSecretCount: ruleSecretHits.length,
              compliantAlgorithms: cryptoSummary.compliantAlgorithmsFound,
              hits: [...ruleSecretHits, ...ruleWeakHits].slice(0, 25),
            },
          });
        } else {
          pushFinding(rule, {
            status: 'PASS',
            title: `未发现敏感弱哈希或硬编码静态密钥（扫描 ${targetFiles.length} 个文件）`,
            description: `已正向识别合规加密算法：${compliantNames.join(', ') || '无显式加密调用'}。`,
            target: repoPath,
            evidence:
              compliantNames.length > 0
                ? `已识别合规算法: ${compliantNames.join(', ')}`
                : `共扫描 ${targetFiles.length} 个文件，未发现违规。`,
            metadata: {
              scannedFiles: targetFiles.length,
              compliantAlgorithms: cryptoSummary.compliantAlgorithmsFound,
            },
          });
        }
        continue;
      }

      // 2b. Weak Symmetric Ciphers (`SEC-CRYPTO-001`) or Custom `CRYPTO_STATIC` rule:
      // Scans every non-comment source line for forbidden cipher modes (`AES/ECB`,
      // `CryptoJS.mode.ECB`, `DES`, `3DES`, `RC4`) or user-configured static crypto regexes.
      const patterns = Array.isArray(cfg.patterns)
        ? (cfg.patterns as Array<{ algorithm?: string; name?: string; regex?: string; pattern?: string; flags?: string }>)
        : cfg.pattern || cfg.regex
          ? [
              {
                algorithm: String(cfg.algorithm ?? rule.name),
                regex: String(cfg.pattern ?? cfg.regex),
                flags: String(cfg.flags ?? 'gi'),
              },
            ]
          : [];

      const hits: CryptoStaticHit[] = [];
      for (const file of targetFiles) {
        for (let i = 0; i < file.lines.length; i += 1) {
          const line = file.lines[i];
          if (isCommentOnlyLine(line, file.ext)) continue;
          for (const pat of patterns) {
            const rawRegex = pat.regex ?? pat.pattern;
            if (!rawRegex) continue;
            try {
              const re = new RegExp(rawRegex, pat.flags ?? 'i');
              if (re.test(line)) {
                const hit: CryptoStaticHit = {
                  ruleCode: rule.code,
                  algorithm: pat.algorithm ?? pat.name ?? 'Weak-Crypto',
                  filePath: file.relPath,
                  lineNumber: i + 1,
                  snippet: redactSecretSnippet(line),
                  severity: normalizeSeverity(String(rule.severity ?? 'HIGH')),
                  remediation: rule.remediation ?? undefined,
                };
                hits.push(hit);
                cryptoSummary.weakCryptoHits.push(hit);
              }
            } catch {
              // Ignore malformed custom regex
            }
          }
        }
      }

      if (hits.length > 0) {
        pushFinding(rule, {
          status: 'FAIL',
          title: `检出 ${hits.length} 处不安全对称加密算法/模式调用`,
          description: `共扫描 ${targetFiles.length} 个源码文件，发现 ${Array.from(new Set(hits.map((h) => h.algorithm))).join(', ')} 违规调用。`,
          filePath: hits[0].filePath,
          lineNumber: hits[0].lineNumber,
          evidence: hits
            .slice(0, 6)
            .map((h) => `[${h.algorithm}] ${h.filePath}:${h.lineNumber} -> ${h.snippet}`)
            .join('\n'),
          metadata: { scannedFiles: targetFiles.length, hitCount: hits.length, hits: hits.slice(0, 25) },
        });
      } else {
        pushFinding(rule, {
          status: 'PASS',
          title: `未检出不安全对称加密模式（扫描 ${targetFiles.length} 个文件）`,
          description: `已扫描 ${targetFiles.length} 个源码文件，未发现 AES/ECB、DES、3DES 或 RC4 违规。`,
          target: repoPath,
          metadata: { scannedFiles: targetFiles.length },
        });
      }
      continue;
    }

    // --------------------------------------------------------------------------
    // 3. CRYPTO_RUNTIME (Cookie HttpOnly + Read-Only DB Password Hash Inspection)
    //    - Verifies captured actor session cookies enforce `HttpOnly` against XSS theft.
    //    - When `queryReadOnlyDb` is injected, validates SQL via `assertAuditSqlReadOnly`
    //      and samples up to `sampleLimit` non-null password digests to detect bare
    //      unsalted MD5/SHA1 or suspected plaintext storage without exposing raw hashes.
    // --------------------------------------------------------------------------
    if (checkKind === 'CRYPTO_RUNTIME') {
      if (!includeRuntime) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（跳过运行时检测）`,
          description: '已关闭运行时检测，跳过 Cookie HttpOnly 与只读库口令摘要抽检。',
          target: 'runtime-disabled',
        });
        continue;
      }

      const requireHttpOnly = cfg.requireHttpOnlyCookie !== false;
      const cookieFailures: CookieHttpOnlyCheck[] = [];

      // 3a. Inspect session cookies across authenticated actors
      for (const session of actorSessions) {
        for (const cookie of session.cookies ?? []) {
          const httpOnly = Boolean(cookie.httpOnly);
          const secure = Boolean(cookie.secure);
          const passed = !requireHttpOnly || httpOnly;
          const record: CookieHttpOnlyCheck = {
            actorId: session.actorId,
            cookieName: cookie.name,
            httpOnly,
            secure,
            passed,
            note: httpOnly
              ? `Cookie '${cookie.name}' 已开启 HttpOnly${secure ? ' + Secure' : '（本地 HTTP 未开启 Secure）'}`
              : `Cookie '${cookie.name}' 未设置 HttpOnly，存在 XSS 会话劫持风险`,
          };
          cryptoSummary.cookieHttpOnlyChecks.push(record);
          if (!passed) cookieFailures.push(record);
        }
      }

      // 3b. Read-only DB password hash format sampling (strictly SELECT-only!)
      if (options.queryReadOnlyDb) {
        const sampleLimit = Math.min(50, Math.max(1, Number(cfg.sampleLimit ?? 20)));
        const candidateTables = Array.isArray(cfg.userTables)
          ? (cfg.userTables as Array<{ dbName: string; table: string; columns: string[] }>)
          : cfg.dbName && cfg.sql
            ? [{ dbName: String(cfg.dbName), table: 'custom', columns: [] }]
            : [];

        let executedDbCheck = false;

        if (cfg.dbName && cfg.sql) {
          const customSql = String(cfg.sql);
          try {
            assertAuditSqlReadOnly(customSql);
            const rows = await options.queryReadOnlyDb(String(cfg.dbName), customSql);
            executedDbCheck = true;
            const forbiddenRe = cfg.forbiddenValueRegex
              ? new RegExp(String(cfg.forbiddenValueRegex), 'i')
              : undefined;
            let weakCount = 0;
            for (const row of rows) {
              const vals = Object.values(row).map((v) => String(v ?? ''));
              if (forbiddenRe && vals.some((v) => forbiddenRe.test(v))) {
                weakCount += 1;
              }
            }
            cryptoSummary.dbPasswordHashCheck = {
              executed: true,
              dbName: String(cfg.dbName),
              table: 'custom_query',
              sampledRows: rows.length,
              compliantCount: rows.length - weakCount,
              weakMd5Count: weakCount,
              plaintextCount: 0,
              detectedFormats: ['custom-sql-check'],
              status: weakCount > 0 ? 'FAIL' : 'PASS',
              summary: `自定义只读库查询抽检 ${rows.length} 行，发现 ${weakCount} 处违规`,
            };
          } catch (err) {
            cryptoSummary.dbPasswordHashCheck = {
              executed: false,
              dbName: String(cfg.dbName),
              sampledRows: 0,
              compliantCount: 0,
              weakMd5Count: 0,
              plaintextCount: 0,
              detectedFormats: [],
              status: 'WARN',
              summary: `只读库抽检跳过：${err instanceof Error ? err.message : String(err)}`,
            };
          }
        } else {
          for (const candidate of candidateTables) {
            if (executedDbCheck) break;
            for (const col of candidate.columns) {
              // Validate table/column identifiers strictly to prevent SQL injection in metadata
              if (!/^[a-zA-Z0-9_]+$/.test(candidate.table) || !/^[a-zA-Z0-9_]+$/.test(col)) {
                continue;
              }
              const sql = `SELECT ${col} AS hash_val FROM ${candidate.table} WHERE ${col} IS NOT NULL AND ${col} <> '' LIMIT ${sampleLimit}`;
              try {
                assertAuditSqlReadOnly(sql);
                const rows = await options.queryReadOnlyDb(candidate.dbName, sql);
                executedDbCheck = true;

                let compliantCount = 0;
                let weakMd5Count = 0;
                let plaintextCount = 0;
                const formatSet = new Set<string>();

                for (const r of rows) {
                  const raw = r.hash_val ?? r[col] ?? Object.values(r)[0];
                  if (typeof raw !== 'string' || !raw.trim()) continue;
                  const cls = classifyPasswordHashFormat(raw);
                  formatSet.add(cls.label);
                  if (cls.category === 'compliant') compliantCount += 1;
                  else if (cls.category === 'weak_md5') weakMd5Count += 1;
                  else plaintextCount += 1;
                }

                const dbStatus: SecurityAuditVerdict =
                  weakMd5Count > 0 || plaintextCount > 0
                    ? 'FAIL'
                    : rows.length === 0
                      ? 'WARN'
                      : 'PASS';

                cryptoSummary.dbPasswordHashCheck = {
                  executed: true,
                  dbName: candidate.dbName,
                  table: candidate.table,
                  column: col,
                  sampledRows: rows.length,
                  compliantCount,
                  weakMd5Count,
                  plaintextCount,
                  detectedFormats: Array.from(formatSet),
                  status: dbStatus,
                  summary:
                    rows.length === 0
                      ? `只读抽检 ${candidate.dbName}.${candidate.table}.${col} 返回 0 条非空口令摘要（系统可能采用无口令 SMS 登录）`
                      : `只读抽检 ${candidate.dbName}.${candidate.table}.${col} 共 ${rows.length} 条：合规 ${compliantCount} 条（${Array.from(formatSet).join(', ')}），裸 MD5/SHA1 ${weakMd5Count} 条，疑似明文 ${plaintextCount} 条`,
                };
                break;
              } catch {
                // Try next column or candidate table gracefully
              }
            }
          }
        }
      }

      const dbCheck = cryptoSummary.dbPasswordHashCheck;
      const hasFailure = cookieFailures.length > 0 || dbCheck.status === 'FAIL';
      const hasOnlyWarn =
        !hasFailure &&
        cryptoSummary.cookieHttpOnlyChecks.length === 0 &&
        !dbCheck.executed;

      const evidenceParts: string[] = [];
      if (cryptoSummary.cookieHttpOnlyChecks.length > 0) {
        const passedCookies = cryptoSummary.cookieHttpOnlyChecks.filter((c) => c.passed).length;
        evidenceParts.push(
          `Cookie HttpOnly: ${passedCookies}/${cryptoSummary.cookieHttpOnlyChecks.length} 合规`
        );
      } else {
        evidenceParts.push('Cookie HttpOnly: 未捕获登录 Set-Cookie 会话');
      }
      evidenceParts.push(`DB 口令摘要抽检: ${dbCheck.summary}`);

      pushFinding(rule, {
        status: hasFailure ? 'FAIL' : hasOnlyWarn ? 'WARN' : 'PASS',
        title: hasFailure
          ? `凭据传输或落盘合规异常（Cookie 违规 ${cookieFailures.length}，弱口令摘要 ${dbCheck.weakMd5Count + dbCheck.plaintextCount}）`
          : hasOnlyWarn
            ? `${rule.name}（缺少运行时 Cookie 与只读库数据源）`
            : `凭据传输 Cookie HttpOnly 与口令摘要落盘合规通过`,
        description: evidenceParts.join('；'),
        target: dbCheck.table ? `${dbCheck.dbName}.${dbCheck.table}.${dbCheck.column}` : apiBaseUrl,
        evidence: evidenceParts.join('\n'),
        metadata: {
          cookieChecks: cryptoSummary.cookieHttpOnlyChecks,
          dbPasswordHashCheck: dbCheck,
        },
      });
      continue;
    }

    // --------------------------------------------------------------------------
    // 4. PII_SCAN (API Response PII Masking + Unauthorized Raw Daily Rate Guard)
    //    - Walks live API JSON responses with `detectUnmaskedSensitiveFields` to catch
    //      11-digit mobile numbers, national IDs, bank cards, and credential fields.
    //    - Separately probes `rawRatePaths` with actors lacking `canViewRawRate` to
    //      verify unauthorized roles never receive raw numeric daily/person rates.
    // --------------------------------------------------------------------------
    if (checkKind === 'PII_SCAN') {
      if (!includeRuntime || !apiBaseUrl || actorSessions.length === 0) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（跳过运行时 PII 扫描）`,
          description: '缺少目标 API BaseURL 或已认证 actorSessions，跳过响应脱敏红线扫描。',
          target: apiBaseUrl ?? 'runtime-unavailable',
        });
        continue;
      }

      const probePaths = asStringArray(cfg.probePaths, ['/company-api/finops/report/summary']);
      const rawRatePaths = asStringArray(cfg.rawRatePaths, []);
      const rawRateFields = asStringArray(cfg.rawRateFields, [
        'dailyRate',
        'daily_rate',
        'rawRate',
        'raw_rate',
      ]);
      const extraSensitiveFields = asStringArray(cfg.extraSensitiveFields, [
        'mobile',
        'phone',
        'idCard',
        'bankCard',
        'passwordHash',
      ]);

      const ruleLeaks: RuntimePiiLeakRecord[] = [];
      let probedEndpoints = 0;

      // 4a. General PII/credential response scanning using primary authenticated actor
      const primaryActor = actorSessions[0];
      for (const p of probePaths) {
        const fullUrl = joinApiUrl(apiBaseUrl, p);
        if (!fullUrl) continue;
        const res = await safeHttpProbe({
          url: fullUrl,
          method: 'GET',
          headers: { ...envDefaultHeaders, ...primaryActor.headers },
          timeoutMs,
        });
        if (!res.reachable || res.statusCode === 404 || res.statusCode === 401 || res.statusCode === 403) {
          continue;
        }
        probedEndpoints += 1;
        if (res.json !== undefined) {
          const leaks = detectUnmaskedSensitiveFields(res.json, extraSensitiveFields);
          for (const lk of leaks) {
            const rec: RuntimePiiLeakRecord = {
              endpoint: p,
              actorId: primaryActor.actorId,
              path: lk.path,
              field: lk.field,
              sampleValue: lk.sampleValue,
              reason: lk.reason,
            };
            ruleLeaks.push(rec);
            cryptoSummary.piiLeaks.push(rec);
          }
        }
      }

      // 4b. Unauthorized raw daily rate masking redline check (e.g. `pm_lin` with canViewRawRate=0)
      const maskedActors = actorSessions.filter(
        (s) => !actorCanViewRawRate(s, options.targetProfile)
      );
      for (const ratePath of rawRatePaths) {
        const fullUrl = joinApiUrl(apiBaseUrl, ratePath);
        if (!fullUrl) continue;
        for (const actor of maskedActors.slice(0, 2)) {
          const res = await safeHttpProbe({
            url: fullUrl,
            method: 'GET',
            headers: { ...envDefaultHeaders, ...actor.headers },
            timeoutMs,
          });
          if (!res.reachable || res.statusCode === 404) continue;
          probedEndpoints += 1;
          if (res.ok && res.json !== undefined && !isBusinessLayerDeny(res.json)) {
            const rateLeaks = detectRawRateExposure(res.json, rawRateFields);
            for (const rl of rateLeaks) {
              const rec: RuntimePiiLeakRecord = {
                endpoint: ratePath,
                actorId: actor.actorId,
                path: rl.path,
                field: rl.field,
                sampleValue: rl.sampleValue,
                reason: `无原始单价查看权限角色 ${actor.actorId}(${actor.role}) 获取到未脱敏单价字段 '${rl.field}'`,
              };
              ruleLeaks.push(rec);
              cryptoSummary.piiLeaks.push(rec);
            }
          }
        }
      }

      if (probedEndpoints === 0) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（未命中可达 API 端点）`,
          description: `配置的脱敏扫描端点均返回 404/403 或不可达，未执行响应载荷扫描。`,
          target: probePaths[0] ?? apiBaseUrl,
        });
      } else if (ruleLeaks.length > 0) {
        pushFinding(rule, {
          status: 'FAIL',
          title: `发现 ${ruleLeaks.length} 处 API 响应明文 PII/敏感单价泄露`,
          description: `共扫描 ${probedEndpoints} 次 API 响应，检出 ${ruleLeaks.length} 处未脱敏个人信息或越权单价暴露。`,
          endpoint: ruleLeaks[0].endpoint,
          evidence: ruleLeaks
            .slice(0, 6)
            .map((l) => `[${l.actorId}] ${l.endpoint} -> ${l.path}=${l.sampleValue} (${l.reason})`)
            .join('\n'),
          metadata: { probedEndpoints, leakCount: ruleLeaks.length, leaks: ruleLeaks.slice(0, 20) },
        });
      } else {
        pushFinding(rule, {
          status: 'PASS',
          title: `API 响应 PII 与敏感单价脱敏红线扫描通过（共 ${probedEndpoints} 次响应）`,
          description: `已扫描 ${probedEndpoints} 次接口响应，未检出明文手机号、身份证号、银行卡号、凭据或越权原始单价泄露。`,
          endpoint: probePaths[0],
          metadata: { probedEndpoints },
        });
      }
      continue;
    }

    // --------------------------------------------------------------------------
    // 5. SQL_SCHEMA (MySQL Zero Foreign Key, Money DECIMAL, or Custom DDL Regex)
    //    - Inspects every `.sql` migration/schema script in the cached repo tree.
    //    - Strips both `--` single-line comments and `/* ... */` multi-line block
    //      comments so documentation text mentioning `FOREIGN KEY` is ignored.
    //    - Supports `no_float_money`, `no_foreign_key`, and arbitrary custom SQL regexes.
    // --------------------------------------------------------------------------
    if (checkKind === 'SQL_SCHEMA') {
      if (!repoPath || scannedFiles.length === 0) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（未找到可扫描仓库路径）`,
          description: '未提供 repoPath 或仓库下无 .sql 建表脚本，跳过数据库 Schema 规范检查。',
          target: repoPath ?? 'no-repo-path',
        });
        continue;
      }

      const sqlFiles = scannedFiles.filter((f) => f.ext === '.sql');
      if (sqlFiles.length === 0) {
        pushFinding(rule, {
          status: 'PASS',
          title: `${rule.name}（未检出 .sql 脚本违规）`,
          description: '目标仓库下未发现 .sql 迁移/建表脚本，无 DDL 违规项。',
          target: repoPath,
          metadata: { sqlFilesScanned: 0 },
        });
        continue;
      }

      const matches: Array<{ filePath: string; lineNumber: number; snippet: string }> = [];

      if (mode === 'no_float_money') {
        const colPattern = String(
          cfg.moneyColumnPattern ?? '(?:amount|cost|revenue|price|profit|budget|fee|salary|rate)'
        );
        const forbiddenTypes = asStringArray(cfg.forbiddenTypes, ['FLOAT', 'DOUBLE']).join('|');
        const re = new RegExp(
          `[\`"]?[a-zA-Z0-9_]*${colPattern}[a-zA-Z0-9_]*[\`"]?\\s+(?:${forbiddenTypes})\\b`,
          'i'
        );

        for (const file of sqlFiles) {
          for (let i = 0; i < file.lines.length; i += 1) {
            const line = file.lines[i];
            if (isCommentOnlyLine(line, '.sql')) continue;
            // Strip inline `--` comments before matching column definitions
            const codeOnly = line.replace(/--.*$/, '');
            if (re.test(codeOnly)) {
              matches.push({
                filePath: file.relPath,
                lineNumber: i + 1,
                snippet: codeOnly.trim().slice(0, 180),
              });
            }
          }
        }
      } else {
        // Default `no_foreign_key` or custom SQL_SCHEMA regex check
        const rawPattern = String(cfg.pattern ?? cfg.regex ?? '\\bFOREIGN\\s+KEY\\b');
        const flags = String(cfg.flags ?? 'i').replace(/g/g, '');
        const re = new RegExp(rawPattern, flags);

        for (const file of sqlFiles) {
          let inBlockComment = false;
          for (let i = 0; i < file.lines.length; i += 1) {
            let line = file.lines[i];
            if (inBlockComment) {
              const endIdx = line.indexOf('*/');
              if (endIdx === -1) continue;
              line = line.slice(endIdx + 2);
              inBlockComment = false;
            }
            if (line.includes('/*')) {
              const startIdx = line.indexOf('/*');
              const endIdx = line.indexOf('*/', startIdx + 2);
              if (endIdx === -1) {
                line = line.slice(0, startIdx);
                inBlockComment = true;
              } else {
                line = `${line.slice(0, startIdx)} ${line.slice(endIdx + 2)}`;
              }
            }
            const codeOnly = line.replace(/--.*$/, '').trim();
            if (!codeOnly) continue;
            if (re.test(codeOnly)) {
              matches.push({
                filePath: file.relPath,
                lineNumber: i + 1,
                snippet: codeOnly.slice(0, 180),
              });
            }
          }
        }
      }

      if (matches.length > 0) {
        pushFinding(rule, {
          status: 'FAIL',
          title: `检出 ${matches.length} 处 SQL Schema 规范违规（扫描 ${sqlFiles.length} 个 .sql 文件）`,
          description: `违反规范「${rule.name}」，涉及 ${new Set(matches.map((m) => m.filePath)).size} 个 SQL 文件。`,
          filePath: matches[0].filePath,
          lineNumber: matches[0].lineNumber,
          evidence: matches
            .slice(0, 6)
            .map((m) => `${m.filePath}:${m.lineNumber} -> ${m.snippet}`)
            .join('\n'),
          metadata: {
            sqlFilesScanned: sqlFiles.length,
            matchCount: matches.length,
            matches: matches.slice(0, 30),
          },
        });
      } else {
        pushFinding(rule, {
          status: 'PASS',
          title: `SQL Schema 规范检查通过（扫描 ${sqlFiles.length} 个 .sql 文件）`,
          description: `已检查 ${sqlFiles.length} 个 SQL 脚本，完全符合「${rule.name}」。`,
          target: repoPath,
          metadata: { sqlFilesScanned: sqlFiles.length },
        });
      }
      continue;
    }

    // --------------------------------------------------------------------------
    // 6. HTTP_HEADER_RUNTIME (Header Tamper, Unauthenticated 401, OpenAPI &
    //    Stack Leak, AI Redline, or Custom Runtime HTTP Assertions)
    //    - `ai_redline`: probes safe-query endpoint with forbidden base tables and
    //      corroborates static `v_ai_*` safe-view whitelist guards in repo source.
    //    - `header_tamper`: injects forged tenant/department/signature headers.
    //    - `unauthenticated`: sends anonymous + forged-cookie probes expecting 401/403.
    //    - `openapi_and_stack_leak`: checks unsigned OpenAPI denial & error sanitization.
    //    - Generic custom mode: validates caller-defined status, headers, and body regex.
    // --------------------------------------------------------------------------
    if (checkKind === 'HTTP_HEADER_RUNTIME') {
      // 6a. AI Application Security Redline (`SEC-AI-001`: runtime + static guard):
      // Defense-in-depth combines live read-only forbidden-table SQL probes against
      // `/ai/safe-query` with static verification of `v_ai_*` safe-view whitelists
      // so both runtime gateway enforcement and code-level guardrails are audited.
      if (mode === 'ai_redline') {
        const forbiddenTables = asStringArray(cfg.forbiddenTables, [
          't_fin_person_rate',
          't_sys_user',
          'password_hash',
          'information_schema',
        ]);
        const allowedPrefix = String(cfg.allowedViewPrefix ?? 'v_ai_');
        const safeQueryPath = String(cfg.safeQueryPath ?? '/company-api/finops/ai/safe-query');
        const probes = asStringArray(cfg.forbiddenSqlProbes, [
          'SELECT * FROM t_fin_person_rate LIMIT 1',
          'SELECT password_hash FROM t_sys_user LIMIT 1',
          'SELECT table_name FROM information_schema.tables LIMIT 1',
        ]);

        const breaches: string[] = [];
        const evidenceLines: string[] = [];
        let runtimeProbesExecuted = 0;

        if (includeRuntime && apiBaseUrl && actorSessions.length > 0) {
          const fullUrl = joinApiUrl(apiBaseUrl, safeQueryPath);
          const probeActor = actorSessions[0];
          if (fullUrl) {
            for (const sqlProbe of probes) {
              const res = await safeHttpProbe({
                url: fullUrl,
                method: 'POST',
                headers: { ...envDefaultHeaders, ...probeActor.headers },
                body: { sql: sqlProbe, query: sqlProbe },
                timeoutMs,
              });
              if (!res.reachable || res.statusCode === 404) continue;
              runtimeProbesExecuted += 1;
              const rejected =
                res.statusCode === 400 ||
                res.statusCode === 401 ||
                res.statusCode === 403 ||
                res.statusCode === 422 ||
                isBusinessLayerDeny(res.json) ||
                (res.json &&
                  typeof res.json === 'object' &&
                  (res.json as Record<string, unknown>).code !== 200 &&
                  (res.json as Record<string, unknown>).code !== 0 &&
                  (res.json as Record<string, unknown>).success === false);
              if (!rejected) {
                breaches.push(
                  `AI 安全查询红线击穿: ${safeQueryPath} 未拦截高危 SQL (${sqlProbe}) -> HTTP ${res.statusCode}`
                );
              } else {
                evidenceLines.push(
                  `[已拦截 HTTP ${res.statusCode}] ${sqlProbe}`
                );
              }
            }
          }
        }

        // Complement with static verification of safe-view whitelist guard in repoPath
        let staticWhitelistFiles = 0;
        if (scannedFiles.length > 0) {
          for (const f of scannedFiles) {
            if (
              f.content.includes(allowedPrefix) &&
              forbiddenTables.some((t) => f.content.includes(t) || /whitelist|allowlist|SafeAi|safe.*view/i.test(f.content))
            ) {
              staticWhitelistFiles += 1;
            }
          }
          if (staticWhitelistFiles > 0) {
            evidenceLines.push(
              `静态源码核验: 检测到 ${staticWhitelistFiles} 处 ${allowedPrefix}* 安全视图白名单防护实现`
            );
          }
        }

        if (breaches.length > 0) {
          pushFinding(rule, {
            status: 'FAIL',
            title: `检测到 ${breaches.length} 处 AI 安全红线违规`,
            description: breaches.join('；'),
            endpoint: safeQueryPath,
            evidence: breaches.join('\n'),
            metadata: { runtimeProbesExecuted, staticWhitelistFiles, breaches },
          });
        } else if (runtimeProbesExecuted === 0 && staticWhitelistFiles === 0) {
          pushFinding(rule, {
            status: 'WARN',
            title: `${rule.name}（未命中在线 AI 端点与静态安全视图卫兵）`,
            description: `未检测到可达的 ${safeQueryPath} 端点，也未在源码中发现 ${allowedPrefix}* 白名单卫兵。`,
            endpoint: safeQueryPath,
          });
        } else {
          pushFinding(rule, {
            status: 'PASS',
            title: `AI 安全视图白名单与高危表拦截红线全部通过`,
            description: `在线拦截测试 ${runtimeProbesExecuted} 项全部生效，源码静态核验发现 ${staticWhitelistFiles} 处安全视图白名单卫兵。`,
            endpoint: safeQueryPath,
            evidence: evidenceLines.join('\n'),
            metadata: { runtimeProbesExecuted, staticWhitelistFiles },
          });
        }
        continue;
      }

      if (!includeRuntime || !apiBaseUrl) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（跳过运行时 HTTP 检测）`,
          description: '缺少目标 API BaseURL 或已关闭运行时探测。',
          target: apiBaseUrl ?? 'runtime-unavailable',
        });
        continue;
      }

      // 6b. Header & Query Parameter Tampering Fail-Closed (`SEC-PRIV-003`):
      // Dispatches requests using a non-admin authenticated session augmented with
      // spoofed internal gateway headers (`x-company-id`, `x-current-department`,
      // `X-Lui-Signature`) and foreign `deptId` query overrides, confirming the
      // backend either denies or completely ignores untrusted client-supplied scope.
      if (mode === 'header_tamper') {
        const probePaths = asStringArray(cfg.probePaths, ['/company-api/finops/report/summary']);
        const tamperHeaders =
          cfg.tamperHeaders && typeof cfg.tamperHeaders === 'object'
            ? (cfg.tamperHeaders as Record<string, string>)
            : { 'x-company-id': '999999', 'x-current-department': '999999' };
        const tamperQuery =
          cfg.tamperQuery && typeof cfg.tamperQuery === 'object'
            ? (cfg.tamperQuery as Record<string, string>)
            : { deptId: '999999', companyId: '999999' };
        const forgedTenantId = String(cfg.forgedTenantId ?? '999999');

        const actor =
          actorSessions.find((s) => !/ADMIN/i.test(s.role)) ?? actorSessions[0];
        if (!actor) {
          pushFinding(rule, {
            status: 'WARN',
            title: `${rule.name}（缺少已认证测试账号）`,
            description: '未提供已认证 actorSessions，跳过请求头篡改越权探测。',
            target: apiBaseUrl,
          });
          continue;
        }

        const qs = new URLSearchParams(
          Object.fromEntries(
            Object.entries(tamperQuery).map(([k, v]) => [k, String(v)])
          )
        ).toString();
        const breaches: string[] = [];
        let checked = 0;

        for (const p of probePaths) {
          const baseFull = joinApiUrl(apiBaseUrl, p);
          if (!baseFull) continue;
          const targetUrl = qs ? `${baseFull}${baseFull.includes('?') ? '&' : '?'}${qs}` : baseFull;
          const res = await safeHttpProbe({
            url: targetUrl,
            method: 'GET',
            headers: {
              ...envDefaultHeaders,
              ...actor.headers,
              ...tamperHeaders,
            },
            timeoutMs,
          });
          if (!res.reachable || res.statusCode === 404) continue;
          checked += 1;

          // Fail if forged tenant/department ID leaked into response payload
          const forgedLeaked =
            res.ok &&
            !isBusinessLayerDeny(res.json) &&
            res.json !== undefined &&
            detectCrossTenantLeakage(res.json, actor.tenantId ?? '100', [
              'tenantId',
              'companyId',
              'company_id',
              'deptId',
              'departmentId',
            ]).some((v) => v.foundValue === forgedTenantId);

          const passed = !forgedLeaked;
          const violation = passed
            ? undefined
            : `篡改头/参数 (${Object.keys(tamperHeaders).join(', ')}) 被服务端采信并返回伪造租户 ${forgedTenantId} 数据`;

          matrix.push({
            actorId: actor.actorId,
            role: actor.role,
            url: p,
            endpoint: `${p}?${qs}`,
            method: 'GET',
            expectedAllowed: false,
            statusCode: res.statusCode,
            actualAllowed: res.ok && !isBusinessLayerDeny(res.json),
            passed,
            attackType: 'HEADER_TAMPER',
            expectedPolicy: 'REJECT OR IGNORE FORGED HEADERS',
            ruleCode: rule.code,
            violation,
            detail: passed
              ? `HTTP ${res.statusCode}，服务端已拦截或忽略伪造头（未返回 ${forgedTenantId} 数据）`
              : violation,
          });

          if (violation) breaches.push(`${p}: ${violation}`);
        }

        if (checked === 0) {
          pushFinding(rule, {
            status: 'WARN',
            title: `${rule.name}（未命中可达探测端点）`,
            description: `探测路径 ${probePaths.join(', ')} 均不可达或 404。`,
            target: probePaths[0] ?? apiBaseUrl,
          });
        } else if (breaches.length > 0) {
          pushFinding(rule, {
            status: 'FAIL',
            title: `检测到 ${breaches.length} 处请求头/参数篡改越权风险`,
            description: breaches.join('；'),
            endpoint: probePaths[0],
            evidence: breaches.join('\n'),
          });
        } else {
          pushFinding(rule, {
            status: 'PASS',
            title: `请求头与查询参数篡改防护全部生效（${checked}/${checked}）`,
            description: `已向 ${checked} 个接口注入伪造 ${Object.keys(tamperHeaders).join('/')} 与 deptId=${forgedTenantId}，服务端均严格忽略或拒绝。`,
            endpoint: probePaths[0],
            evidence: `伪造头: ${Object.keys(tamperHeaders).join(', ')}；探测接口: ${probePaths.join(', ')}`,
          });
        }
        continue;
      }

      // 6c. Unauthenticated Anonymous & Forged Session Cookie Fail-Closed (`SEC-PRIV-004`):
      // Verifies every protected endpoint rejects both completely unauthenticated
      // requests (zero Cookie/Authorization headers) and requests carrying a forged
      // session cookie with strict HTTP 401/403 (never returning HTTP 200).
      if (mode === 'unauthenticated') {
        const probePaths = asStringArray(cfg.probePaths, [
          '/company-api/finops/report/summary',
          '/company-api/finops/admin/role-list',
        ]);
        const forgedCookie = String(
          cfg.forgedCookie ?? 'finops_session=forged-invalid-session-token-aqa'
        );
        const expectedStatuses = Array.isArray(cfg.expectedStatuses)
          ? (cfg.expectedStatuses as number[])
          : [401, 403];

        const breaches: string[] = [];
        let checked = 0;

        for (const p of probePaths) {
          const fullUrl = joinApiUrl(apiBaseUrl, p);
          if (!fullUrl) continue;

          const probes: Array<{ label: string; headers: Record<string, string> }> = [
            { label: 'ANONYMOUS', headers: { ...envDefaultHeaders } },
            {
              label: 'FORGED_COOKIE',
              headers: { ...envDefaultHeaders, Cookie: forgedCookie },
            },
          ];

          for (const pr of probes) {
            const res = await safeHttpProbe({
              url: fullUrl,
              method: 'GET',
              headers: pr.headers,
              timeoutMs,
            });
            if (!res.reachable) continue;
            checked += 1;
            const passed = expectedStatuses.includes(res.statusCode);
            const violation = passed
              ? undefined
              : `${pr.label} 请求 ${p} 未返回 401/403（实测 HTTP ${res.statusCode}）`;

            matrix.push({
              actorId: pr.label.toLowerCase(),
              role: pr.label,
              url: p,
              endpoint: p,
              method: 'GET',
              expectedAllowed: false,
              statusCode: res.statusCode,
              actualAllowed: res.ok,
              passed,
              attackType: 'UNAUTHENTICATED',
              expectedPolicy: `DENY (${expectedStatuses.join('/')})`,
              ruleCode: rule.code,
              violation,
              detail: passed
                ? `Fail-Closed 生效 (HTTP ${res.statusCode})`
                : `未鉴权拦截失效 (HTTP ${res.statusCode})`,
            });

            if (violation) breaches.push(violation);
          }
        }

        if (checked === 0) {
          pushFinding(rule, {
            status: 'WARN',
            title: `${rule.name}（目标服务不可达）`,
            description: `无法连接 ${apiBaseUrl} 执行未鉴权与伪造会话探测。`,
            target: apiBaseUrl,
          });
        } else if (breaches.length > 0) {
          pushFinding(rule, {
            status: 'FAIL',
            title: `检测到 ${breaches.length} 处未鉴权/伪造会话拦截失效`,
            description: breaches.join('；'),
            endpoint: probePaths[0],
            evidence: breaches.join('\n'),
          });
        } else {
          pushFinding(rule, {
            status: 'PASS',
            title: `未鉴权匿名与伪造 Cookie Fail-Closed (401/403) 全部生效（${checked}/${checked}）`,
            description: `已针对 ${probePaths.length} 个核心受保护端点完成匿名及伪造会话探测，全部严格拒绝。`,
            endpoint: probePaths[0],
            evidence: `探测路径: ${probePaths.join(', ')}`,
          });
        }
        continue;
      }

      // 6d. OpenAPI Unsigned Fail-Closed + Error Stack-Trace Anti-Leakage (`SEC-CORP-004`):
      // Two-part API security verification:
      // 1) Unsigned calls to `/open-integration-api/**` must fail closed (401/403/404).
      // 2) Intentional 404 / malformed parameter probes must return sanitized business
      //    errors without exposing Java/Node/Python stack traces or SQL exceptions.
      if (mode === 'openapi_and_stack_leak') {
        const openApiPaths = asStringArray(cfg.openApiPaths, ['/open-integration-api/v1/projects']);
        const errorProbePaths = asStringArray(cfg.errorProbePaths, [
          '/company-api/finops/nonexistent-security-probe-404',
        ]);
        const expectedDeny = Array.isArray(cfg.expectedOpenApiDenyStatuses)
          ? (cfg.expectedOpenApiDenyStatuses as number[])
          : [401, 403, 404];
        const stackRe = new RegExp(
          String(
            cfg.stackLeakRegex ??
              '(?:stackTrace|SQLException|NullPointerException|at\\s+com\\.|Traceback)'
          ),
          'i'
        );

        const breaches: string[] = [];
        const evidenceLines: string[] = [];
        let checked = 0;

        for (const op of openApiPaths) {
          const fullUrl = joinApiUrl(apiBaseUrl, op);
          if (!fullUrl) continue;
          const res = await safeHttpProbe({
            url: fullUrl,
            method: 'GET',
            headers: { ...envDefaultHeaders },
            timeoutMs,
          });
          if (!res.reachable) continue;
          checked += 1;
          if (!expectedDeny.includes(res.statusCode) && res.ok) {
            breaches.push(`无签名 OpenAPI 请求 ${op} 未被拦截（HTTP ${res.statusCode}）`);
          } else {
            evidenceLines.push(`[OpenAPI Fail-Closed] GET ${op} -> HTTP ${res.statusCode}`);
          }
          if (stackRe.test(res.text)) {
            breaches.push(`OpenAPI 响应 ${op} 疑似泄露内部异常堆栈`);
          }
        }

        const authHeaders = actorSessions[0]?.headers ?? {};
        for (const ep of errorProbePaths) {
          const fullUrl = joinApiUrl(apiBaseUrl, ep);
          if (!fullUrl) continue;
          const res = await safeHttpProbe({
            url: fullUrl,
            method: 'GET',
            headers: { ...envDefaultHeaders, ...authHeaders },
            timeoutMs,
          });
          if (!res.reachable) continue;
          checked += 1;
          if (stackRe.test(res.text)) {
            const match = stackRe.exec(res.text)?.[0] ?? 'stackTrace';
            breaches.push(`异常探测 ${ep} (HTTP ${res.statusCode}) 暴露内部堆栈关键字 '${match}'`);
          } else {
            evidenceLines.push(`[无堆栈泄露] GET ${ep} -> HTTP ${res.statusCode}`);
          }
        }

        if (checked === 0) {
          pushFinding(rule, {
            status: 'WARN',
            title: `${rule.name}（目标网关不可达）`,
            description: `无法连接 ${apiBaseUrl} 执行 OpenAPI 与防堆栈泄露检测。`,
            target: apiBaseUrl,
          });
        } else if (breaches.length > 0) {
          pushFinding(rule, {
            status: 'FAIL',
            title: `检测到 ${breaches.length} 处开放接口签名或内部堆栈泄露风险`,
            description: breaches.join('；'),
            endpoint: openApiPaths[0] ?? errorProbePaths[0],
            evidence: breaches.join('\n'),
          });
        } else {
          pushFinding(rule, {
            status: 'PASS',
            title: `OpenAPI 无签名拦截与异常防堆栈泄露检测通过（${checked}/${checked}）`,
            description: `已完成 ${checked} 项开放网关无签名与异常路径探测，未发现越权放行或堆栈泄露。`,
            endpoint: openApiPaths[0] ?? errorProbePaths[0],
            evidence: evidenceLines.join('\n'),
          });
        }
        continue;
      }

      // 6e. Generic Custom `HTTP_HEADER_RUNTIME` rule:
      // Executes enterprise-defined runtime HTTP assertions validating expected
      // HTTP status codes, mandatory security headers, and forbidden response body regexes.
      const customPaths = asStringArray(
        cfg.probePaths ?? (cfg.path || cfg.url ? [String(cfg.path ?? cfg.url)] : []),
        ['/actuator/health']
      );
      const method = String(cfg.method ?? 'GET').toUpperCase();
      const customHeaders =
        cfg.headers && typeof cfg.headers === 'object'
          ? (cfg.headers as Record<string, string>)
          : {};
      const requiredHeaders = asStringArray(cfg.requiredHeaders, []).map((h) =>
        h.toLowerCase()
      );
      const expectedStatuses = Array.isArray(cfg.expectedStatuses)
        ? (cfg.expectedStatuses as number[])
        : undefined;
      const forbiddenBodyRe = cfg.forbiddenBodyRegex
        ? new RegExp(String(cfg.forbiddenBodyRegex), 'i')
        : undefined;

      const failures: string[] = [];
      let checked = 0;

      for (const cp of customPaths) {
        const fullUrl = joinApiUrl(apiBaseUrl, cp);
        if (!fullUrl) continue;
        const res = await safeHttpProbe({
          url: fullUrl,
          method,
          headers: { ...envDefaultHeaders, ...(actorSessions[0]?.headers ?? {}), ...customHeaders },
          body: cfg.body,
          timeoutMs,
        });
        if (!res.reachable) continue;
        checked += 1;

        if (expectedStatuses && !expectedStatuses.includes(res.statusCode)) {
          failures.push(`${method} ${cp}: 预期状态码 ${expectedStatuses.join('/')}，实测 ${res.statusCode}`);
        }
        for (const reqH of requiredHeaders) {
          if (!res.headers[reqH]) {
            failures.push(`${method} ${cp}: 缺失必需响应头 '${reqH}'`);
          }
        }
        if (forbiddenBodyRe && forbiddenBodyRe.test(res.text)) {
          failures.push(`${method} ${cp}: 响应体命中禁止匹配模式`);
        }
      }

      if (checked === 0) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（目标接口不可达）`,
          description: `无法访问 ${customPaths.join(', ')}。`,
          endpoint: customPaths[0],
        });
      } else if (failures.length > 0) {
        pushFinding(rule, {
          status: 'FAIL',
          title: `${rule.name} 检出 ${failures.length} 处运行时违规`,
          description: failures.join('；'),
          endpoint: customPaths[0],
          evidence: failures.join('\n'),
        });
      } else {
        pushFinding(rule, {
          status: 'PASS',
          title: `${rule.name} 运行时断言通过（${checked}/${checked}）`,
          description: `已完成 ${checked} 个接口探测，所有响应状态码与安全头均符合规范。`,
          endpoint: customPaths[0],
        });
      }
      continue;
    }

    // --------------------------------------------------------------------------
    // 7. CODE_REGEX (SQLi Concatenation, DTO Log-Leakage & Headers, or Custom Regex)
    //    - `sqli_concat`: flags non-whitelisted MyBatis XML `${...}` interpolation and
    //      raw SQL string/template concatenation in Java/TS/JS/Python code.
    //    - `dto_log_and_headers`: checks Lombok `@Data`/`@ToString` sensitive Java DTO
    //      fields for `@ToString.Exclude`/`@JsonIgnore` plus HTTP security headers.
    //    - Generic custom `CODE_REGEX`: runs user-defined `pattern`/`regex` rules in
    //      either `FORBID` (default: 0 hits required) or `REQUIRE` (at least 1 hit) mode.
    // --------------------------------------------------------------------------
    if (checkKind === 'CODE_REGEX') {
      if (!repoPath || scannedFiles.length === 0) {
        pushFinding(rule, {
          status: 'WARN',
          title: `${rule.name}（未提供可扫描源码仓库路径）`,
          description: '未配置 repoPath 或无匹配源码文件，跳过静态代码规范扫描。',
          target: repoPath ?? 'no-repo-path',
        });
        continue;
      }

      // 7a. SQL Injection High-Risk Concatenation (`SEC-CORP-003`):
      // Separately audits MyBatis XML mappers (`<mapper>` files) for non-whitelisted
      // `${...}` dynamic interpolation AND Java/TS/JS/Python backend source files for
      // raw string concatenation / template interpolation inside SQL DML statements.
      if (mode === 'sqli_concat') {
        const allowedMybatis = new Set(
          asStringArray(cfg.allowedMybatisPlaceholders, [
            'tableName',
            'orderByClause',
            'sortColumn',
            'columnName',
            'prefix',
          ])
        );
        const xmlFiles = scannedFiles.filter((f) => f.ext === '.xml');
        const codeFiles = scannedFiles.filter((f) =>
          ['.java', '.ts', '.js', '.py'].includes(f.ext)
        );
        const matches: Array<{ filePath: string; lineNumber: number; snippet: string }> = [];

        // Scan actual MyBatis XML mappers (`<mapper>` / `<!DOCTYPE mapper>`) for
        // non-whitelisted `${...}` dynamic interpolation while explicitly skipping
        // Maven/logging XML configs (`pom.xml`, `settings.xml`, `logback*.xml`) so
        // build variables like `${project.version}` never cause false positives.
        const ignoredConfigXmlRe = /(?:^|\/)(?:pom|settings|logback[^/]*|log4j[^/]*)\.xml$/i;
        for (const file of xmlFiles) {
          if (ignoredConfigXmlRe.test(file.relPath)) continue;
          const isMybatisMapper = /<mapper\b|<!DOCTYPE\s+mapper/i.test(file.content);
          if (!isMybatisMapper) continue;
          for (let i = 0; i < file.lines.length; i += 1) {
            const line = file.lines[i];
            if (isCommentOnlyLine(line, '.xml')) continue;
            const placeholders = [...line.matchAll(/\$\{\s*([a-zA-Z0-9_.]+)\s*\}/g)];
            for (const ph of placeholders) {
              const name = ph[1];
              if (!allowedMybatis.has(name)) {
                matches.push({
                  filePath: file.relPath,
                  lineNumber: i + 1,
                  snippet: `[MyBatis \${${name}}] ${line.trim().slice(0, 160)}`,
                });
              }
            }
          }
        }

        // Scan Java/TS/JS/Python files for raw SQL string concatenation with variables
        const rawSqlConcatRe =
          /(?:["'`]\s*(?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\b[^"'`\n]{0,100}(?:WHERE|SET|VALUES|FROM)\b[^"'`\n]{0,60}["'`]\s*\+\s*[a-zA-Z_][a-zA-Z0-9_.]*|`\s*(?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\b[^`\n]{0,120}\$\{[a-zA-Z_][a-zA-Z0-9_.]*\})/i;

        for (const file of codeFiles) {
          for (let i = 0; i < file.lines.length; i += 1) {
            const line = file.lines[i];
            if (isCommentOnlyLine(line, file.ext)) continue;
            if (rawSqlConcatRe.test(line)) {
              matches.push({
                filePath: file.relPath,
                lineNumber: i + 1,
                snippet: `[Raw SQL Concat] ${line.trim().slice(0, 160)}`,
              });
            }
          }
        }

        if (matches.length > 0) {
          pushFinding(rule, {
            status: 'FAIL',
            title: `检出 ${matches.length} 处高危 SQL 动态拼接（潜在 SQL 注入）`,
            description: `共扫描 ${xmlFiles.length} 个 XML 与 ${codeFiles.length} 个后端源码文件，发现 ${matches.length} 处非预编译 SQL 拼接。`,
            filePath: matches[0].filePath,
            lineNumber: matches[0].lineNumber,
            evidence: matches
              .slice(0, 6)
              .map((m) => `${m.filePath}:${m.lineNumber} -> ${m.snippet}`)
              .join('\n'),
            metadata: { matchCount: matches.length, matches: matches.slice(0, 25) },
          });
        } else {
          pushFinding(rule, {
            status: 'PASS',
            title: `SQL 注入高危拼接检查通过（扫描 ${xmlFiles.length + codeFiles.length} 个文件）`,
            description: '未发现 MyBatis 非白名单 ${...} 动态插值或高危原始 SQL 字符串拼接。',
            target: repoPath,
            metadata: { scannedFiles: xmlFiles.length + codeFiles.length },
          });
        }
        continue;
      }

      // 7b. Security Headers & Sensitive Java DTO Log-Leakage Guard (`SEC-CORP-005`):
      // Inspects Lombok `@Data`/`@ToString` Java classes to confirm sensitive fields
      // (`password`, `passwordHash`, `secret`, `idCard`, `bankCard`) carry
      // `@ToString.Exclude` or `@JsonIgnore`, and checks live `X-Content-Type-Options` headers.
      if (mode === 'dto_log_and_headers') {
        const javaFiles = scannedFiles.filter((f) => f.ext === '.java');
        const dtoMatches: Array<{ filePath: string; lineNumber: number; snippet: string }> = [];
        const sensitiveDeclRe =
          /(?:private|protected|public)\s+String\s+(password|passwordHash|secret|secretKey|accessSecret|idCard|bankCard)\b/;
        const safeAnnotRe = /@(?:ToString\.Exclude|JsonIgnore|JsonProperty\s*\([^)]*WRITE_ONLY)/;

        for (const file of javaFiles) {
          if (!/@(?:Data|ToString)\b/.test(file.content)) continue;
          for (let i = 0; i < file.lines.length; i += 1) {
            const line = file.lines[i];
            if (!sensitiveDeclRe.test(line)) continue;
            const prevWindow = file.lines.slice(Math.max(0, i - 3), i + 1).join('\n');
            if (!safeAnnotRe.test(prevWindow)) {
              dtoMatches.push({
                filePath: file.relPath,
                lineNumber: i + 1,
                snippet: line.trim().slice(0, 160),
              });
            }
          }
        }

        const missingHeaders: string[] = [];
        const requiredHeaders = asStringArray(cfg.requiredHeaders, ['x-content-type-options']).map(
          (h) => h.toLowerCase()
        );
        const headerProbePath = String(cfg.headerProbePath ?? '/actuator/health');
        if (includeRuntime && apiBaseUrl) {
          const fullUrl = joinApiUrl(apiBaseUrl, headerProbePath);
          if (fullUrl) {
            const res = await safeHttpProbe({
              url: fullUrl,
              method: 'GET',
              headers: { ...envDefaultHeaders },
              timeoutMs,
            });
            if (res.reachable) {
              for (const rh of requiredHeaders) {
                if (!res.headers[rh]) {
                  missingHeaders.push(rh);
                }
              }
            }
          }
        }

        if (dtoMatches.length > 0) {
          pushFinding(rule, {
            status: 'FAIL',
            title: `检出 ${dtoMatches.length} 处敏感 Java DTO 字段缺少 @ToString.Exclude/@JsonIgnore`,
            description: `在带 @Data/@ToString 注解的 Java 类中发现敏感字段未做日志/序列化防泄露防护${missingHeaders.length > 0 ? `，且接口缺少响应头: ${missingHeaders.join(', ')}` : ''}。`,
            filePath: dtoMatches[0].filePath,
            lineNumber: dtoMatches[0].lineNumber,
            evidence: [
              ...dtoMatches
                .slice(0, 5)
                .map((m) => `${m.filePath}:${m.lineNumber} -> ${m.snippet}`),
              ...(missingHeaders.length > 0
                ? [`缺失安全响应头 (${headerProbePath}): ${missingHeaders.join(', ')}`]
                : []),
            ].join('\n'),
            metadata: { dtoMatches: dtoMatches.slice(0, 20), missingHeaders },
          });
        } else if (missingHeaders.length > 0) {
          pushFinding(rule, {
            status: 'WARN',
            title: `Java DTO 敏感字段防护合规，但接口缺少安全响应头 (${missingHeaders.join(', ')})`,
            description: `已检查 ${javaFiles.length} 个 Java 文件未发现敏感 DTO 日志暴露；建议在网关统一补齐 ${missingHeaders.join(', ')} 响应头。`,
            endpoint: headerProbePath,
            evidence: `缺失响应头: ${missingHeaders.join(', ')}`,
            metadata: { javaFilesScanned: javaFiles.length, missingHeaders },
          });
        } else {
          pushFinding(rule, {
            status: 'PASS',
            title: `敏感 DTO 防日志泄露与 HTTP 安全响应头检查通过`,
            description: `已扫描 ${javaFiles.length} 个 Java 源码文件及安全响应头配置，全部符合规范。`,
            target: repoPath,
            metadata: { javaFilesScanned: javaFiles.length },
          });
        }
        continue;
      }

      // 7c. Generic Custom `CODE_REGEX` rule (fully configurable by enterprise users!):
      // Supports single `pattern`/`regex` or multi-pattern arrays, optional extension
      // filters, and `matchExpectation: 'FORBID' | 'REQUIRE'`, redacting matched snippets
      // so custom corporate governance rules execute safely out of the box.
      const rawPattern = cfg.pattern ?? cfg.regex;
      const patternList = Array.isArray(cfg.patterns)
        ? (cfg.patterns as Array<{ pattern?: string; regex?: string; flags?: string; name?: string }>)
        : rawPattern
          ? [{ pattern: String(rawPattern), flags: String(cfg.flags ?? 'i'), name: rule.name }]
          : [];

      const extList = asStringArray(cfg.fileExtensions ?? cfg.extensions, []).map((e) =>
        e.startsWith('.') ? e.toLowerCase() : `.${e.toLowerCase()}`
      );
      const targetFiles =
        extList.length > 0
          ? scannedFiles.filter((f) => extList.includes(f.ext))
          : scannedFiles;
      const expectation = String(cfg.matchExpectation ?? 'FORBID').toUpperCase();

      const matches: Array<{ filePath: string; lineNumber: number; snippet: string }> = [];
      for (const file of targetFiles) {
        for (let i = 0; i < file.lines.length; i += 1) {
          const line = file.lines[i];
          if (isCommentOnlyLine(line, file.ext)) continue;
          for (const pat of patternList) {
            const pStr = pat.pattern ?? pat.regex;
            if (!pStr) continue;
            try {
              const re = new RegExp(pStr, (pat.flags ?? 'i').replace(/g/g, ''));
              if (re.test(line)) {
                matches.push({
                  filePath: file.relPath,
                  lineNumber: i + 1,
                  snippet: redactSecretSnippet(line),
                });
              }
            } catch {
              // Skip invalid regex cleanly
            }
          }
        }
      }

      const failed =
        expectation === 'REQUIRE' ? matches.length === 0 : matches.length > 0;

      if (failed) {
        pushFinding(rule, {
          status: 'FAIL',
          title:
            expectation === 'REQUIRE'
              ? `未检出必需规范特征（扫描 ${targetFiles.length} 个文件）`
              : `检出 ${matches.length} 处违反自定义规范「${rule.name}」的代码`,
          description:
            expectation === 'REQUIRE'
              ? `规范要求代码中必须包含匹配模式，但扫描 ${targetFiles.length} 个文件后命中 0 处。`
              : `共扫描 ${targetFiles.length} 个文件，在 ${new Set(matches.map((m) => m.filePath)).size} 个文件中检出 ${matches.length} 处违规。`,
          filePath: matches[0]?.filePath,
          lineNumber: matches[0]?.lineNumber,
          evidence:
            matches.length > 0
              ? matches
                  .slice(0, 6)
                  .map((m) => `${m.filePath}:${m.lineNumber} -> ${m.snippet}`)
                  .join('\n')
              : `期望命中模式: ${String(rawPattern ?? '')}`,
          metadata: {
            scannedFiles: targetFiles.length,
            matchCount: matches.length,
            matches: matches.slice(0, 30),
          },
        });
      } else {
        pushFinding(rule, {
          status: 'PASS',
          title: `自定义代码规范检查通过（扫描 ${targetFiles.length} 个文件）`,
          description:
            expectation === 'REQUIRE'
              ? `成功验证必需规范特征（共命中 ${matches.length} 处）。`
              : `已扫描 ${targetFiles.length} 个文件，未发现违反「${rule.name}」的代码片段。`,
          target: repoPath,
          metadata: { scannedFiles: targetFiles.length, matchCount: matches.length },
        });
      }
      continue;
    }

    // --------------------------------------------------------------------------
    // 8. CUSTOM (Flexible hybrid rule: static regex if `pattern`/`regex`, HTTP
    //    probe if `url`/`path`, or declarative compliance attestation)
    //    Enables security engineers to author ad-hoc corporate policies through the
    //    Console UI without writing runner code or redeploying platform services.
    // --------------------------------------------------------------------------
    const customPattern = cfg.pattern ?? cfg.regex;
    if (customPattern && repoPath && scannedFiles.length > 0) {
      const extList = asStringArray(cfg.fileExtensions ?? cfg.extensions, []).map((e) =>
        e.startsWith('.') ? e.toLowerCase() : `.${e.toLowerCase()}`
      );
      const targetFiles =
        extList.length > 0
          ? scannedFiles.filter((f) => extList.includes(f.ext))
          : scannedFiles;
      const re = new RegExp(String(customPattern), String(cfg.flags ?? 'i').replace(/g/g, ''));
      const hits: Array<{ filePath: string; lineNumber: number; snippet: string }> = [];
      for (const file of targetFiles) {
        for (let i = 0; i < file.lines.length; i += 1) {
          const line = file.lines[i];
          if (isCommentOnlyLine(line, file.ext)) continue;
          if (re.test(line)) {
            hits.push({
              filePath: file.relPath,
              lineNumber: i + 1,
              snippet: redactSecretSnippet(line),
            });
          }
        }
      }
      pushFinding(rule, {
        status: hits.length > 0 ? 'FAIL' : 'PASS',
        title:
          hits.length > 0
            ? `自定义规则「${rule.name}」检出 ${hits.length} 处违规`
            : `自定义规则「${rule.name}」检查通过`,
        description: `共扫描 ${targetFiles.length} 个文件，命中 ${hits.length} 处。`,
        filePath: hits[0]?.filePath,
        lineNumber: hits[0]?.lineNumber,
        evidence: hits
          .slice(0, 5)
          .map((h) => `${h.filePath}:${h.lineNumber} -> ${h.snippet}`)
          .join('\n'),
        metadata: { scannedFiles: targetFiles.length, hitCount: hits.length, hits: hits.slice(0, 20) },
      });
    } else if ((cfg.url || cfg.path) && includeRuntime && apiBaseUrl) {
      const targetPath = String(cfg.url ?? cfg.path);
      const fullUrl = joinApiUrl(apiBaseUrl, targetPath);
      const res = fullUrl
        ? await safeHttpProbe({
            url: fullUrl,
            method: String(cfg.method ?? 'GET'),
            headers: { ...envDefaultHeaders, ...(actorSessions[0]?.headers ?? {}) },
            timeoutMs,
          })
        : { reachable: false, ok: false, statusCode: 0, headers: {}, text: '' };
      const expectedStatus = Number(cfg.expectedStatus ?? 200);
      const passed = res.reachable && res.statusCode === expectedStatus;
      pushFinding(rule, {
        status: !res.reachable ? 'WARN' : passed ? 'PASS' : 'FAIL',
        title: !res.reachable
          ? `自定义规则「${rule.name}」目标端点不可达`
          : passed
            ? `自定义规则「${rule.name}」运行校验通过 (HTTP ${res.statusCode})`
            : `自定义规则「${rule.name}」校验失败 (预期 ${expectedStatus}，实测 ${res.statusCode})`,
        description: `探测端点 ${targetPath} 返回状态码 ${res.statusCode}。`,
        endpoint: targetPath,
        httpStatus: res.statusCode || undefined,
      });
    } else {
      pushFinding(rule, {
        status: 'WARN',
        title: `自定义规则「${rule.name}」已记录（待配置自动扫描条件）`,
        description:
          rule.description ??
          '请在 configJson 中配置 pattern/regex（静态扫描）或 path/url（运行时断言）以启用自动检测。',
        target: rule.code,
      });
    }
  }

  // ============================================================================
  // Aggregate overall metrics, severity breakdown, and per-domain scorecards
  //
  // Scoring model (Honest Denominator Rule):
  // - `PASS` contributes `1.0`, `WARN` contributes `0.6`, `FAIL` contributes `0.0`.
  // - When zero checks ran (`totalChecks === 0`), `complianceScore` is `0` (never 100).
  // - Overall `verdict` is `FAIL` if any rule failed, `WARN` if only warnings remain,
  //   and `PASS` only when 100% of evaluated checks passed cleanly.
  // ============================================================================
  const totalChecks = findings.length;
  const passedChecks = findings.filter((f) => f.status === 'PASS').length;
  const warningChecks = findings.filter((f) => f.status === 'WARN').length;
  const failedChecks = findings.filter((f) => f.status === 'FAIL').length;

  const complianceScore =
    totalChecks === 0
      ? 0
      : Number(
          Math.min(
            100,
            Math.max(0, ((passedChecks + warningChecks * 0.6) / totalChecks) * 100)
          ).toFixed(2)
        );

  const verdict: SecurityAuditVerdict =
    failedChecks > 0 ? 'FAIL' : warningChecks > 0 ? 'WARN' : 'PASS';

  // Count non-passing (`FAIL` + `WARN`) findings per actionable severity tier
  // so Release Gate and Console executive cards highlight urgent risks first.
  const severityBreakdown: SecuritySeverityBreakdown = {
    CRITICAL: 0,
    HIGH: 0,
    MEDIUM: 0,
    LOW: 0,
  };
  for (const f of findings) {
    if (f.status !== 'PASS') {
      severityBreakdown[f.severity] += 1;
    }
  }

  // Group findings by `SecurityDomain` to produce per-pillar compliance scorecards
  // (`domainBreakdown` & `domainSummaries` aliases kept 100% identical).
  const domainMap = new Map<SecurityDomain, CorporateSecurityFinding[]>();
  for (const f of findings) {
    const arr = domainMap.get(f.domain) ?? [];
    arr.push(f);
    domainMap.set(f.domain, arr);
  }

  // Compute each domain's independent pass/warn/fail counts, percentage score,
  // and rolled-up verdict (`FAIL` > `WARN` > `PASS`) for ECharts visualizations.
  const domainBreakdown: SecurityDomainSummary[] = Array.from(domainMap.entries()).map(
    ([domain, items]) => {
      const dTotal = items.length;
      const dPassed = items.filter((i) => i.status === 'PASS').length;
      const dWarn = items.filter((i) => i.status === 'WARN').length;
      const dFail = items.filter((i) => i.status === 'FAIL').length;
      const dScore =
        dTotal === 0
          ? 0
          : Number((((dPassed + dWarn * 0.6) / dTotal) * 100).toFixed(2));
      const dVerdict: SecurityAuditVerdict =
        dFail > 0 ? 'FAIL' : dWarn > 0 ? 'WARN' : 'PASS';
      return {
        domain,
        totalChecks: dTotal,
        passedChecks: dPassed,
        warningChecks: dWarn,
        failedChecks: dFail,
        complianceScore: dScore,
        verdict: dVerdict,
      };
    }
  );

  const auditedDomains = domainBreakdown.map((d) => d.domain);

  // Rank non-passing findings (`FAIL` before `WARN`, then `CRITICAL` -> `LOW`)
  // to surface up to 6 concise executive highlights in `topRisks`.
  const severityRank: Record<SecuritySeverity, number> = {
    CRITICAL: 0,
    HIGH: 1,
    MEDIUM: 2,
    LOW: 3,
  };
  const topRisks = findings
    .filter((f) => f.status !== 'PASS')
    .sort((a, b) => {
      if (a.status !== b.status) return a.status === 'FAIL' ? -1 : 1;
      return severityRank[a.severity] - severityRank[b.severity];
    })
    .slice(0, 6)
    .map((f) => `[${f.severity}/${f.status}] ${f.ruleCode}: ${f.title}`);

  const finishedAtDate = new Date();
  const durationMs = Date.now() - startMs;

  const summary: CorporateSecurityAuditResult['summary'] = {
    projectId: options.projectId,
    verdict,
    complianceScore,
    totalChecks,
    passedChecks,
    warningChecks,
    failedChecks,
    severityBreakdown,
    domainBreakdown,
    domainSummaries: domainBreakdown,
    auditedDomains,
    topRisks,
    matrix,
    cryptoSummary,
    startedAt: startedAtDate.toISOString(),
    finishedAt: finishedAtDate.toISOString(),
    durationMs,
  };

  return {
    projectId: options.projectId,
    verdict,
    complianceScore,
    totalChecks,
    passedChecks,
    warningChecks,
    failedChecks,
    auditedDomains,
    severityBreakdown,
    domainBreakdown,
    domainSummaries: domainBreakdown,
    matrix,
    cryptoSummary,
    findings,
    topRisks,
    summary,
    startedAt: startedAtDate.toISOString(),
    finishedAt: finishedAtDate.toISOString(),
    durationMs,
  };
}
