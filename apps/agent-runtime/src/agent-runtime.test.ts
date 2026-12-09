import { describe, expect, it } from 'vitest';
import { AGENT_ROLES, createAgentRuntime } from './index';

describe('@aqa/agent-runtime', () => {
  it('registers all 13 logical agent roles and loads all 7 testing skill bundles', () => {
    const runtime = createAgentRuntime();
    expect(runtime.listRoles()).toHaveLength(13);
    expect(new Set(runtime.listRoles())).toEqual(new Set(AGENT_ROLES));
    expect(runtime.listSkills()).toHaveLength(7);
  });

  it('plans a multi-stage workflow via qa-supervisor in deterministic fallback mode', async () => {
    const runtime = createAgentRuntime();
    const result = await runtime.planFromPrompt(
      'proj_demo',
      '对系统执行全量分析、权限隔离测试、深度探索和发布前门禁检查'
    );
    expect(result.plan.stages).toContain('analyze');
    expect(result.plan.stages).toContain('test-full');
    expect(result.plan.stages).toContain('explore');
    expect(result.plan.stages).toContain('release-check');
    expect(result.assignedRoles).toContain('test-verifier');
    expect(result.assignedRoles).toContain('evolution-agent');
  });
});
