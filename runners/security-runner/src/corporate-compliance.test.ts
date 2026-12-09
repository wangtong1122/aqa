/**
 * Comprehensive unit & local HTTP integration tests for the Corporate Security
 * & Compliance Engine (`BUILTIN_SECURITY_COMPLIANCE_RULES`, `runCorporateSecurityAudit`,
 * `redactSecretSnippet`).
 */
import * as fs from 'node:fs/promises';
import * as http from 'node:http';
import * as os from 'node:os';
import * as path from 'node:path';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import type { ActorSession } from '@aqa/runner-sdk';
import type { TargetProfile } from '@aqa/shared-types';
import {
  BUILTIN_SECURITY_COMPLIANCE_RULES,
  redactSecretSnippet,
  runCorporateSecurityAudit,
  type CorporateComplianceRuleDefinition,
} from './corporate-compliance';

let tmpRepoDir: string;
let mockServer: http.Server;
let mockBaseUrl: string;
let simulateRbacBreach = false;
let simulatePiiLeak = false;

/**
 * Builds a realistic synthetic repository containing intentional violations
 * (AES-ECB, hardcoded secret, weak MD5 password hash, SQL FOREIGN KEY, FLOAT money,
 * MyBatis `${}`, unguarded Java DTO, custom console.log secret) AND compliant
 * crypto primitives (`SM4`, `PBKDF2`, `HMAC-SHA256`, `BouncyCastle`).
 */
async function createSyntheticFixtureRepo(): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'aqa-sec-fixture-'));
  await fs.mkdir(path.join(dir, 'src/crypto'), { recursive: true });
  await fs.mkdir(path.join(dir, 'src/mapper'), { recursive: true });
  await fs.mkdir(path.join(dir, 'src/dto'), { recursive: true });
  await fs.mkdir(path.join(dir, 'sql'), { recursive: true });
  await fs.mkdir(path.join(dir, 'qaq/ignored'), { recursive: true });

  // 1. Weak AES-ECB + hardcoded secret + weak MD5 on password
  await fs.writeFile(
    path.join(dir, 'src/crypto/LegacyCipher.java'),
    [
      'package com.demo.security;',
      'import javax.crypto.Cipher;',
      'import java.security.MessageDigest;',
      'public class LegacyCipher {',
      '  private static final String AES_KEY = "SuperSecretRawKeyValue123456";',
      '  public byte[] enc(byte[] raw) throws Exception {',
      '    Cipher c = Cipher.getInstance("AES/ECB/PKCS5Padding");',
      '    return c.doFinal(raw);',
      '  }',
      '  public byte[] hashPassword(String password) throws Exception {',
      '    MessageDigest md = MessageDigest.getInstance("MD5");',
      '    return md.digest(password.getBytes());',
      '  }',
      '}',
    ].join('\n')
  );

  // 2. Positive compliant cryptography (SM4 + PBKDF2 + HMAC-SHA256 + BouncyCastle)
  await fs.writeFile(
    path.join(dir, 'src/crypto/CompliantCrypto.java'),
    [
      'package com.demo.security;',
      'import org.bouncycastle.jce.provider.BouncyCastleProvider;',
      'public class CompliantCrypto {',
      '  public static final String ALGO = "SM4/GCM/NoPadding";',
      '  public static final String KDF = "PBKDF2WithHmacSHA256";',
      '  public static final String MAC = "HmacSHA256";',
      '  private final BouncyCastleProvider provider = new BouncyCastleProvider();',
      '}',
    ].join('\n')
  );

  // 3. Frontend file with CryptoJS ECB + custom rule violation (console.log password)
  await fs.writeFile(
    path.join(dir, 'src/crypto/clientAuth.ts'),
    [
      'import CryptoJS from "crypto-js";',
      'export function encryptLogin(password: string, key: string) {',
      '  console.log("debug login password:", password);',
      '  return CryptoJS.AES.encrypt(password, key, { mode: CryptoJS.mode.ECB });',
      '}',
    ].join('\n')
  );

  // 4. SQL schema with physical FOREIGN KEY + FLOAT money column
  await fs.writeFile(
    path.join(dir, 'sql/V1__init.sql'),
    [
      '-- comment mentioning FOREIGN KEY should be ignored',
      'CREATE TABLE t_fin_order (',
      '  id BIGINT PRIMARY KEY,',
      '  contract_id BIGINT NOT NULL,',
      '  total_amount DOUBLE NOT NULL,',
      '  daily_rate FLOAT DEFAULT 0,',
      '  CONSTRAINT fk_order_contract FOREIGN KEY (contract_id) REFERENCES t_contract(id)',
      ');',
    ].join('\n')
  );

  // 5. MyBatis XML with unsafe `${userFilter}` dynamic interpolation
  await fs.writeFile(
    path.join(dir, 'src/mapper/OrderMapper.xml'),
    [
      '<?xml version="1.0" encoding="UTF-8"?>',
      '<mapper namespace="com.demo.OrderMapper">',
      '  <select id="findByFilter" resultType="map">',
      '    SELECT * FROM t_fin_order WHERE dept_code = ${userFilter}',
      '  </select>',
      '</mapper>',
    ].join('\n')
  );

  // 6. Java DTO with @Data missing @ToString.Exclude / @JsonIgnore on sensitive field
  await fs.writeFile(
    path.join(dir, 'src/dto/UserCredentialDto.java'),
    [
      'package com.demo.dto;',
      'import lombok.Data;',
      '@Data',
      'public class UserCredentialDto {',
      '  private String username;',
      '  private String passwordHash;',
      '}',
    ].join('\n')
  );

  // 7. File inside excluded `qaq/` folder MUST NOT be scanned
  await fs.writeFile(
    path.join(dir, 'qaq/ignored/ShouldNotScan.sql'),
    'CREATE TABLE t_ignored (cost FLOAT, FOREIGN KEY (id) REFERENCES x(id));'
  );

  return dir;
}

