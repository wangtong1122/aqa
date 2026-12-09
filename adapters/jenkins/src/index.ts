/**
 * @module @aqa/adapter-jenkins
 * Jenkins CI/CD adapter converting AQA independent Oracle verdicts into JUnit XML reports,
 * declarative `Jenkinsfile` pipelines, and optional release-gate webhook notifications.
 *
 * Verdict translation rules (honest 6-state Oracle -> JUnit XML):
 * - `FAILED` -> `<failure>`: genuine product assertion regression.
 * - `INFRA_ERROR` | `BLOCKED` -> `<error>`: environment/dependency fault distinct from product bugs.
 * - `INCONCLUSIVE` -> `<skipped>`: oracle could not confirm pass/fail cleanly; never falsely passed.
 * - `PASSED` (and non-failing verdicts) -> self-closing `<testcase/>`.
 */
import type { ReleaseVerdict, TestVerdict } from '@aqa/shared-types';
import { z } from 'zod';

/** Canonical workspace package identifier for the Jenkins CI/CD adapter. */
export const PACKAGE_NAME = '@aqa/adapter-jenkins' as const;

/**
 * Single test-case execution record translated into one JUnit XML `<testcase>` element.
 */
export interface JUnitTestCaseRecord {
  /** Unique test-case identifier within AQA. */
  id: string;
  /** Display name rendered in the JUnit `name` attribute. */
  name: string;
  /** Logical suite or strategy grouping rendered in the JUnit `classname` attribute. */
  className: string;
  /** Independent Oracle 6-state verdict (`PASSED | FAILED | INFRA_ERROR | BLOCKED | INCONCLUSIVE | FLAKY`). */
  verdict: TestVerdict;
  /** Test execution duration in milliseconds (converted to seconds with 3-decimal precision). */
  durationMs: number;
  /** Optional diagnostic detail attached to `<failure>`, `<error>`, or `<skipped>` elements. */
  failureMessage?: string;
}

/**
 * Aggregated AQA run report consumed by {@link JenkinsCiCdAdapter}.
 */
export interface JenkinsGateReport {
  /** Project name emitted as the JUnit `<testsuite name="...">` attribute. */
  projectName: string;
  /** Unique AQA test run identifier. */
  runId: string;
  /** Final release-gate decision (`ALLOW`, `WARN`, or `BLOCK`). */
  verdict: ReleaseVerdict;
  /** Composite quality score on a 0–100 scale. */
  qualityScore: number;
  /** Individual test-case verdicts included in the JUnit XML report. */
  cases: JUnitTestCaseRecord[];
  /** Release-gate policy findings forwarded to webhook subscribers. */
  reasons: string[];
}

/**
 * Common CI/CD adapter contract tailored to Jenkins JUnit XML and webhook reporting.
 */
export interface CiCdAdapter {
  /** Unique adapter registry key. */
  readonly name: string;
  /** Adapter category discriminator for CI/CD systems. */
  readonly kind: 'cicd';
  /** Serializes AQA test verdicts into a standard JUnit XML `<testsuite>` document. */
  formatJUnitXml(report: JenkinsGateReport): string;
  /** Generates a declarative `Jenkinsfile` running AQA analysis, testing, mutation, and gating. */
  generatePipelineConfig(projectSlug: string): string;
  /** Dispatches gate summary via webhook (or returns `dry-run` when unconfigured) alongside JUnit XML. */
  reportGateStatus(
    report: JenkinsGateReport
  ): Promise<{ adapter: string; delivered: boolean; mode: 'live-api' | 'dry-run'; junitXml: string }>;
}

/**
 * Zod schema validating optional Jenkins webhook delivery parameters.
 */
export const JenkinsConfigSchema = z.object({
  webhookUrl: z.string().url().optional(),
  authHeader: z.string().optional(),
});
/** Validated runtime configuration for {@link JenkinsCiCdAdapter}. */
export type JenkinsConfig = z.infer<typeof JenkinsConfigSchema>;

/**
 * Escapes the five predefined XML 1.0 special characters so arbitrary test names,
 * assertion targets, or error payloads cannot break JUnit XML parsing or inject markup.
 * @param value Raw attribute or message string.
 * @returns XML-safe escaped string.
 */
function escapeXml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;');
}

/**
 * Jenkins CI/CD adapter exporting AQA verification outcomes to Jenkins' native JUnit
 * publisher plugin and optional webhook endpoints.
 */
export class JenkinsCiCdAdapter implements CiCdAdapter {
  public readonly name = 'jenkins';
  public readonly kind = 'cicd' as const;
  private readonly config: JenkinsConfig;

  /**
   * Initializes the Jenkins adapter, resolving `JENKINS_AQA_WEBHOOK_URL` and
   * `JENKINS_AUTH_HEADER` from the environment when explicit options are omitted.
   * @param config Optional partial Jenkins configuration overrides.
   */
  constructor(config: Partial<JenkinsConfig> = {}) {
    this.config = JenkinsConfigSchema.parse({
      webhookUrl: config.webhookUrl ?? process.env.JENKINS_AQA_WEBHOOK_URL,
      authHeader: config.authHeader ?? process.env.JENKINS_AUTH_HEADER,
    });
  }

