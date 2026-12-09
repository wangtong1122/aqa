/**
 * @module @aqa/adapter-gitlab
 * GitLab CI and Merge Request Notes reporting adapter for AQA release gates.
 *
 * Translation & protocol invariants:
 * - GitLab commit statuses lack a `neutral` conclusion, so `ALLOW` and `WARN` both map to
 *   `'success'` (non-blocking) while the Markdown MR note explicitly flags `WARN` for manual
 *   review; only `BLOCK` translates to `'failed'`.
 * - Encodes `projectId` via `encodeURIComponent` because GitLab API v4 accepts both numeric
 *   IDs and slash-delimited `group/project` namespace paths.
 * - Falls back to `dry-run` whenever `GITLAB_TOKEN`, `CI_PROJECT_ID`, or `mrIid` is missing.
 */
import type { ReleaseVerdict } from '@aqa/shared-types';
import { stringify as stringifyYaml } from 'yaml';
import { z } from 'zod';

/** Canonical workspace package identifier for the GitLab CI/CD adapter. */
export const PACKAGE_NAME = '@aqa/adapter-gitlab' as const;

/**
 * Standardized release-gate payload rendered into GitLab Merge Request notes.
 */
export interface ReleaseGateReportInput {
  /** Human-readable project display name. */
  projectName: string;
  /** Unique AQA test run identifier. */
  runId: string;
  /** Final release-gate decision (`ALLOW`, `WARN`, or `BLOCK`). */
  verdict: ReleaseVerdict;
  /** Composite quality score on a 0–100 scale. */
  qualityScore: number;
  /** Total test cases evaluated in this run. */
  totalCases: number;
  /** Test cases achieving a `PASSED` verdict. */
  passedCases: number;
  /** Test cases achieving a `FAILED` verdict. */
  failedCases: number;
  /** Count of open critical-severity defects. */
  criticalDefects: number;
  /** Count of open high-severity defects. */
  highDefects: number;
  /** Aggregate 14-dimension coverage percentage (0–100). */
  coverageScore: number;
  /** Optional business mutation kill-rate percentage (0–100). */
  mutationScore?: number;
  /** Human-readable release-gate rationale entries. */
  reasons: string[];
  /** Optional deep link to the AQA Console full run report. */
  reportUrl?: string;
}

/**
 * Delivery summary returned after posting (or dry-running) a GitLab MR gate note.
 */
export interface CiCdReportResult {
  /** Adapter identifier (`'gitlab'`). */
  adapter: string;
  /** `true` only when the GitLab API returned an HTTP 2xx response. */
  delivered: boolean;
  /** Indicates live API delivery vs local dry-run formatting. */
  mode: 'live-api' | 'dry-run';
  /** Rendered GitLab Flavored Markdown table and findings list. */
  markdown: string;
  /** Target GitLab API endpoint URL when `mode === 'live-api'`. */
  externalUrl?: string;
}

/**
 * Common CI/CD adapter interface implemented by {@link GitLabCiCdAdapter}.
 */
export interface CiCdAdapter {
  /** Unique adapter registry key. */
  readonly name: string;
  /** Adapter category discriminator for CI/CD systems. */
  readonly kind: 'cicd';
  /** Renders release-gate metrics into a GitLab Markdown report. */
  formatReportMarkdown(report: ReleaseGateReportInput): string;
  /** Posts the report to a GitLab Merge Request or returns a dry-run preview. */
  reportGateStatus(
    report: ReleaseGateReportInput,
    target?: Record<string, string>
  ): Promise<CiCdReportResult>;
  /** Generates a 3-stage `.gitlab-ci.yml` pipeline configuration. */
  generatePipelineConfig(projectSlug: string): string;
}

/**
 * Zod schema validating GitLab API v4 connection settings (supports self-hosted GitLab instances).
 */
export const GitLabConfigSchema = z.object({
  baseUrl: z.string().url().default('https://gitlab.com/api/v4'),
  token: z.string().optional(),
  projectId: z.string().optional(),
});
/** Validated configuration object for {@link GitLabCiCdAdapter}. */
export type GitLabConfig = z.infer<typeof GitLabConfigSchema>;

/**
 * GitLab CI/CD adapter integrating AQA release-gate reports into GitLab Merge Requests
 * and generating native `.gitlab-ci.yml` pipeline definitions.
 */
export class GitLabCiCdAdapter implements CiCdAdapter {
  public readonly name = 'gitlab';
  public readonly kind = 'cicd' as const;
  private readonly config: GitLabConfig;

  /**
   * Initializes the GitLab adapter, falling back to standard GitLab CI environment variables
   * (`GITLAB_API_URL`, `GITLAB_TOKEN`, `CI_PROJECT_ID`) when explicit overrides are omitted.
   * @param config Optional partial GitLab configuration overrides.
   */
  constructor(config: Partial<GitLabConfig> = {}) {
    this.config = GitLabConfigSchema.parse({
      baseUrl: config.baseUrl ?? process.env.GITLAB_API_URL ?? 'https://gitlab.com/api/v4',
      token: config.token ?? process.env.GITLAB_TOKEN,
      projectId: config.projectId ?? process.env.CI_PROJECT_ID,
    });
  }