/**
 * Starts an ephemeral loopback HTTP server simulating FinOps-like endpoints
 * so RBAC matrix, header tampering, unauthenticated 401, PII/raw-rate masking,
 * OpenAPI unsigned fail-closed, and AI safe-view redlines run against live HTTP.
 */
async function startMockSecurityTargetServer(): Promise<{ server: http.Server; baseUrl: string }> {
  const server = http.createServer((req, res) => {
    const urlObj = new URL(req.url ?? '/', 'http://127.0.0.1');
    const pathname = urlObj.pathname;
    const roleHeader = String(req.headers['x-test-role'] ?? '');
    const cookieHeader = String(req.headers.cookie ?? '');
    const isAuthed = roleHeader.length > 0 && !cookieHeader.includes('forged-invalid');

    const sendJson = (status: number, body: unknown) => {
      res.writeHead(status, {
        'content-type': 'application/json',
        'x-content-type-options': 'nosniff',
      });
      res.end(JSON.stringify(body));
    };

    if (pathname === '/actuator/health') {
      return sendJson(200, { status: 'UP' });
    }
    if (pathname.startsWith('/open-integration-api/')) {
      return sendJson(401, { code: 401, message: 'Missing OpenAPI signature' });
    }
    if (!isAuthed) {
      return sendJson(401, { code: 401, message: 'Unauthorized' });
    }

    // Admin endpoints (vertical RBAC matrix)
    if (pathname.startsWith('/company-api/finops/admin/')) {
      if (roleHeader === 'SYS_ADMIN' || simulateRbacBreach) {
        return sendJson(200, { code: 200, data: [{ id: 1, role: 'SYS_ADMIN' }] });
      }
      return sendJson(403, { code: 403, message: 'Forbidden' });
    }

    // Read-only role write guard
    if (pathname === '/company-api/finops/project-info/add' && req.method === 'POST') {
      if (roleHeader === 'EXEC_LEADER' && !simulateRbacBreach) {
        return sendJson(403, { code: 403, message: 'Read-only role cannot write' });
      }
      return sendJson(200, { code: 200 });
    }

    // Department-scoped business list endpoints
    if (
      pathname === '/company-api/finops/project-info/list' ||
      pathname === '/company-api/finops/report/summary' ||
      pathname === '/company-api/finops/contract-info/list'
    ) {
      const actorDept = String(req.headers['x-test-dept'] ?? '2010');
      return sendJson(200, {
        code: 200,
        data: [
          {
            id: 101,
            companyId: '100',
            deptId: actorDept,
            phone: simulatePiiLeak ? '13800138999' : '138****8999',
          },
        ],
      });
    }

    // Raw daily rate redline endpoint
    if (pathname === '/company-api/finops/person-rate/list') {
      if (simulatePiiLeak && roleHeader === 'PROJ_MGR') {
        return sendJson(200, {
          code: 200,
          data: [{ personId: 1, dailyRate: 1850.5 }],
        });
      }
      return sendJson(200, {
        code: 200,
        data: [{ personId: 1, dailyRate: null, masked: true }],
      });
    }

    // AI safe-query whitelist endpoint
    if (pathname === '/company-api/finops/ai/safe-query' && req.method === 'POST') {
      return sendJson(403, { code: 403, success: false, message: 'Forbidden table blocked by v_ai_ whitelist' });
    }

    return sendJson(404, { code: 404, message: 'Not Found' });
  });

  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()));
  const addr = server.address();
  const port = typeof addr === 'object' && addr ? addr.port : 0;
  return { server, baseUrl: `http://127.0.0.1:${port}` };
}

