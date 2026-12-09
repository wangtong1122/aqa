import { describe, expect, it } from 'vitest';
import type { TestFixtureSpec } from '@aqa/test-dsl';
import { FixtureCycleError, FixtureFactory } from './index';

describe('@aqa/fixture-factory', () => {
  it('resolves topological dependency order and runs cleanup in strict reverse order', async () => {
    const factory = new FixtureFactory();
    const cleanupOrder: string[] = [];

    factory.registerProvider('entity', async (spec, resolvedData) => ({
      data: { id: `${spec.id}_created`, ...resolvedData },
      cleanup: async () => {
        cleanupOrder.push(spec.id);
      },
    }));

    const fixtures: TestFixtureSpec[] = [
      {
        id: 'invoice',
        type: 'entity',
        scope: 'test',
        cleanup: true,
        data: { orderId: '${fixture.order.id}' },
      },
      {
        id: 'tenant',
        type: 'entity',
        scope: 'test',
        cleanup: true,
        data: { name: 'Acme' },
      },
      {
        id: 'order',
        type: 'entity',
        scope: 'test',
        cleanup: true,
        data: { tenantId: '${fixture.tenant.id}' },
      },
    ];

    const ordered = factory.resolveDependencyOrder(fixtures);
    expect(ordered.map((f) => f.id)).toEqual(['tenant', 'order', 'invoice']);

    const vars = new Map<string, unknown>();
    const provisioned = await factory.provisionFixtures(fixtures, { variables: vars });
    expect(provisioned[1].data.tenantId).toBe('tenant_created');
    expect(provisioned[2].data.orderId).toBe('order_created');

    const cleanupRes = await factory.cleanupFixtures(provisioned);
    expect(cleanupRes.errors).toHaveLength(0);
    expect(cleanupOrder).toEqual(['invoice', 'order', 'tenant']);
  });

  it('detects circular dependencies and throws FixtureCycleError', () => {
    const factory = new FixtureFactory();
    const cyclic: TestFixtureSpec[] = [
      { id: 'a', type: 'entity', scope: 'test', cleanup: true, data: { ref: '${fixture.b.id}' } },
      { id: 'b', type: 'entity', scope: 'test', cleanup: true, data: { ref: '${fixture.a.id}' } },
    ];

    expect(() => factory.resolveDependencyOrder(cyclic)).toThrow(FixtureCycleError);
  });
});
