/**
 * @module @aqa/adapter-github
 * GitHub Actions and Pull Request reporting adapter for AQA release gates.
 *
 * Translation & safety boundaries:
 * - Maps AQA's 3-state {@link ReleaseVerdict} (`ALLOW | WARN | BLOCK`) onto GitHub Check
 *   conclusions (`success | neutral | failure`), preserving non-blocking warning nuance.
 * - Defaults cleanly to `dry-run` whenever credentials (`GITHUB_TOKEN`), repository coordinates
 *   (`owner`/`repo`), or a target `prNumber` are absent, avoiding failed network calls locally.
 * - Generates GitHub Actions workflows with `fetch-depth: 0` so `aqa test --diff` has full
 *   git history to compute changed-file impact against `origin/main`.
 */
import type { ReleaseVerdict } from '@aqa/shared-types';
import { stringify as stringifyYaml } from 'yaml';
import { z } from 'zod';

/** Canonical workspace package identifier for the GitHub CI/CD adapter. */
export const PACKAGE_NAME = '@aqa/adapter-github' as const;

/**
 * Aggregated release-gate telemetry rendered into GitHub PR comments and Check conclusions.
 */
export interface GitHubGateReport {
  /** Human-readable project display name. */
  projectName: string;
  /** Unique AQA test run identifier. */
  runId: string;
  /** Final release-gate decision (`ALLOW`, `WARN`, or `BLOCK`). */
  verdict: ReleaseVerdict;
  /** Composite quality score on a 0–100 scale. */
  qualityScore: number;
  /** Total number of test cases evaluated in the run. */
  totalCases: number;
  /** Number of test cases that received a `PASSED` verdict. */
  passedCases: number;
  /** Number of test cases that received a `FAILED` verdict. */
  failedCases: number;
  /** Count of open critical-severity defects blocking release. */
  criticalDefects: number;
  /** Count of open high-severity defects impacting release risk. */
  highDefects: number;
  /** Aggregate 14-dimension business coverage percentage (0–100). */
  coverageScore: number;
  /** Optional business mutation kill-rate percentage (0–100). */
  mutationScore?: number;
  /** Policy findings explaining why the verdict was issued. */
  reasons: string[];
  /** Optional deep link back to the AQA Console evidence & replay viewer. */
  reportUrl?: string;
}

/**
 * Common CI/CD adapter contract for formatting reports, delivering gate status,
 * and scaffolding native pipeline YAML configuration.
 */
export interface CiCdAdapter {
  /** Unique adapter registry key. */
  readonly name: string;
  /** Adapter category discriminator for CI/CD integrations. */
  readonly kind: 'cicd';
  /** Renders a release-gate report into provider-friendly Markdown. */
  formatReportMarkdown(report: GitHubGateReport): string;
  /** Publishes the gate summary to GitHub or returns a dry-run preview when unconfigured. */
  reportGateStatus(
    report: GitHubGateReport,
    target?: { prNumber?: string; headSha?: string }
  ): Promise<{
    adapter: string;
    delivered: boolean;
    mode: 'live-api' | 'dry-run';
    conclusion: 'success' | 'neutral' | 'failure';
    markdown: string;
    externalUrl?: string;
  }>;
  /** Generates a ready-to-commit `.github/workflows/*.yml` pipeline definition. */
  generatePipelineConfig(projectSlug: string): string;
}

/**
 * Zod schema validating GitHub REST API connection parameters (supports GitHub Enterprise via `apiBaseUrl`).
 */
export const GitHubConfigSchema = z.object({
  apiBaseUrl: z.string().url().default('https://api.github.com'),
  token: z.string().optional(),
  owner: z.string().optional(),
  repo: z.string().optional(),
});
/** Validated configuration object for {@link GitHubCiCdAdapter}. */
export type GitHubConfig = z.infer<typeof GitHubConfigSchema>;

/**
 * GitHub CI/CD adapter translating AQA quality gate verdicts into PR comments,
 * Check conclusions, and GitHub Actions workflow YAML.
 */
export class GitHubCiCdAdapter implements CiCdAdapter {
  public readonly name = 'github';
  public readonly kind = 'cicd' as const;
  private readonly config: GitHubConfig;

  /**
   * Initializes the GitHub adapter, auto-discovering `GITHUB_TOKEN` and `GITHUB_REPOSITORY`
   * from the GitHub Actions runtime environment when explicit config values are omitted.
   * @param config Optional explicit API base URL, token, owner, and repo overrides.
   */
  constructor(config: Partial<GitHubConfig> = {}) {
    // GitHub Actions exposes `GITHUB_REPOSITORY` as `<owner>/<repo>`; split once for defaults.
    const repoEnv = process.env.GITHUB_REPOSITORY?.split('/');
    this.config = GitHubConfigSchema.parse({
      apiBaseUrl: config.apiBaseUrl ?? 'https://api.github.com',
      token: config.token ?? process.env.GITHUB_TOKEN,
      owner: config.owner ?? repoEnv?.[0],
      repo: config.repo ?? repoEnv?.[1],
    });
  }

