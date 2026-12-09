import { describe, expect, it } from 'vitest';
import { createCliProgram, resolveCliSecurityDomains } from './index';
import { formatVerdictBadge } from './formatter';

describe('@aqa/cli', () => {
  it('registers all 14 enriched CLI commands (incl. security and defect-add)', () => {
    const program = createCliProgram();
    const names = program.commands.map((c) => c.name());
    expect(names).toEqual([
      'init',
      'analyze',
      'test',
      'explore',
      'security',
      'defect-add',
      'mutation',
      'benchmark',
      'defects',
      'reverify',
      'release-check',
      'report',
      'run',
      'status',
    ]);
  });

  it('exposes --case on test, --format/--out on report, --status on defects, and --defect on reverify', () => {
    const program = createCliProgram();
    const findCmd = (name: string) => program.commands.find((c) => c.name() === name);

    const testCmd = findCmd('test');
    expect(testCmd?.options.map((o) => o.long)).toContain('--case');

    const reportCmd = findCmd('report');
    expect(reportCmd?.options.map((o) => o.long)).toEqual(
      expect.arrayContaining(['--project', '--format', '--out'])
    );

    const defectsCmd = findCmd('defects');
    expect(defectsCmd?.options.map((o) => o.long)).toEqual(
      expect.arrayContaining(['--project', '--status', '--severity', '--source'])
    );

    const securityCmd = findCmd('security');
    expect(securityCmd?.options.map((o) => o.long)).toEqual(
      expect.arrayContaining(['--project', '--domains'])
    );

    const defectAddCmd = findCmd('defect-add');
    expect(defectAddCmd?.options.map((o) => o.long)).toEqual(
      expect.arrayContaining([
        '--project',
        '--title',
        '--category',
        '--severity',
        '--endpoint',
        '--module',
        '--prevention',
        '--file',
      ])
    );

    expect(resolveCliSecurityDomains('privilege,crypto,corporate')).toEqual([
      'PRIVILEGE_ESCALATION',
      'CRYPTO_STANDARD',
      'DATA_PRIVACY',
      'CORPORATE_GOVERNANCE',
      'API_SECURITY',
      'AI_SECURITY',
    ]);
    expect(resolveCliSecurityDomains(undefined)).toBeUndefined();

    const reverifyCmd = findCmd('reverify');
    expect(reverifyCmd?.options.map((o) => o.long)).toContain('--defect');

    const benchmarkCmd = findCmd('benchmark');
    expect(benchmarkCmd?.options.map((o) => o.long)).toEqual(
      expect.arrayContaining(['--project', '--min-score'])
    );
  });

  it('renders readable verdict badges for ALLOW, WARN, BLOCK, PASS, FAIL, PASSED, FAILED, UP, DOWN', () => {
    for (const label of ['ALLOW', 'WARN', 'BLOCK', 'PASS', 'FAIL', 'PASSED', 'FAILED', 'UP', 'DOWN']) {
      expect(formatVerdictBadge(label)).toContain(label);
    }
  });
});