  /**
   * Maps an AQA {@link ReleaseVerdict} onto a GitLab pipeline/commit status state.
   * Because GitLab lacks a neutral state, `WARN` maps to `'success'` so advisory findings do
   * not hard-block pipelines while still surfacing prominently in the MR note.
   * @param verdict AQA release gate verdict.
   * @returns GitLab commit status string (`'success'`, `'failed'`, or `'canceled'`).
   */
  public mapVerdictToGitLabState(verdict: ReleaseVerdict): 'success' | 'failed' | 'canceled' {
    if (verdict === 'ALLOW') return 'success';
    if (verdict === 'WARN') return 'success';
    return 'failed';
  }

  /**
   * Renders a structured Markdown table and gate-reason checklist for GitLab Merge Request notes.
   * @param report Release-gate summary input.
   * @returns Formatted GitLab Markdown string.
   */
  public formatReportMarkdown(report: ReleaseGateReportInput): string {
    // Expand terse enum verdicts into self-explanatory reviewer banners.
    const statusLabel =
      report.verdict === 'ALLOW'
        ? 'ALLOW (Release Approved)'
        : report.verdict === 'WARN'
          ? 'WARN (Manual Review Recommended)'
          : 'BLOCK (Release Blocked)';

    const lines = [
      `## AQA Autonomous Quality Gate — ${statusLabel}`,
      ``,
      `| Metric | Value |`,
      `| --- | --- |`,
      `| Project | ${report.projectName} |`,
      `| Run ID | \`${report.runId}\` |`,
      `| Quality Score | **${report.qualityScore.toFixed(1)} / 100** |`,
      `| Test Cases | ${report.passedCases}/${report.totalCases} passed (${report.failedCases} failed) |`,
      `| Open Defects | Critical: ${report.criticalDefects}, High: ${report.highDefects} |`,
      `| 14-Dim Coverage | ${report.coverageScore.toFixed(1)}% |`,
      // Only include mutation kill score when mutation evaluation ran in this pipeline.
      ...(report.mutationScore !== undefined
        ? [`| Mutation Kill Score | ${report.mutationScore.toFixed(1)}% |`]
        : []),
      ``,
      `### Gate Reasons`,
      ...(report.reasons.length > 0
        ? report.reasons.map((r) => `- ${r}`)
        : ['- All configured quality gate thresholds satisfied.']),
    ];
    if (report.reportUrl) {
      lines.push('', `[Open Full Report in AQA Console](${report.reportUrl})`);
    }
    return lines.join('\n');
  }

  /**
   * Posts the quality-gate report to the target Merge Request via GitLab Notes API v4,
   * or returns a safe `dry-run` result when credentials or MR IID are unavailable.
   * @param report Release-gate payload to publish.
   * @param target Optional Merge Request IID and commit SHA (falls back to `CI_MERGE_REQUEST_IID`).
   * @returns Delivery result with rendered Markdown and API endpoint URL if sent.
   */
  public async reportGateStatus(
    report: ReleaseGateReportInput,
    target: { mrIid?: string; commitSha?: string } = {}
  ): Promise<CiCdReportResult> {
    const markdown = this.formatReportMarkdown(report);
    // Avoid unauthenticated network requests during local runs or offline test suites.
    if (!this.config.token || !this.config.projectId) {
      return {
        adapter: this.name,
        delivered: false,
        mode: 'dry-run',
        markdown,
      };
    }

    const mrIid = target.mrIid ?? process.env.CI_MERGE_REQUEST_IID;
    if (mrIid) {
      // GitLab requires URL-encoding `projectId` so namespace/slug identifiers (containing `/`) work.
      const url = `${this.config.baseUrl.replace(/\/$/, '')}/projects/${encodeURIComponent(this.config.projectId)}/merge_requests/${encodeURIComponent(mrIid)}/notes`;
      const res = await fetch(url, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'PRIVATE-TOKEN': this.config.token,
        },
        body: JSON.stringify({ body: markdown }),
      });
      return {
        adapter: this.name,
        delivered: res.ok,
        mode: 'live-api',
        markdown,
        externalUrl: url,
      };
    }

    // Branch pipelines without an associated MR IID safely degrade to dry-run output.
    return {
      adapter: this.name,
      delivered: false,
      mode: 'dry-run',
      markdown,
    };
  }

  /**
   * Generates a 3-stage `.gitlab-ci.yml` configuration wiring AQA analysis, diff-scoped
   * test execution, and release-gate verification sequentially.
   * @param projectSlug AQA project slug passed to `--project` CLI flags.
   * @returns Serialized YAML string for `.gitlab-ci.yml`.
   */
  public generatePipelineConfig(projectSlug: string): string {
    // Explicit stage ordering ensures diff testing runs only after knowledge-graph analysis,
    // and the release gate evaluates after test evidence is persisted.
    return stringifyYaml({
      stages: ['aqa-analyze', 'aqa-test', 'aqa-release-gate'],
      'aqa:analyze': {
        stage: 'aqa-analyze',
        script: [`pnpm aqa analyze --full --project ${projectSlug}`],
      },
      'aqa:diff-test': {
        stage: 'aqa-test',
        script: [`pnpm aqa test --diff --base origin/main --project ${projectSlug}`],
      },
      'aqa:release-check': {
        stage: 'aqa-release-gate',
        script: [`pnpm aqa release-check --project ${projectSlug}`],
      },
    });
  }
}

/**
 * Factory helper constructing a configured {@link GitLabCiCdAdapter}.
 * @param config Optional partial GitLab adapter configuration.
 * @returns Initialized GitLab CI/CD adapter instance.
 */
export function createGitLabCiCdAdapter(config?: Partial<GitLabConfig>): GitLabCiCdAdapter {
  return new GitLabCiCdAdapter(config);
}