  /**
   * Translates an AQA {@link ReleaseVerdict} to the closest GitHub Check Run conclusion.
   * `WARN` maps to `'neutral'` so advisory warnings surface on the PR without hard-blocking merges.
   * @param verdict AQA release gate verdict.
   * @returns GitHub conclusion enum (`'success'`, `'neutral'`, or `'failure'`).
   */
  public mapVerdictToConclusion(verdict: ReleaseVerdict): 'success' | 'neutral' | 'failure' {
    if (verdict === 'ALLOW') return 'success';
    if (verdict === 'WARN') return 'neutral';
    return 'failure';
  }

  /**
   * Formats an AQA release-gate report as a concise GitHub Flavored Markdown PR comment.
   * @param report Gate metrics, defect counts, and policy findings.
   * @returns Rendered Markdown body suitable for GitHub issue/PR comment APIs.
   */
  public formatReportMarkdown(report: GitHubGateReport): string {
    const lines = [
      `## AQA Quality Gate: \`${report.verdict}\``,
      ``,
      `- **Project**: ${report.projectName}`,
      `- **Run**: \`${report.runId}\``,
      `- **Quality Score**: **${report.qualityScore.toFixed(1)}/100**`,
      `- **Tests**: ${report.passedCases}/${report.totalCases} passed, ${report.failedCases} failed`,
      `- **Critical/High Defects**: ${report.criticalDefects} critical / ${report.highDefects} high`,
      `- **14-Dimension Coverage**: ${report.coverageScore.toFixed(1)}%`,
      // Omit mutation line when mutation self-evaluation was not executed in this run.
      ...(report.mutationScore !== undefined
        ? [`- **Mutation Score**: ${report.mutationScore.toFixed(1)}%`]
        : []),
      ``,
      `### Gate Findings`,
      ...(report.reasons.length > 0
        ? report.reasons.map((r) => `- ${r}`)
        : ['- All release gate policies passed.']),
    ];
    if (report.reportUrl) {
      lines.push('', `[Inspect Evidence & Replay in AQA Console](${report.reportUrl})`);
    }
    return lines.join('\n');
  }

  /**
   * Posts the formatted quality-gate summary as a GitHub Pull Request comment via the REST API,
   * or falls back to `dry-run` when credentials or a `prNumber` are unavailable.
   * @param report Release gate metrics and verdict to publish.
   * @param target Optional PR number and commit SHA targeting metadata.
   * @returns Delivery outcome containing the resolved conclusion and rendered Markdown.
   */
  public async reportGateStatus(
    report: GitHubGateReport,
    target: { prNumber?: string; headSha?: string } = {}
  ) {
    const markdown = this.formatReportMarkdown(report);
    const conclusion = this.mapVerdictToConclusion(report.verdict);

    // Dry-run guard allows local CLI runs and unit tests to inspect rendered payloads safely.
    if (!this.config.token || !this.config.owner || !this.config.repo) {
      return {
        adapter: this.name,
        delivered: false,
        mode: 'dry-run' as const,
        conclusion,
        markdown,
      };
    }

    if (target.prNumber) {
      // GitHub models PR conversation comments under the Issues API (`/issues/:prNumber/comments`).
      const url = `${this.config.apiBaseUrl.replace(/\/$/, '')}/repos/${this.config.owner}/${this.config.repo}/issues/${target.prNumber}/comments`;
      const res = await fetch(url, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          authorization: `Bearer ${this.config.token}`,
          accept: 'application/vnd.github+json',
        },
        body: JSON.stringify({ body: markdown }),
      });
      return {
        adapter: this.name,
        delivered: res.ok,
        mode: 'live-api' as const,
        conclusion,
        markdown,
        externalUrl: url,
      };
    }

    // Without a PR number (e.g., direct branch push), skip PR comment delivery gracefully.
    return {
      adapter: this.name,
      delivered: false,
      mode: 'dry-run' as const,
      conclusion,
      markdown,
    };
  }

  /**
   * Generates a complete GitHub Actions workflow YAML integrating AQA analysis,
   * diff-impacted testing, and release-gate evaluation on PRs and `main` pushes.
   * @param projectSlug AQA project slug passed to `--project` CLI flags.
   * @returns Serialized YAML workflow document.
   */
  public generatePipelineConfig(projectSlug: string): string {
    return stringifyYaml({
      name: 'AQA Autonomous Quality Gate',
      on: {
        pull_request: { branches: ['main'] },
        push: { branches: ['main'] },
      },
      jobs: {
        'aqa-gate': {
          'runs-on': 'ubuntu-latest',
          steps: [
            // Full history (`fetch-depth: 0`) is mandatory so `aqa test --diff --base origin/main`
            // can resolve the merge-base commit and compute changed-file impact accurately.
            { uses: 'actions/checkout@v4', with: { 'fetch-depth': 0 } },
            { name: 'Analyze project', run: `pnpm aqa analyze --full --project ${projectSlug}` },
            { name: 'Run diff-impacted tests', run: `pnpm aqa test --diff --base origin/main --project ${projectSlug}` },
            { name: 'Evaluate release gate', run: `pnpm aqa release-check --project ${projectSlug}` },
          ],
        },
      },
    });
  }
}

/**
 * Factory helper constructing a configured {@link GitHubCiCdAdapter}.
 * @param config Optional partial GitHub adapter configuration.
 * @returns Initialized GitHub CI/CD adapter instance.
 */
export function createGitHubCiCdAdapter(config?: Partial<GitHubConfig>): GitHubCiCdAdapter {
  return new GitHubCiCdAdapter(config);
}
