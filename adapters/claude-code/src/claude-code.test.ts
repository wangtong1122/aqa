import { describe, expect, it } from 'vitest';
import { createClaudeCodeAdapter } from './index';

describe('@aqa/adapter-claude-code', () => {
  it('generates valid compiled DSL via deterministic fallback when CLI disabled', async () => {
    const adapter = createClaudeCodeAdapter({ enableLiveCli: false });
    const health = await adapter.healthCheck();
    expect(health.available).toBe(true);
    expect(health.mode).toBe('heuristic-fallback');

    const res = await adapter.invoke({
      taskId: 't1',
      kind: 'generate-dsl',
      prompt: 'Verify health endpoint returns 200',
    });
    expect(res.status).toBe('FALLBACK');
    expect(res.compiledPlan?.frozenExpectationHash).toMatch(/^[a-f0-9]{64}$/);
  });
});
