import { describe, expect, it } from 'vitest';
import { createJenkinsCiCdAdapter } from './index';

describe('@aqa/adapter-jenkins', () => {
  it('exports valid JUnit XML preserving 6-state TestVerdict semantics', async () => {
    const adapter = createJenkinsCiCdAdapter({});
    const res = await adapter.reportGateStatus({
      projectName: 'DemoApp',
      runId: 'run_456',
      verdict: 'WARN',
      qualityScore: 81,
      reasons: ['1 inconclusive check'],
      cases: [
        { id: 'c1', name: 'Login works', className: 'Auth', verdict: 'PASSED', durationMs: 250 },
        {
          id: 'c2',
          name: 'RBAC isolation',
          className: 'Security',
          verdict: 'FAILED',
          durationMs: 400,
          failureMessage: 'Cross-tenant leak detected',
        },
        {
          id: 'c3',
          name: 'DB audit',
          className: 'Oracle',
          verdict: 'INCONCLUSIVE',
          durationMs: 120,
          failureMessage: 'Missing expected oracle data',
        },
      ],
    });

    expect(res.mode).toBe('dry-run');
    expect(res.junitXml).toContain('tests="3" failures="1" errors="0" skipped="1"');
    expect(res.junitXml).toContain('Cross-tenant leak detected');
    expect(adapter.generatePipelineConfig('demo-app')).toContain('stage(\'AQA Release Gate\')');
  });
});