  /**
   * Translates an {@link JenkinsGateReport} into a UTF-8 JUnit XML `<testsuite>` string.
   * Preserves the semantic distinction between product failures (`<failure>`),
   * infrastructure/environment errors (`<error>`), and inconclusive checks (`<skipped>`).
   * @param report Gate report containing test-case verdicts and timings.
   * @returns Complete XML document string ready to write to `aqa-junit.xml`.
   */
  public formatJUnitXml(report: JenkinsGateReport): string {
    const total = report.cases.length;
    const failures = report.cases.filter((c) => c.verdict === 'FAILED').length;
    // Map both INFRA_ERROR and BLOCKED to JUnit `errors` so Jenkins separates env outages from product bugs.
    const errors = report.cases.filter(
      (c) => c.verdict === 'INFRA_ERROR' || c.verdict === 'BLOCKED'
    ).length;
    // Map INCONCLUSIVE to `skipped` rather than passing silently, upholding honest Oracle reporting.
    const skipped = report.cases.filter((c) => c.verdict === 'INCONCLUSIVE').length;
    // JUnit schema expects floating-point seconds (not milliseconds).
    const totalSec = (
      report.cases.reduce((acc, c) => acc + c.durationMs, 0) / 1000
    ).toFixed(3);

    const caseNodes = report.cases
      .map((c) => {
        const sec = (c.durationMs / 1000).toFixed(3);
        const attrs = `classname="${escapeXml(c.className)}" name="${escapeXml(c.name)}" time="${sec}"`;
        if (c.verdict === 'FAILED') {
          return `  <testcase ${attrs}>\n    <failure message="${escapeXml(c.failureMessage ?? 'Assertion failed')}"/>\n  </testcase>`;
        }
        if (c.verdict === 'INFRA_ERROR' || c.verdict === 'BLOCKED') {
          return `  <testcase ${attrs}>\n    <error message="${escapeXml(c.failureMessage ?? c.verdict)}"/>\n  </testcase>`;
        }
        if (c.verdict === 'INCONCLUSIVE') {
          return `  <testcase ${attrs}>\n    <skipped message="${escapeXml(c.failureMessage ?? 'INCONCLUSIVE oracle verdict')}"/>\n  </testcase>`;
        }
        return `  <testcase ${attrs}/>`;
      })
      .join('\n');

    return [
      `<?xml version="1.0" encoding="UTF-8"?>`,
      `<testsuite name="${escapeXml(report.projectName)}" tests="${total}" failures="${failures}" errors="${errors}" skipped="${skipped}" time="${totalSec}">`,
      caseNodes,
      `</testsuite>`,
      ``,
    ].join('\n');
  }

  /**
   * Generates a declarative `Jenkinsfile` integrating AQA analysis, full test execution,
   * mutation self-evaluation, release-gate checks, and `post.always` JUnit archival.
   * @param projectSlug AQA project slug interpolated into CLI commands.
   * @returns Declarative Jenkins pipeline script.
   */
  public generatePipelineConfig(projectSlug: string): string {
    return [
      `pipeline {`,
      `  agent any`,
      `  stages {`,
      `    stage('AQA Analyze') {`,
      `      steps { sh 'pnpm aqa analyze --full --project ${projectSlug}' }`,
      `    }`,
      `    stage('AQA Test') {`,
      `      steps { sh 'pnpm aqa test --full --project ${projectSlug}' }`,
      `    }`,
      `    stage('AQA Mutation Self-Eval') {`,
      `      steps { sh 'pnpm aqa mutation --project ${projectSlug}' }`,
      `    }`,
      `    stage('AQA Release Gate') {`,
      `      steps { sh 'pnpm aqa release-check --project ${projectSlug}' }`,
      `    }`,
      `  }`,
      // `post.always` with `allowEmptyResults: true` guarantees partial reports still archive
      // on early stage failures without masking the underlying build error.
      `  post {`,
      `    always { junit allowEmptyResults: true, testResults: 'aqa-junit.xml' }`,
      `  }`,
      `}`,
      ``,
    ].join('\n');
  }

  /**
   * Produces JUnit XML and optionally notifies a configured Jenkins webhook with the
   * release-gate verdict, degrading safely to `dry-run` when no `webhookUrl` is set.
   * @param report Gate report and test verdicts to publish.
   * @returns Delivery outcome containing the generated `junitXml` artifact.
   */
  public async reportGateStatus(report: JenkinsGateReport) {
    const junitXml = this.formatJUnitXml(report);
    // Dry-run path still yields valid JUnit XML for file archival in air-gapped Jenkins agents.
    if (!this.config.webhookUrl) {
      return {
        adapter: this.name,
        delivered: false,
        mode: 'dry-run' as const,
        junitXml,
      };
    }

    // Only include the Authorization header when explicitly configured to avoid sending empty credentials.
    const res = await fetch(this.config.webhookUrl, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        ...(this.config.authHeader ? { authorization: this.config.authHeader } : {}),
      },
      body: JSON.stringify({
        runId: report.runId,
        verdict: report.verdict,
        qualityScore: report.qualityScore,
        reasons: report.reasons,
      }),
    });

    return {
      adapter: this.name,
      delivered: res.ok,
      mode: 'live-api' as const,
      junitXml,
    };
  }
}

/**
 * Factory helper constructing a configured {@link JenkinsCiCdAdapter}.
 * @param config Optional partial Jenkins adapter configuration.
 * @returns Initialized Jenkins CI/CD adapter instance.
 */
export function createJenkinsCiCdAdapter(config?: Partial<JenkinsConfig>): JenkinsCiCdAdapter {
  return new JenkinsCiCdAdapter(config);
}
