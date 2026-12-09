/**
 * @module @aqa/browser-runner
 *
 * Playwright-backed real browser execution runner supporting PC Web (Vue 3 /
 * Element-Plus) and H5 mobile (Vant) Single-Page Applications.
 *
 * Key stability & anti-flake design:
 * 1. **SPA Hydration & Hash-Route Auto-Waiting**: Hash-only navigations
 *    (`/#/routeA` -> `/#/routeB`) resolve immediately in Playwright before
 *    Vue Router finishes loading async route components or API data.
 *    `browser.goto`, `browser.assertText`, `browser.assertUrl`, and
 *    `browser.assertVisible` perform bounded hydration/polling waits so normal
 *    SPA rendering succeeds cleanly on attempt #1 without triggering spurious
 *    step retries (`FLAKY` verdicts).
 * 2. **Read-Only Evaluation Guard**: `browser.evaluateReadOnly` rejects
 *    scripts attempting `fetch`, `XHR`, `localStorage` writes, or form submits.
 * 3. **Forensic Evidence Capture**: Captures screenshots, console errors,
 *    uncaught `pageerror`s, HTTP >= 400 responses, and Playwright trace ZIPs
 *    directly into `EvidenceStore`.
 */
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {
  chromium,
  type Browser,
  type BrowserContext,
  type Page,
} from 'playwright';
import type { CompiledStep } from '@aqa/dsl-compiler';
import type { EvidenceStore } from '@aqa/evidence-sdk';
import {
  interpolateTemplate,
  matchActionPattern,
  type ActorSession,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';
import type { TargetProfile } from '@aqa/shared-types';

/**
 * Configuration options for constructing a `BrowserRunner` instance.
 */
export interface BrowserRunnerOptions {
  /** Optional `EvidenceStore` for persisting screenshots and Playwright trace ZIPs. */
  evidenceStore?: EvidenceStore;
  /** Runs Chromium headlessly when `true` (default). */
  headless?: boolean;
  /** Default viewport dimensions for new browser contexts. */
  viewport?: { width: number; height: number };
  /** Enables Playwright trace recording (`screenshots + snapshots`) per execution. */
  enableTracing?: boolean;
  /** Default per-step Playwright action timeout in milliseconds. */
  defaultTimeoutMs?: number;
}

/**
 * Per-execution Playwright browser session state keyed by `context.executionId`.
 */
interface BrowserSessionState {
  browser: Browser;
  browserContext: BrowserContext;
  page: Page;
  consoleErrors: string[];
  pageErrors: string[];
  failedResponses: Array<{ url: string; status: number; method: string }>;
  tracingStarted: boolean;
}

/**
 * Expression patterns forbidden inside `browser.evaluateReadOnly` to guarantee
 * that DOM diagnostic probes never mutate browser storage or fire network calls.
 */
const MUTATING_EVAL_PATTERNS: RegExp[] = [
  /\bfetch\s*\(/i,
  /\bXMLHttpRequest\b/i,
  /\.submit\s*\(/i,
  /\blocalStorage\.(setItem|removeItem|clear)\b/i,
  /\bsessionStorage\.(setItem|removeItem|clear)\b/i,
  /\bdocument\.cookie\s*=/i,
  /\bwindow\.location\s*=/i,
  /\bindexedDB\.(deleteDatabase|open)\b/i,
];

/**
 * Resolves a relative path or route against the active web endpoint base URL
 * from `ExecutionContext.environment` or `TargetProfile.endpoints`.
 */
function resolveBrowserUrl(rawUrl: string, context: ExecutionContext): string {
  if (/^https?:\/\//i.test(rawUrl) || rawUrl.startsWith('data:') || rawUrl.startsWith('about:')) {
    return rawUrl;
  }
  const profile = context.metadata.targetProfile as TargetProfile | undefined;
  const webEndpoint = profile?.endpoints?.find((e) => e.kind === 'web');
  const baseUrl =
    context.environment.baseUrl ??
    webEndpoint?.baseUrl ??
    profile?.endpoints?.[0]?.baseUrl ??
    'http://127.0.0.1:5174';
  const normBase = baseUrl.endsWith('/') ? baseUrl.slice(0, -1) : baseUrl;
  const normPath = rawUrl.startsWith('/') ? rawUrl : `/${rawUrl}`;
  return `${normBase}${normPath}`;
}

/**
 * Waits briefly for SPA hash-route rendering and pending XHR hydration to
 * settle after `page.goto`. Uses bounded timeouts so SSE streams or long-lived
 * connections never stall test execution.
 */
async function waitForSpaHydration(
  page: Page,
  targetUrl: string,
  timeoutMs: number
): Promise<void> {
  const isHashNavigation = targetUrl.includes('#');
  // Hash-only route changes in Vue/React SPAs resolve page.goto before async route chunks mount
  const networkBudget = Math.min(isHashNavigation ? 2_500 : 1_500, timeoutMs);
  await page
    .waitForLoadState('networkidle', { timeout: networkBudget })
    .catch(() => undefined);
  await page.waitForTimeout(isHashNavigation ? 180 : 80);
}

/**
 * Evaluates whether `actualUrl` satisfies a URL assertion matcher (regex, exact,
 * or substring match).
 */
function matchesUrlExpectation(
  actualUrl: string,
  expected: string,
  regexStr?: string,
  exact?: boolean
): boolean {
  if (regexStr) {
    return new RegExp(regexStr).test(actualUrl);
  }
  return exact === true ? actualUrl === expected : actualUrl.includes(expected);
}

/**
 * Playwright browser runner implementing all `browser.*` DSL actions plus
 * UI-mode `actor.login`.
 */
export class BrowserRunner implements RunnerAdapter {
  /** Unique runner adapter identifier. */
  public readonly name = 'browser-runner';
  /** Canonical runner category. */
  public readonly kind = 'browser' as const;
  /** DSL action patterns handled by this adapter. */
  public readonly supportedActions = [
    'browser.*',
    'browser.goto',
    'browser.fill',
    'browser.click',
    'browser.check',
    'browser.select',
    'browser.waitForSelector',
    'browser.screenshot',
    'browser.assertText',
    'browser.assertUrl',
    'browser.assertVisible',
    'browser.evaluateReadOnly',
    'actor.login',
  ] as const;

  private readonly evidenceStore?: EvidenceStore;
  private readonly headless: boolean;
  private readonly viewport: { width: number; height: number };
  private readonly enableTracing: boolean;
  private readonly defaultTimeoutMs: number;
  private readonly sessions = new Map<string, BrowserSessionState>();

  constructor(options: BrowserRunnerOptions = {}) {
    this.evidenceStore = options.evidenceStore;
    this.headless = options.headless ?? true;
    this.viewport = options.viewport ?? { width: 1440, height: 900 };
    this.enableTracing = options.enableTracing ?? true;
    this.defaultTimeoutMs = options.defaultTimeoutMs ?? 20_000;
  }

  /** Returns `true` for all `browser.*` actions and UI-mode `actor.login`. */
  canHandle(action: string): boolean {
    if (action === 'actor.login') {
      // BrowserRunner supports actor.login when explicitly routed for UI login mode
      return true;
    }
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /**
   * Lazily launches Chromium and creates an isolated `BrowserContext` + `Page`
   * per test execution, attaching console/pageerror/HTTP listeners and syncing
   * any pre-authenticated API actor cookies into the browser jar.
   */
  private async ensureSession(
    context: ExecutionContext
  ): Promise<BrowserSessionState> {
    const existing = this.sessions.get(context.executionId);
    if (existing) return existing;

    const browser = await chromium.launch({ headless: this.headless });
    const browserContext = await browser.newContext({
      viewport: this.viewport,
      extraHTTPHeaders:
        Object.keys(context.environment.headers).length > 0
          ? context.environment.headers
          : undefined,
    });

    let tracingStarted = false;
    if (this.enableTracing) {
      try {
        await browserContext.tracing.start({
          screenshots: true,
          snapshots: true,
        });
        tracingStarted = true;
      } catch {
        tracingStarted = false;
      }
    }

    const page = await browserContext.newPage();
    page.setDefaultTimeout(this.defaultTimeoutMs);

    const consoleErrors: string[] = [];
    const pageErrors: string[] = [];
    const failedResponses: Array<{ url: string; status: number; method: string }> = [];

    page.on('console', (msg) => {
      if (msg.type() === 'error') {
        consoleErrors.push(msg.text());
      }
    });
    page.on('pageerror', (err) => {
      pageErrors.push(err.message);
    });
    page.on('response', (res) => {
      if (res.status() >= 400) {
        failedResponses.push({
          url: res.url(),
          status: res.status(),
          method: res.request().method(),
        });
      }
    });

    // Sync any existing API-authenticated actor cookies into the browser context
    const activeActor = context.getActor();
    if (activeActor?.cookies && activeActor.cookies.length > 0 && context.environment.baseUrl) {
      const originUrl = new URL(context.environment.baseUrl);
      await browserContext.addCookies(
        activeActor.cookies.map((c) => ({
          name: c.name,
          value: c.value,
          domain: c.domain ?? originUrl.hostname,
          path: c.path ?? '/',
          httpOnly: c.httpOnly,
          secure: c.secure,
        }))
      );
    }

    const state: BrowserSessionState = {
      browser,
      browserContext,
      page,
      consoleErrors,
      pageErrors,
      failedResponses,
      tracingStarted,
    };
    this.sessions.set(context.executionId, state);
    return state;
  }

  /**
   * Captures a PNG screenshot (full page, viewport, or targeted element) and
   * persists it through `EvidenceStore` when available or inline via collector.
   */
  private async captureScreenshotEvidence(
    page: Page,
    stepId: string,
    context: ExecutionContext,
    options: { fullPage?: boolean; filename?: string; selector?: string } = {}
  ): Promise<{ evidenceId: string; filePath?: string; sizeBytes: number }> {
    const buffer = options.selector
      ? await page.locator(options.selector).first().screenshot()
      : await page.screenshot({ fullPage: options.fullPage ?? true });

    const filename = options.filename ?? `${stepId}_screenshot.png`;
    if (this.evidenceStore) {
      const saved = await this.evidenceStore.saveArtifact({
        projectId: context.projectId,
        testRunId: context.runId,
        testExecutionId: context.executionId,
        kind: 'SCREENSHOT',
        filename,
        content: buffer,
        mimeType: 'image/png',
        summary: `Browser screenshot at step ${stepId} (${page.url()})`,
        metadata: { url: page.url(), stepId },
      });
      await context.evidence.recordScreenshot(stepId, saved.uri ?? filename, {
        evidenceRecordId: saved.id,
        url: page.url(),
      });
      return {
        evidenceId: saved.id,
        filePath: saved.uri ?? undefined,
        sizeBytes: buffer.byteLength,
      };
    }

    const ev = await context.evidence.record({
      stepId,
      kind: 'SCREENSHOT',
      mimeType: 'image/png',
      sizeBytes: buffer.byteLength,
      summary: `Browser screenshot at step ${stepId}`,
      content: buffer.toString('base64'),
      metadata: { url: page.url() },
    });
    return { evidenceId: ev.id, sizeBytes: buffer.byteLength };
  }

  /**
   * Executes a single compiled browser DSL step with SPA hydration awareness,
   * automatic failure-screenshot capture, and incremental console/pageerror
   * attribution.
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);
    const timeout = step.timeoutMs ?? this.defaultTimeoutMs;
    const evidenceIds: string[] = [];

    let session: BrowserSessionState | undefined;
    try {
      session = await this.ensureSession(context);
      const { page } = session;
      const errStartIdx = session.consoleErrors.length;
      const pageErrStartIdx = session.pageErrors.length;
      const failedRespStartIdx = session.failedResponses.length;

      let output: Record<string, unknown> = {};

      // -----------------------------------------------------------------------
      // Case-by-case Playwright step handlers: every action waits explicitly
      // for visibility or SPA hydration so Vue/React transitions complete cleanly
      // on attempt #1 without tripping false FLAKY verdicts.
      // -----------------------------------------------------------------------
      switch (step.action) {
        // Navigation: loads target URL and runs bounded SPA hash-route hydration settle
        case 'browser.goto': {
          const rawUrl = String(params.url ?? params.path ?? '/');
          const url = resolveBrowserUrl(rawUrl, context);
          const waitUntil = (params.waitUntil as
            | 'load'
            | 'domcontentloaded'
            | 'networkidle'
            | 'commit'
            | undefined) ?? 'domcontentloaded';
          context.budget.requestsMade += 1;
          const response = await page.goto(url, { waitUntil, timeout });
          // Give Vue/React hash-router views a brief window to mount and settle XHRs
          await waitForSpaHydration(page, url, timeout);
          output = {
            url: page.url(),
            title: await page.title(),
            status: response?.status() ?? 200,
          };
          break;
        }

        // Text input: waits for element visibility before filling form fields
        case 'browser.fill': {
          const selector = String(params.selector ?? '');
          const value = String(params.value ?? params.text ?? '');
          const loc = page.locator(selector).first();
          // Ensure lazy-rendered SPA inputs are visible before typing
          await loc.waitFor({ state: 'visible', timeout });
          await loc.fill(value, { timeout });
          output = { selector, filled: true };
          break;
        }

        // Click interaction: waits for visibility and yields 100ms for drawer/tab triggers
        case 'browser.click': {
          const selector = String(params.selector ?? '');
          const loc = page.locator(selector).first();
          await loc.waitFor({ state: 'visible', timeout });
          await loc.click({
            timeout,
            button: (params.button as 'left' | 'right' | 'middle' | undefined) ?? 'left',
            clickCount: typeof params.clickCount === 'number' ? params.clickCount : 1,
          });
          // Allow immediate click-triggered drawer/tab/router state transitions to begin rendering
          await page.waitForTimeout(100);
          output = { selector, clicked: true, url: page.url() };
          break;
        }

        // Checkbox toggle: ensures Element-Plus/Vant/native checkbox is visible before toggling
        case 'browser.check': {
          const selector = String(params.selector ?? '');
          const shouldCheck = params.checked !== false;
          const loc = page.locator(selector).first();
          await loc.waitFor({ state: 'visible', timeout });
          if (shouldCheck) {
            await loc.check({ timeout });
          } else {
            await loc.uncheck({ timeout });
          }
          output = { selector, checked: shouldCheck };
          break;
        }

        // Dropdown selection: supports value, visible label, or zero-based option index
        case 'browser.select': {
          const selector = String(params.selector ?? '');
          const value = params.value
            ? { value: String(params.value) }
            : params.label
              ? { label: String(params.label) }
              : typeof params.index === 'number'
                ? { index: params.index }
                : String(params.option ?? '');
          const loc = page.locator(selector).first();
          await loc.waitFor({ state: 'visible', timeout });
          const selected = await loc.selectOption(value, { timeout });
          output = { selector, selected };
          break;
        }

        // Explicit selector wait: uses modern Playwright Locator.waitFor() auto-retry
        case 'browser.waitForSelector': {
          const selector = String(params.selector ?? '');
          const state =
            (params.state as 'attached' | 'detached' | 'visible' | 'hidden' | undefined) ??
            'visible';
          // Use Locator.waitFor() which supports text=/css/xpath engines reliably across dynamic SPAs
          await page.locator(selector).first().waitFor({ state, timeout });
          output = { selector, state, found: true };
          break;
        }

        // Evidence screenshot: captures viewport, fullPage, or element PNG into EvidenceStore
        case 'browser.screenshot': {
          const shot = await this.captureScreenshotEvidence(page, step.id, context, {
            fullPage: params.fullPage !== false,
            filename: params.filename ? String(params.filename) : undefined,
            selector: params.selector ? String(params.selector) : undefined,
          });
          evidenceIds.push(shot.evidenceId);
          output = {
            evidenceId: shot.evidenceId,
            filePath: shot.filePath,
            sizeBytes: shot.sizeBytes,
            url: page.url(),
          };
          break;
        }

        // Text assertion: polls container innerText through SPA hydration up to 8s ceiling
        case 'browser.assertText': {
          const selector = String(params.selector ?? 'body');
          const expected = String(params.expected ?? params.text ?? '');
          const exact = params.exact === true;
          const waitBudgetMs = Math.min(timeout, 8_000);
          const deadline = Date.now() + waitBudgetMs;
          const loc = page.locator(selector).first();

          // Wait for the target container to mount, then poll through SPA hydration until
          // the expected text renders (prevents false FLAKY retries during hash transitions)
          await loc.waitFor({ state: 'visible', timeout: waitBudgetMs });
          let actual = '';
          let matched = false;
          while (true) {
            try {
              actual = (await loc.innerText({ timeout: Math.min(2_000, timeout) })).trim();
              matched = exact ? actual === expected : actual.includes(expected);
              if (matched) break;
            } catch {
              // Container may temporarily detach while Vue Router swaps route components
            }
            if (Date.now() >= deadline) break;
            await page.waitForTimeout(150);
          }

          output = { selector, expected, actual, matched };
          if (!matched) {
            throw new Error(
              `browser.assertText failed on '${selector}': expected ${exact ? 'exact' : 'substring'} '${expected}', got '${actual.slice(0, 200)}'`
            );
          }
          break;
        }

        // URL assertion: polls page.url() up to 6s so Vue Router client redirects settle
        case 'browser.assertUrl': {
          const expected = String(params.expected ?? params.url ?? '');
          const regexStr = params.regex ? String(params.regex) : undefined;
          const exact = params.exact === true;
          const waitBudgetMs = Math.min(timeout, 6_000);
          const deadline = Date.now() + waitBudgetMs;

          // Poll briefly so client-side Vue Router redirects (e.g. legacy route redirects)
          // settle before declaring a mismatch or triggering a step retry
          let actualUrl = page.url();
          let matched = matchesUrlExpectation(actualUrl, expected, regexStr, exact);
          while (!matched && Date.now() < deadline) {
            await page.waitForTimeout(100);
            actualUrl = page.url();
            matched = matchesUrlExpectation(actualUrl, expected, regexStr, exact);
          }

          output = { actualUrl, expected: regexStr ?? expected, matched };
          if (!matched) {
            throw new Error(
              `browser.assertUrl failed: expected '${regexStr ?? expected}', actual '${actualUrl}'`
            );
          }
          break;
        }

        // Visibility assertion: auto-waits for target visible/hidden state transition
        case 'browser.assertVisible': {
          const selector = String(params.selector ?? '');
          const expectedVisible = params.visible !== false;
          const waitBudgetMs = Math.min(timeout, 6_000);
          const loc = page.locator(selector).first();
          let isVisible = false;
          try {
            // Auto-wait for the expected visibility transition before evaluating
            await loc.waitFor({
              state: expectedVisible ? 'visible' : 'hidden',
              timeout: waitBudgetMs,
            });
            isVisible = await loc.isVisible();
          } catch {
            isVisible = await loc.isVisible().catch(() => false);
          }
          output = { selector, expectedVisible, isVisible };
          if (isVisible !== expectedVisible) {
            throw new Error(
              `browser.assertVisible failed for '${selector}': expected visible=${expectedVisible}, actual=${isVisible}`
            );
          }
          break;
        }

        // Read-only DOM probe: statically rejects mutating storage or network APIs first
        case 'browser.evaluateReadOnly': {
          const expression = String(params.expression ?? params.script ?? '');
          if (!expression) {
            throw new Error('browser.evaluateReadOnly requires params.expression');
          }
          // Block expressions capable of mutating storage, cookies, or issuing network writes
          for (const pat of MUTATING_EVAL_PATTERNS) {
            if (pat.test(expression)) {
              throw new Error(
                `browser.evaluateReadOnly rejected mutating expression matching ${pat}`
              );
            }
          }
          const value = await page.evaluate(
            (expr) => {
              // eslint-disable-next-line no-new-func
              const fn = new Function(`return (${expr});`);
              return fn();
            },
            expression
          );
          output = { value };
          break;
        }

        // Browser UI login: automates form fill/submit and mirrors acquired cookies to ActorSession
        case 'actor.login': {
          const actorId = String(
            params.actor ?? params.actorId ?? step.actor ?? 'browser-user'
          );
          const loginUrl = resolveBrowserUrl(
            String(params.loginUrl ?? params.url ?? '/login'),
            context
          );
          await page.goto(loginUrl, { waitUntil: 'domcontentloaded', timeout });
          await waitForSpaHydration(page, loginUrl, timeout);

          const userSel = String(
            params.usernameSelector ??
              params.phoneSelector ??
              'input[name="phone"], input[name="username"], input[type="tel"], input[type="text"]'
          );
          const passSel = String(
            params.passwordSelector ??
              params.codeSelector ??
              'input[name="code"], input[name="password"], input[type="password"]'
          );
          const submitSel = String(
            params.submitSelector ??
              'button[type="submit"], button:has-text("登录"), button:has-text("Login")'
          );

          const username = String(params.phone ?? params.username ?? '');
          const secret = String(params.code ?? params.password ?? '');

          if (username) {
            const uLoc = page.locator(userSel).first();
            await uLoc.waitFor({ state: 'visible', timeout });
            await uLoc.fill(username, { timeout });
          }
          if (secret) {
            const pLoc = page.locator(passSel).first();
            await pLoc.waitFor({ state: 'visible', timeout });
            await pLoc.fill(secret, { timeout });
          }
          if (params.submitSelector !== false) {
            const sLoc = page.locator(submitSel).first();
            await sLoc.waitFor({ state: 'visible', timeout });
            await sLoc.click({ timeout });
          }
          if (params.waitForSelector) {
            await page.locator(String(params.waitForSelector)).first().waitFor({
              state: 'visible',
              timeout,
            });
          } else {
            await page.waitForLoadState('networkidle', { timeout: 5_000 }).catch(() => undefined);
          }

          // Mirror newly acquired browser cookies into ActorSession so subsequent api.* steps share auth
          const cookies = await session.browserContext.cookies();
          const cookieHeader = cookies.map((c) => `${c.name}=${c.value}`).join('; ');
          const actorSession: ActorSession = {
            actorId,
            role: String(params.role ?? 'user'),
            authStrategy: 'browser-ui',
            cookies: cookies.map((c) => ({
              name: c.name,
              value: c.value,
              domain: c.domain,
              path: c.path,
              httpOnly: c.httpOnly,
              secure: c.secure,
            })),
            headers: cookieHeader ? { Cookie: cookieHeader } : {},
            authenticatedAt: new Date().toISOString(),
          };
          context.setActor(actorSession);
          context.activeActorId = actorId;

          const shot = await this.captureScreenshotEvidence(page, step.id, context, {
            filename: `${step.id}_login.png`,
          });
          evidenceIds.push(shot.evidenceId);
          output = {
            actorId,
            url: page.url(),
            cookieCount: cookies.length,
            screenshotEvidenceId: shot.evidenceId,
          };
          break;
        }

        default:
          throw new Error(`Unsupported browser action '${step.action}'`);
      }

      // Attribute only errors emitted during this step window
      const newConsoleErrors = session.consoleErrors.slice(errStartIdx);
      const newPageErrors = session.pageErrors.slice(pageErrStartIdx);
      const newFailedResponses = session.failedResponses.slice(failedRespStartIdx);
      const allErrors = [
        ...newConsoleErrors.map((e) => `[console.error] ${e}`),
        ...newPageErrors.map((e) => `[pageerror] ${e}`),
      ];

      if (allErrors.length > 0) {
        const logEv = await context.evidence.recordLog(
          step.id,
          allErrors.join('\n'),
          { failedResponses: newFailedResponses }
        );
        evidenceIds.push(logEv.id);
      }

      output.consoleErrors = newConsoleErrors;
      output.pageErrors = newPageErrors;
      output.failedResponses = newFailedResponses;

      if (step.saveAs) {
        context.setVar(step.saveAs, output);
      }

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: 'PASSED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output,
        evidenceIds: evidenceIds.length > 0 ? evidenceIds : undefined,
        consoleErrors: allErrors.length > 0 ? allErrors : undefined,
      };
    } catch (err) {
      // Automatically attach a full-page diagnostic screenshot whenever a browser step fails
      if (session) {
        try {
          const failShot = await this.captureScreenshotEvidence(
            session.page,
            `${step.id}_failure`,
            context,
            { fullPage: true }
          );
          evidenceIds.push(failShot.evidenceId);
        } catch {
          // Best-effort failure screenshot
        }
      }

      const msg = err instanceof Error ? err.message : String(err);
      const isInfra =
        /Executable doesn't exist|net::ERR_CONNECTION_REFUSED|Target page, context or browser has been closed/i.test(
          msg
        );

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: isInfra ? 'INFRA_ERROR' : 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        evidenceIds: evidenceIds.length > 0 ? evidenceIds : undefined,
        consoleErrors: session
          ? [...session.consoleErrors, ...session.pageErrors]
          : undefined,
        error: {
          message: msg,
          code: isInfra ? 'BROWSER_INFRA_ERROR' : 'BROWSER_STEP_FAILED',
          stack: err instanceof Error ? err.stack : undefined,
        },
      };
    }
  }

  /**
   * Exports the recorded Playwright trace ZIP into `EvidenceStore` and cleanly
   * closes the browser context and Chromium process for `context.executionId`.
   */
  async cleanup(context: ExecutionContext): Promise<void> {
    const session = this.sessions.get(context.executionId);
    if (!session) return;
    this.sessions.delete(context.executionId);

    if (session.tracingStarted) {
      const tmpTracePath = path.join(
        os.tmpdir(),
        `aqa_trace_${context.executionId}_${Date.now()}.zip`
      );
      try {
        await session.browserContext.tracing.stop({ path: tmpTracePath });
        const traceBuf = await fs.readFile(tmpTracePath);
        if (this.evidenceStore) {
          await this.evidenceStore.saveArtifact({
            projectId: context.projectId,
            testRunId: context.runId,
            testExecutionId: context.executionId,
            kind: 'CUSTOM',
            filename: `${context.executionId}_playwright_trace.zip`,
            content: traceBuf,
            mimeType: 'application/zip',
            summary: 'Playwright execution trace archive',
          });
        }
        await fs.unlink(tmpTracePath).catch(() => undefined);
      } catch {
        // Ignore trace export errors during cleanup so browser shutdown always completes
      }
    }

    await session.browserContext.close().catch(() => undefined);
    await session.browser.close().catch(() => undefined);
  }

  /**
   * Verifies that a local Playwright Chromium binary is installed and resolvable.
   */
  async healthCheck(): Promise<{ ok: boolean; details?: Record<string, unknown> }> {
    try {
      const executablePath = chromium.executablePath();
      return { ok: Boolean(executablePath), details: { executablePath } };
    } catch (err) {
      return {
        ok: false,
        details: { error: err instanceof Error ? err.message : String(err) },
      };
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/browser-runner' as const;
