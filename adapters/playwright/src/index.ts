/**
 * @module @aqa/adapter-playwright
 * Bidirectional bridge translating between AQA's Unified Test DSL and `@playwright/test` specs.
 *
 * Translation & integrity invariants:
 * - Export (`exportDslToPlaywrightSpec`): compiles the DSL first so the tamper-evident SHA-256
 *   `frozenExpectationHash` is stamped into the generated TypeScript spec header; all parameter
 *   literals pass through `JSON.stringify` to eliminate JS code-injection hazards; non-browser
 *   DSL actions (e.g. `api.*`, `db.*`) emit trace comments instead of breaking transpilation.
 * - Import (`importRecordedActionsToDsl`): normalizes recorded Playwright actions into canonical
 *   `browser.*` steps, injects a baseline zero-console-error UI assertion, and compiles the plan.
 * - Lazy dependency check: `healthCheck` dynamically imports `playwright` so environments that
 *   only compile/export DSL specs do not crash at module load time if browsers are absent.
 */
import { compileTestDsl, type CompiledExecutionPlan } from '@aqa/dsl-compiler';
import {
  parseTestDsl,
  serializeTestDslToYaml,
  type TestDslDocument,
  type TestStep,
} from '@aqa/test-dsl';

/** Canonical workspace package identifier for the Playwright tool adapter. */
export const PACKAGE_NAME = '@aqa/adapter-playwright' as const;

/**
 * Common interface implemented by external testing-tool adapters in AQA.
 */
export interface ToolAdapter {
  /** Unique adapter registry key. */
  readonly name: string;
  /** Adapter category discriminator for testing tools. */
  readonly kind: 'tool';
  /** Verifies whether the backing tool runtime is available in the current environment. */
  healthCheck(): Promise<{ adapter: string; available: boolean; details?: string }>;
}

/**
 * Normalized browser interaction captured by a Playwright recorder or codegen session.
 */
export interface PlaywrightRecordedAction {
  /** Recorded UI verb mapped 1:1 to a canonical `browser.*` Unified Test DSL action. */
  type: 'goto' | 'click' | 'fill' | 'check' | 'select' | 'waitForSelector' | 'assertText' | 'screenshot';
  /** CSS or Playwright locator selector targeted by the action. */
  selector?: string;
  /** Input text or option value used by `fill` and `select` actions. */
  value?: string;
  /** Target navigation URL used by `goto` actions. */
  url?: string;
  /** Expected substring verified by `assertText` actions. */
  expectedText?: string;
}

/**
 * Safely encodes any parameter value as a double-quoted JavaScript string literal.
 * Using `JSON.stringify` escapes quotes, backslashes, and newlines so untrusted selectors
 * or text fixtures cannot break out of generated Playwright TypeScript code.
 * @param value Raw step parameter value.
 * @returns Escaped JS string literal including enclosing quotes.
 */
function escapeJsString(value: unknown): string {
  return JSON.stringify(String(value ?? ''));
}

/**
 * Transpiles a single Unified Test DSL step into one or more Playwright Test statements.
 * Non-browser actions are preserved as comments so hybrid UI+API+DB DSL documents remain
 * valid TypeScript when exported for standalone UI debugging.
 * @param step Canonical Unified Test DSL step.
 * @returns Indented TypeScript source lines emitted inside `test(..., async ({ page }) => { ... })`.
 */
function transpileStepToPlaywright(step: TestStep): string[] {
  const p = step.params ?? {};
  switch (step.action) {
    case 'browser.goto':
      return [`  await page.goto(${escapeJsString(p.url ?? '/')});`];
    case 'browser.click':
      return [`  await page.locator(${escapeJsString(p.selector)}).click();`];
    case 'browser.fill':
      // Accept both `value` and legacy `text` param aliases used across DSL generators.
      return [
        `  await page.locator(${escapeJsString(p.selector)}).fill(${escapeJsString(p.value ?? p.text ?? '')});`,
      ];
    case 'browser.check':
      return [`  await page.locator(${escapeJsString(p.selector)}).check();`];
    case 'browser.select':
      return [
        `  await page.locator(${escapeJsString(p.selector)}).selectOption(${escapeJsString(p.value)});`,
      ];
    case 'browser.waitForSelector':
      return [`  await page.waitForSelector(${escapeJsString(p.selector)});`];
    case 'browser.screenshot':
      return [
        `  await page.screenshot({ path: ${escapeJsString(p.path ?? `${step.id}.png`)}, fullPage: true });`,
      ];
    case 'browser.assertText':
      return [
        `  await expect(page.locator(${escapeJsString(p.selector ?? 'body')})).toContainText(${escapeJsString(p.expected ?? p.text ?? '')});`,
      ];
    case 'browser.assertVisible':
      return [
        `  await expect(page.locator(${escapeJsString(p.selector)})).toBeVisible();`,
      ];
    case 'browser.assertUrl':
      // Construct RegExp at runtime from an escaped pattern string to avoid regex-literal escaping bugs.
      return [
        `  await expect(page).toHaveURL(new RegExp(${escapeJsString(p.expected ?? p.pattern ?? '')}));`,
      ];
    default:
      // Multi-layer AQA steps (`api.*`, `db.*`, `mq.*`) are intentionally skipped in pure browser export.
      return [`  // Non-browser step ${step.id} (${step.action}) handled by AQA runner runtime`];
  }
}

/**
 * Tool adapter integrating Playwright browser automation with AQA's Unified Test DSL.
 */
