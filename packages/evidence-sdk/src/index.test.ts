import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  computeDbDiff,
  DEFAULT_EVIDENCE_BASE_DIR,
  EvidenceStore,
  QAQ_ROOT_DIR,
  redactHeadersAndSecrets,
  resolveCanonicalEvidenceBaseDir,
} from './index';

describe('@aqa/evidence-sdk', () => {
  it('resolves canonical evidence directory to <qaqRoot>/.artifacts/evidences and redirects legacy .aqa-evidence', () => {
    const expectedCanonical = path.join(QAQ_ROOT_DIR, '.artifacts', 'evidences');
    expect(DEFAULT_EVIDENCE_BASE_DIR).toBe(expectedCanonical);
    expect(resolveCanonicalEvidenceBaseDir(undefined)).toBe(expectedCanonical);
    expect(resolveCanonicalEvidenceBaseDir('./.aqa-evidence')).toBe(expectedCanonical);
    expect(resolveCanonicalEvidenceBaseDir('.aqa-evidence')).toBe(expectedCanonical);
    expect(resolveCanonicalEvidenceBaseDir('/tmp/legacy/.aqa-evidence')).toBe(expectedCanonical);
    expect(resolveCanonicalEvidenceBaseDir('custom-evidences')).toBe(
      path.join(QAQ_ROOT_DIR, 'custom-evidences')
    );

    // Default EvidenceStore must always use canonical <qaqRoot>/.artifacts/evidences regardless of cwd
    const defaultStore = new EvidenceStore({ persistToDb: false });
    expect(defaultStore.baseDir).toBe(expectedCanonical);
    expect(defaultStore.baseDir).not.toContain('.aqa-evidence');
  });

  it('redacts Authorization, Cookie, passwords, tokens, and inline JWTs', () => {
    const sample = {
      requestHeaders: {
        Authorization: 'Bearer super_secret_token_12345',
        Cookie: 'finops_session=abc999xyz; theme=light',
        'x-company-id': '42',
      },
      body: {
        username: 'tester',
        password: 'my-secret-password',
        note: 'inline jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.signature12345',
      },
    };

    const redacted = redactHeadersAndSecrets(sample);
    expect(redacted.requestHeaders.Authorization).toBe('Bearer [REDACTED]');
    expect(redacted.requestHeaders.Cookie).toContain('finops_session=[REDACTED]');
    expect(redacted.requestHeaders['x-company-id']).toBe('42');
    expect(redacted.body.password).toBe('[REDACTED]');
    expect(redacted.body.note).toContain('[REDACTED_JWT]');
    expect(redacted.body.note).not.toContain('eyJhbGci');
  });

  it('computes structured DB before/after diffs (added, removed, changed)', () => {
    const before = [
      { id: 1, name: 'Alpha', amount: 100 },
      { id: 2, name: 'Beta', amount: 200 },
    ];
    const after = [
      { id: 1, name: 'Alpha', amount: 150 },
      { id: 3, name: 'Gamma', amount: 300 },
    ];

    const diff = computeDbDiff(before, after, 'id');
    expect(diff.added).toHaveLength(1);
    expect(diff.added[0].id).toBe(3);
    expect(diff.removed).toHaveLength(1);
    expect(diff.removed[0].id).toBe(2);
    expect(diff.changed).toHaveLength(1);
    expect(diff.changed[0].changedFields.amount).toEqual({
      before: 100,
      after: 150,
    });
  });

  it('saves artifacts to disk with SHA-256 hash and resolves file path', async () => {
    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'aqa-ev-test-'));
    try {
      const store = new EvidenceStore({ baseDir: tmpDir, persistToDb: false });
      const rec = await store.saveArtifact({
        projectId: 'proj_test',
        testRunId: 'run_123',
        type: 'API_TRACE',
        filename: 'trace.json',
        content: {
          headers: { Authorization: 'Bearer secret123' },
          status: 200,
        },
      });

      expect(rec.sha256).toMatch(/^[a-f0-9]{64}$/);
      expect(rec.sizeBytes).toBeGreaterThan(0);

      const resolved = await store.getEvidenceFilePath(rec.id);
      expect(resolved).toBeTruthy();
      const rawOnDisk = await fs.readFile(resolved!, 'utf8');
      expect(rawOnDisk).toContain('Bearer [REDACTED]');
      expect(rawOnDisk).not.toContain('secret123');
    } finally {
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  });
});
