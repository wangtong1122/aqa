import { describe, expect, it } from 'vitest';
import { createGitHubCiCdAdapter } from './index';

describe('@aqa/adapter-github', () => {
  it('maps release verdicts to check conclusions and generates valid workflow YAML', async () => {
    const adapter = createGitHubCiCdAdapter({});
    expect(adapter.mapVerdictToConclusion('ALLOW')).toBe('success');
    expect(adapter.mapVerdictToConclusion('WARN')).toBe('neutral');
    expect(adapter.mapVerdictToConclusion('BLOCK')).toBe('failure');

    const res = await adapter.reportGateStatus({
      projectName: 'DemoApp',
      runId: 'run_123',
      verdict: 'BLOCK',
      qualityScore: 54.5,
      totalCases: 12,
      passedCases: 9,
      failedCases: 3,
      criticalDefects: 1,
      highDefects: 2,
      coverageScore: 71.2,
      reasons: ['1 critical security defect open'],
    });
    expect(res.mode).toBe('dry-run');
    expect(res.conclusion).toBe('failure');
    expect(res.markdown).toContain('BLOCK');

    const yaml = adapter.generatePipelineConfig('demo-app');
    expect(yaml).toContain('pnpm aqa release-check --project demo-app');
  });
});