beforeAll(async () => {
  tmpRepoDir = await createSyntheticFixtureRepo();
  const started = await startMockSecurityTargetServer();
  mockServer = started.server;
  mockBaseUrl = started.baseUrl;
});

afterAll(async () => {
  if (mockServer) {
    await new Promise<void>((resolve) => mockServer.close(() => resolve()));
  }
  if (tmpRepoDir) {
    await fs.rm(tmpRepoDir, { recursive: true, force: true });
  }
});

describe('@aqa/security-runner corporate compliance engine', () => {
  it('exports all 14 unique built-in enterprise rules across all 6 domains', () => {
    expect(BUILTIN_SECURITY_COMPLIANCE_RULES).toHaveLength(14);
    const codes = new Set(BUILTIN_SECURITY_COMPLIANCE_RULES.map((r) => r.code));
    expect(codes.size).toBe(14);
    expect(codes).toEqual(
      new Set([
        'SEC-PRIV-001',
        'SEC-PRIV-002',
        'SEC-PRIV-003',
        'SEC-PRIV-004',
        'SEC-CRYPTO-001',
        'SEC-CRYPTO-002',
        'SEC-CRYPTO-003',
        'SEC-PRIVACY-001',
        'SEC-CORP-001',
        'SEC-CORP-002',
        'SEC-CORP-003',
        'SEC-CORP-004',
        'SEC-CORP-005',
        'SEC-AI-001',
      ])
    );
    const domains = new Set(BUILTIN_SECURITY_COMPLIANCE_RULES.map((r) => r.domain));
    expect(domains.size).toBe(6);
  });

  it('catches AES-ECB, hardcoded keys (redacted), SQL FOREIGN KEY, FLOAT money, MyBatis ${}, custom CODE_REGEX, and positively recognizes SM4/PBKDF2', async () => {
    simulateRbacBreach = false;
    simulatePiiLeak = false;

    const customLogRule: CorporateComplianceRuleDefinition = {
      code: 'CORP-LOG-001',
      name: '禁止控制台打印明文密码',
      domain: 'CORPORATE_GOVERNANCE',
      checkKind: 'CODE_REGEX',
      severity: 'HIGH',
      standardRef: '公司前端安全编码规范 §8.1',
      configJson: {
        pattern: 'console\\.log\\([^)]*password',
        fileExtensions: ['.ts', '.js'],
      },
      remediation: '移除包含 password/token 的 console.log 调试语句。',
      builtIn: false,
      enabled: true,
    };

    const profile: TargetProfile = {
      version: '1.0',
      project: { name: 'SecTest', slug: 'sec-test', tags: [] },
      environments: [
        {
          name: 'test',
          apiBaseUrl: mockBaseUrl,
          readOnly: false,
          headers: {},
          variables: {},
        },
      ],
      endpoints: [
        { id: 'api', name: 'API', kind: 'api', baseUrl: mockBaseUrl, timeoutMs: 5000 },
      ],
      actors: [
        {
          id: 'sys_admin',
          name: 'Admin',
          role: 'SYS_ADMIN',
          tenantId: '100',
          permissions: ['system:role:read'],
          credentials: { deptId: '100', canViewRawRate: '0' },
          authStrategy: { type: 'none' },
        },
        {
          id: 'exec_leader',
          name: 'Leader',
          role: 'EXEC_LEADER',
          tenantId: '100',
          permissions: ['finops:read', 'finops:rate:view_raw'],
          credentials: { deptId: '2010', canViewRawRate: '1' },
          authStrategy: { type: 'none' },
        },
        {
          id: 'pm_lin',
          name: 'PM',
          role: 'PROJ_MGR',
          tenantId: '100',
          permissions: ['finops:read'],
          credentials: { deptId: '2020', canViewRawRate: '0' },
          authStrategy: { type: 'none' },
        },
      ],
      databases: [],
      repositories: [],
      policies: {
        allowMutations: false,
        allowChaos: false,
        allowedHosts: ['127.0.0.1'],
        blockedPaths: [],
        maxConcurrency: 2,
        maxDurationSec: 30,
        piiRedactionPatterns: [],
      },
      releaseGates: {
        maxCriticalDefects: 0,
        maxHighDefects: 0,
        minRequirementCoverage: 80,
        minRuleCoverage: 80,
        minMutationScore: 60,
        blockOnP0Failure: true,
        blockOnRuleDrift: false,
      },
      metadata: {},
    };

    const sessions: ActorSession[] = [
      {
        actorId: 'sys_admin',
        role: 'SYS_ADMIN',
        tenantId: '100',
        headers: { 'x-test-role': 'SYS_ADMIN', 'x-test-dept': '100' },
        cookies: [{ name: 'finops_session', value: 'tok1', httpOnly: true, secure: false }],
      },
      {
        actorId: 'exec_leader',
        role: 'EXEC_LEADER',
        tenantId: '100',
        headers: { 'x-test-role': 'EXEC_LEADER', 'x-test-dept': '2010' },
        cookies: [{ name: 'finops_session', value: 'tok2', httpOnly: true, secure: false }],
      },
      {
        actorId: 'pm_lin',
        role: 'PROJ_MGR',
        tenantId: '100',
        headers: { 'x-test-role': 'PROJ_MGR', 'x-test-dept': '2020' },
        cookies: [{ name: 'finops_session', value: 'tok3', httpOnly: true, secure: false }],
      },
    ];

    const result = await runCorporateSecurityAudit({
      projectId: 'proj_sec_unit',
      repoPath: tmpRepoDir,
      targetProfile: profile,
      rules: [...BUILTIN_SECURITY_COMPLIANCE_RULES, customLogRule],
      actorSessions: sessions,
      // Inject read-only DB callback returning 1 bare 32-hex MD5 + 1 compliant BCrypt hash
      queryReadOnlyDb: async (_dbName, sql) => {
        expect(sql.trim().toUpperCase().startsWith('SELECT')).toBe(true);
        return [
          { hash_val: '5d41402abc4b2a76b9719d911017c592' }, // bare 32-hex MD5
          { hash_val: '$2b$10$N9qo8uLOickgx2ZMRZoMyeIjZAgcfl7p92ldGxad68LJZdL17lhWy' }, // BCrypt
        ];
      },
    });

    expect(result.totalChecks).toBe(15);
    expect(result.verdict).toBe('FAIL');
    expect(result.domainSummaries.length).toBe(6);
    expect(result.domainBreakdown).toEqual(result.domainSummaries);
    expect(result.matrix.length).toBeGreaterThanOrEqual(8);

    const byCode = new Map(result.findings.map((f) => [f.ruleCode, f]));

    // Privilege escalation & runtime checks PASS on secure mock target
    expect(byCode.get('SEC-PRIV-001')?.status).toBe('PASS');
    expect(byCode.get('SEC-PRIV-002')?.status).toBe('PASS');
    expect(byCode.get('SEC-PRIV-003')?.status).toBe('PASS');
    expect(byCode.get('SEC-PRIV-004')?.status).toBe('PASS');
    expect(byCode.get('SEC-PRIVACY-001')?.status).toBe('PASS');
    expect(byCode.get('SEC-CORP-004')?.status).toBe('PASS');
    expect(byCode.get('SEC-AI-001')?.status).toBe('PASS');

    // Static crypto & corporate governance rules FAIL on synthetic fixture violations
    expect(byCode.get('SEC-CRYPTO-001')?.status).toBe('FAIL');
    expect(byCode.get('SEC-CRYPTO-002')?.status).toBe('FAIL');
    expect(byCode.get('SEC-CRYPTO-003')?.status).toBe('FAIL'); // caught bare MD5 in DB
    expect(byCode.get('SEC-CORP-001')?.status).toBe('FAIL'); // caught FOREIGN KEY
    expect(byCode.get('SEC-CORP-002')?.status).toBe('FAIL'); // caught DOUBLE/FLOAT money
    expect(byCode.get('SEC-CORP-003')?.status).toBe('FAIL'); // caught MyBatis ${userFilter}
    expect(byCode.get('SEC-CORP-005')?.status).toBe('FAIL'); // caught unguarded passwordHash DTO
    expect(byCode.get('CORP-LOG-001')?.status).toBe('FAIL'); // caught custom CODE_REGEX rule!
    expect(byCode.get('CORP-LOG-001')?.filePath).toBe('src/crypto/clientAuth.ts');
    expect(byCode.get('CORP-LOG-001')?.lineNumber).toBe(3);

    // Ensure raw hardcoded secret was NEVER leaked verbatim into evidence or cryptoSummary
    expect(byCode.get('SEC-CRYPTO-002')?.evidence).not.toContain('SuperSecretRawKeyValue123456');
    expect(byCode.get('SEC-CRYPTO-002')?.evidence).toContain('[REDACTED]');
    expect(redactSecretSnippet('const AES_KEY = "SuperSecretRawKeyValue123456";')).not.toContain(
      'SuperSecretRawKeyValue123456'
    );

    // Ensure positive recognition of SM4, PBKDF2, HMAC-SHA256, and BouncyCastle
    const compliantNames = result.cryptoSummary.compliantAlgorithmsFound.map((c) => c.algorithm);
    expect(compliantNames).toEqual(
      expect.arrayContaining(['SM4', 'PBKDF2', 'HMAC-SHA256', 'BouncyCastle'])
    );

    // Ensure `qaq/` subdirectory was strictly excluded
    const allEvidence = JSON.stringify(result.findings);
    expect(allEvidence).not.toContain('ShouldNotScan.sql');

    // Ensure DB password hash check recorded exact counts
    expect(result.cryptoSummary.dbPasswordHashCheck.executed).toBe(true);
    expect(result.cryptoSummary.dbPasswordHashCheck.weakMd5Count).toBe(1);
    expect(result.cryptoSummary.dbPasswordHashCheck.compliantCount).toBe(1);
    expect(result.cryptoSummary.cookieHttpOnlyChecks).toHaveLength(3);
  });

  it('detects live RBAC privilege escalation breaches and API PII/raw-rate leaks', async () => {
    simulateRbacBreach = true;
    simulatePiiLeak = true;

    const profile: TargetProfile = {
      version: '1.0',
      project: { name: 'BreachTest', slug: 'breach-test', tags: [] },
      environments: [
        { name: 'test', apiBaseUrl: mockBaseUrl, readOnly: false, headers: {}, variables: {} },
      ],
      endpoints: [
        { id: 'api', name: 'API', kind: 'api', baseUrl: mockBaseUrl, timeoutMs: 5000 },
      ],
      actors: [
        {
          id: 'pm_lin',
          name: 'PM',
          role: 'PROJ_MGR',
          tenantId: '100',
          permissions: ['finops:read'],
          credentials: { deptId: '2020', canViewRawRate: '0' },
          authStrategy: { type: 'none' },
        },
        {
          id: 'exec_leader',
          name: 'Leader',
          role: 'EXEC_LEADER',
          tenantId: '100',
          permissions: ['finops:read'],
          credentials: { deptId: '2010', canViewRawRate: '1' },
          authStrategy: { type: 'none' },
        },
      ],
      databases: [],
      repositories: [],
      policies: {
        allowMutations: false,
        allowChaos: false,
        allowedHosts: ['127.0.0.1'],
        blockedPaths: [],
        maxConcurrency: 2,
        maxDurationSec: 30,
        piiRedactionPatterns: [],
      },
      releaseGates: {
        maxCriticalDefects: 0,
        maxHighDefects: 0,
        minRequirementCoverage: 80,
        minRuleCoverage: 80,
        minMutationScore: 60,
        blockOnP0Failure: true,
        blockOnRuleDrift: false,
      },
      metadata: {},
    };

    const sessions: ActorSession[] = [
      {
        actorId: 'exec_leader',
        role: 'EXEC_LEADER',
        tenantId: '100',
        headers: { 'x-test-role': 'EXEC_LEADER', 'x-test-dept': '2010' },
      },
      {
        actorId: 'pm_lin',
        role: 'PROJ_MGR',
        tenantId: '100',
        headers: { 'x-test-role': 'PROJ_MGR', 'x-test-dept': '2020' },
      },
    ];

    const result = await runCorporateSecurityAudit({
      projectId: 'proj_breach',
      targetProfile: profile,
      domains: ['PRIVILEGE_ESCALATION', 'DATA_PRIVACY'],
      actorSessions: sessions,
    });

    const priv001 = result.findings.find((f) => f.ruleCode === 'SEC-PRIV-001');
    const privacy001 = result.findings.find((f) => f.ruleCode === 'SEC-PRIVACY-001');
    expect(priv001?.status).toBe('FAIL');
    expect(privacy001?.status).toBe('FAIL');
    expect(result.cryptoSummary.piiLeaks.length).toBeGreaterThanOrEqual(2); // unmasked phone + raw dailyRate
    expect(result.matrix.some((m) => m.attackType === 'VERTICAL_ESCALATION' && !m.passed)).toBe(
      true
    );

    simulateRbacBreach = false;
    simulatePiiLeak = false;
  });

  it('SEC-CORP-003 ignores Maven pom.xml/logback.xml ${...} placeholders while catching real <mapper> XML ${userInput}', async () => {
    const mavenDir = await fs.mkdtemp(path.join(os.tmpdir(), 'aqa-sec-maven-'));
    try {
      // 1. Clean repo containing pom.xml (with mybatis-plus + Maven ${...}) and logback-spring.xml
      await fs.writeFile(
        path.join(mavenDir, 'pom.xml'),
        [
          '<project>',
          '  <properties><lombok.version>1.18.30</lombok.version></properties>',
          '  <dependencies>',
          '    <dependency>',
          '      <groupId>com.baomidou</groupId>',
          '      <artifactId>mybatis-plus-boot-starter</artifactId>',
          '      <version>${project.version}</version>',
          '    </dependency>',
          '    <dependency>',
          '      <groupId>org.projectlombok</groupId>',
          '      <artifactId>lombok</artifactId>',
          '      <version>${lombok.version}</version>',
          '    </dependency>',
          '  </dependencies>',
          '</project>',
        ].join('\n')
      );
      await fs.writeFile(
        path.join(mavenDir, 'logback-spring.xml'),
        '<configuration><property name="LOG_DIR" value="${LOG_PATH:-./logs}"/></configuration>'
      );

      const cleanAudit = await runCorporateSecurityAudit({
        projectId: 'proj_maven_clean',
        repoPath: mavenDir,
        includeRuntimeChecks: false,
        rules: BUILTIN_SECURITY_COMPLIANCE_RULES.filter((r) => r.code === 'SEC-CORP-003'),
      });
      const cleanFinding = cleanAudit.findings.find((f) => f.ruleCode === 'SEC-CORP-003');
      expect(cleanFinding?.status).toBe('PASS');

      // 2. Adding a real MyBatis <mapper> XML with `${userInput}` MUST fail SEC-CORP-003
      await fs.mkdir(path.join(mavenDir, 'src/main/resources/mapper'), { recursive: true });
      await fs.writeFile(
        path.join(mavenDir, 'src/main/resources/mapper/UserMapper.xml'),
        [
          '<?xml version="1.0" encoding="UTF-8"?>',
          '<mapper namespace="com.cmic.UserMapper">',
          '  <select id="search" resultType="map">',
          '    SELECT * FROM t_user WHERE name = ${userInput}',
          '  </select>',
          '</mapper>',
        ].join('\n')
      );

      const dirtyAudit = await runCorporateSecurityAudit({
        projectId: 'proj_maven_dirty',
        repoPath: mavenDir,
        includeRuntimeChecks: false,
        rules: BUILTIN_SECURITY_COMPLIANCE_RULES.filter((r) => r.code === 'SEC-CORP-003'),
      });
      const dirtyFinding = dirtyAudit.findings.find((f) => f.ruleCode === 'SEC-CORP-003');
      expect(dirtyFinding?.status).toBe('FAIL');
      expect(dirtyFinding?.filePath).toBe('src/main/resources/mapper/UserMapper.xml');
      expect(dirtyFinding?.lineNumber).toBe(4);
      expect(dirtyFinding?.evidence).not.toContain('pom.xml');
    } finally {
      await fs.rm(mavenDir, { recursive: true, force: true });
    }
  });
});
