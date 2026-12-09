import { describe, expect, it } from 'vitest';
import { createPlaywrightToolAdapter } from './index';

describe('@aqa/adapter-playwright', () => {
  it('round-trips recorded browser actions to compiled Unified Test DSL and Playwright spec', () => {
    const adapter = createPlaywrightToolAdapter();
    const { dsl, yaml, plan } = adapter.importRecordedActionsToDsl(
      'pw-login-flow',
      'User Login Smoke',
      [
        { type: 'goto', url: 'http://127.0.0.1:4801/cockpit' },
        { type: 'waitForSelector', selector: '#app' },
        { type: 'assertText', selector: 'body', expectedText: 'AQA' },
        { type: 'screenshot' },
      ]
    );

    expect(dsl.steps).toHaveLength(4);
    expect(yaml).toContain('browser.goto');
    expect(plan.frozenExpectationHash).toMatch(/^[a-f0-9]{64}$/);

    const exported = adapter.exportDslToPlaywrightSpec(dsl);
    expect(exported.specCode).toContain(`await page.goto("http://127.0.0.1:4801/cockpit")`);
    expect(exported.specCode).toContain(plan.frozenExpectationHash);
  });
});
