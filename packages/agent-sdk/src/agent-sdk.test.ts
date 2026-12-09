import { describe, expect, it } from 'vitest';
import { z } from 'zod';
import {
  AGENT_ROLES,
  AgentPermissionError,
  AgentRegistry,
  BaseAgent,
  ROLE_POLICIES,
  SkillRegistry,
  assertRolePermission,
  createAgentContext,
  hasRolePermission,
  resolveDefaultSkillsDir,
} from './index';

class DummyVerifierAgent extends BaseAgent<
  z.ZodObject<{ attemptTamper: z.ZodOptional<z.ZodBoolean> }>,
  z.ZodObject<{ verified: z.ZodBoolean }>
> {
  public readonly role = 'test-verifier' as const;
  public readonly inputSchema = z.object({ attemptTamper: z.boolean().optional() });
  public readonly outputSchema = z.object({ verified: z.boolean() });

  protected async run(input: { attemptTamper?: boolean }) {
    this.requirePermission('EXECUTE_TESTS');
    if (input.attemptTamper) {
      this.requirePermission('MUTATE_FROZEN_EXPECTATIONS', 'Attempted weakening oracle');
    }
    return { verified: true };
  }
}

describe('@aqa/agent-sdk', () => {
  it('defines all 13 logical agent roles with strict safety invariants', () => {
    expect(AGENT_ROLES).toHaveLength(13);

    for (const role of AGENT_ROLES) {
      const policy = ROLE_POLICIES[role];
      expect(policy).toBeDefined();
      // Safety redlines: NO role may ever mutate frozen expectations, target code, or run destructive DB commands
      expect(hasRolePermission(role, 'MUTATE_FROZEN_EXPECTATIONS')).toBe(false);
      expect(hasRolePermission(role, 'MODIFY_TARGET_CODE')).toBe(false);
      expect(hasRolePermission(role, 'RUN_DESTRUCTIVE_DB')).toBe(false);
    }

    expect(ROLE_POLICIES['test-verifier'].independentExecution).toBe(true);
    expect(hasRolePermission('ui-explorer', 'AUTHOR_NEW_DSL')).toBe(false);
    expect(hasRolePermission('test-designer', 'AUTHOR_NEW_DSL')).toBe(true);
    expect(hasRolePermission('test-designer', 'EXECUTE_TESTS')).toBe(false);
  });

  it('throws AgentPermissionError when an execution or verifier agent attempts to mutate frozen expectations', () => {
    expect(() =>
      assertRolePermission('test-verifier', 'MUTATE_FROZEN_EXPECTATIONS')
    ).toThrow(AgentPermissionError);

    expect(() =>
      assertRolePermission('ui-explorer', 'APPROVE_RULES')
    ).toThrow(AgentPermissionError);
  });

  it('executes typed BaseAgent through AgentRegistry and captures permission failures cleanly', async () => {
    const registry = new AgentRegistry();
    registry.register(new DummyVerifierAgent());

    const ctx = createAgentContext({ projectId: 'proj_1' });
    const ok = await registry.invoke('test-verifier', { attemptTamper: false }, ctx);
    expect(ok.status).toBe('SUCCEEDED');
    expect(ok.output).toEqual({ verified: true });
    expect(ok.traces.length).toBeGreaterThanOrEqual(2);

    const blocked = await registry.invoke('test-verifier', { attemptTamper: true }, ctx);
    expect(blocked.status).toBe('FAILED');
    expect(blocked.error).toContain('MUTATE_FROZEN_EXPECTATIONS');
  });

  it('loads all 7 reusable skill bundles from qaq/skills/', () => {
    const skillRegistry = new SkillRegistry();
    const skillsDir = resolveDefaultSkillsDir(process.cwd());
    const loaded = skillRegistry.loadFromDirectory(skillsDir);
    expect(loaded).toHaveLength(7);
    const ids = loaded.map((s) => s.id).sort();
    expect(ids).toEqual([
      'consistency-testing',
      'defect-investigation',
      'fault-injection',
      'functional-testing',
      'mutation-testing',
      'permission-testing',
      'state-machine-testing',
    ]);
    for (const s of loaded) {
      expect(s.markdown.length).toBeGreaterThan(20);
      expect(Object.keys(s.templates).length).toBeGreaterThanOrEqual(1);
    }
  });
});