export class PlaywrightToolAdapter implements ToolAdapter {
  public readonly name = 'playwright';
  public readonly kind = 'tool' as const;

  /**
   * Dynamically loads `playwright` and inspects the resolved Chromium executable path.
   * Dynamic import keeps this adapter usable for pure DSL compilation/export in minimal containers.
   * @returns Availability status and detected browser binary path or load error.
   */
  public async healthCheck(): Promise<{
    adapter: string;
    available: boolean;
    details?: string;
  }> {
    try {
      const pw = await import('playwright');
      const executable = pw.chromium.executablePath();
      return {
        adapter: this.name,
        available: true,
        details: `Playwright loaded (chromium: ${executable})`,
      };
    } catch (error) {
      return {
        adapter: this.name,
        available: false,
        details: error instanceof Error ? error.message : String(error),
      };
    }
  }

  /**
   * Exports a Unified Test DSL document to an executable Playwright Test TypeScript spec,
   * preserving the SHA-256 `frozenExpectationHash` in header metadata for provenance auditing.
   * @param dslInput Parsed DSL object or raw YAML/JSON DSL string.
   * @returns Generated `.spec.ts` source code alongside the compiled execution plan.
   */
  public exportDslToPlaywrightSpec(dslInput: TestDslDocument | string): {
    specCode: string;
    plan: CompiledExecutionPlan;
  } {
    const dsl = parseTestDsl(dslInput);
    // Compile with non-strict bindings so unresolved runtime `${env.*}` variables do not block export.
    const plan = compileTestDsl(dsl, { strictBindings: false });

    const lines: string[] = [
      `import { test, expect } from '@playwright/test';`,
      ``,
      `// Generated by @aqa/adapter-playwright`,
      // Stamp the immutable SHA-256 expectation digest so exported specs trace back to the frozen Oracle plan.
      `// DSL ID: ${dsl.id} | Frozen Expectation SHA-256: ${plan.frozenExpectationHash}`,
      `test(${escapeJsString(dsl.name)}, async ({ page }) => {`,
    ];

    for (const step of dsl.steps) {
      lines.push(...transpileStepToPlaywright(step));
    }

    lines.push(`});`, ``);
    return { specCode: lines.join('\n'), plan };
  }

  /**
   * Converts recorded Playwright browser actions into a canonical Unified Test DSL document,
   * attaching a baseline zero-console-error UI assertion and compiling its frozen plan.
   * @param id Unique DSL test-case identifier.
   * @param name Human-readable test-case title.
   * @param actions Ordered list of recorded Playwright interactions.
   * @returns Parsed DSL document, canonical YAML serialization, and compiled execution plan.
   */
  public importRecordedActionsToDsl(
    id: string,
    name: string,
    actions: PlaywrightRecordedAction[]
  ): { dsl: TestDslDocument; yaml: string; plan: CompiledExecutionPlan } {
    // Assign deterministic 1-based step IDs (`pw_step_1`, ...) for stable diffs across re-imports.
    const steps: TestStep[] = actions.map((act, idx) => {
      const stepId = `pw_step_${idx + 1}`;
      switch (act.type) {
        case 'goto':
          return { id: stepId, action: 'browser.goto', params: { url: act.url ?? '/' } };
        case 'click':
          return { id: stepId, action: 'browser.click', params: { selector: act.selector ?? 'body' } };
        case 'fill':
          return {
            id: stepId,
            action: 'browser.fill',
            params: { selector: act.selector ?? 'input', value: act.value ?? '' },
          };
        case 'check':
          return { id: stepId, action: 'browser.check', params: { selector: act.selector ?? 'input[type=checkbox]' } };
        case 'select':
          return {
            id: stepId,
            action: 'browser.select',
            params: { selector: act.selector ?? 'select', value: act.value ?? '' },
          };
        case 'waitForSelector':
          return {
            id: stepId,
            action: 'browser.waitForSelector',
            params: { selector: act.selector ?? 'body' },
          };
        case 'assertText':
          return {
            id: stepId,
            action: 'browser.assertText',
            params: { selector: act.selector ?? 'body', expected: act.expectedText ?? '' },
          };
        case 'screenshot':
        default:
          return {
            id: stepId,
            action: 'browser.screenshot',
            params: { name: `${stepId}.png` },
          };
      }
    });

    const dsl = parseTestDsl({
      id,
      name,
      strategy: 'WORKFLOW_JOURNEY',
      priority: 'P1',
      tags: ['playwright-import', 'ui'],
      // DSL schema requires at least one step; inject a safe base-URL navigation when recordings are empty.
      steps:
        steps.length > 0
          ? steps
          : [{ id: 'pw_step_1', action: 'browser.goto', params: { url: '${env.baseUrl}' } }],
      // Always include a UI-layer console-error invariant so imported recordings carry an active Oracle check.
      assertions: [
        {
          id: 'assert_no_page_errors',
          type: 'equals',
          layer: 'UI',
          priority: 'P1',
          target: '${ctx.consoleErrorCount}',
          expected: 0,
        },
      ],
    });

    const plan = compileTestDsl(dsl, { strictBindings: false });
    return { dsl, yaml: serializeTestDslToYaml(dsl), plan };
  }
}

/**
 * Factory helper constructing a {@link PlaywrightToolAdapter}.
 * @returns Initialized Playwright tool adapter instance.
 */
export function createPlaywrightToolAdapter(): PlaywrightToolAdapter {
  return new PlaywrightToolAdapter();
}
