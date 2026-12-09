/**
 * @module @aqa/adapter-claude-code
 * External-agent bridge wrapping the Claude Code CLI (`claude`) for AQA workflows.
 *
 * Architectural invariants:
 * - Opt-in live execution: `enableLiveCli` defaults to `false` so CI and offline runs
 *   stay deterministic and never spawn external binaries unexpectedly.
 * - Read-only safety boundary: live invocations restrict `--allowedTools` to read-only
 *   inspection tools (`Read`, `Glob`, `Grep` by default), upholding AQA's redline that
 *   external agents must never mutate target source code or frozen test expectations.
 * - Graceful degradation: if live CLI execution is disabled or fails, the adapter falls
 *   back deterministically to a schema-valid Unified Test DSL or read-only summary.
 */
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { compileTestDsl, type CompiledExecutionPlan } from '@aqa/dsl-compiler';
import { parseTestDsl, serializeTestDslToYaml, type TestDslDocument } from '@aqa/test-dsl';
import { z } from 'zod';

// Use promisified execFile (never exec) so user prompts are passed as raw argv elements
// without shell interpolation, preventing command injection.
const execFileAsync = promisify(execFile);

/** Canonical workspace package identifier for the Claude Code external-agent adapter. */
export const PACKAGE_NAME = '@aqa/adapter-claude-code' as const;

/**
 * Input payload describing a delegated QA task for an external coding agent.
 */
export interface ExternalAgentTask {
  /** Stable correlation identifier used for logging and fallback DSL ID synthesis. */
  taskId: string;
  /** Semantic task category controlling prompt routing and offline fallback behavior. */
  kind: 'generate-dsl' | 'analyze-defect' | 'review-coverage' | 'custom';
  /** Natural-language instruction forwarded verbatim to the external agent CLI. */
  prompt: string;
  /** Optional repository directory used as the subprocess working directory. */
  workingDirectory?: string;
  /** Optional relative file paths supplied as read-only context hints. */
  contextFiles?: string[];
  /** Explicit read-only guard flag; defaults to enforced (`true`) unless set to `false`. */
  readOnly?: boolean;
  /** Per-task subprocess timeout override in milliseconds. */
  timeoutMs?: number;
  /** Arbitrary caller metadata preserved for tracing or orchestration hooks. */
  metadata?: Record<string, unknown>;
}

/**
 * Normalized response returned by external-agent invocations across live and fallback modes.
 */
export interface ExternalAgentResult {
  /** Adapter identifier (`'claude-code'`). */
  adapter: string;
  /** Echoed task identifier from the originating {@link ExternalAgentTask}. */
  taskId: string;
  /** Terminal outcome: `COMPLETED` for live CLI success, `FALLBACK` for deterministic synthesis. */
  status: 'COMPLETED' | 'FALLBACK' | 'FAILED';
  /** Execution path taken to produce this result. */
  mode: 'cli' | 'heuristic-fallback';
  /** Raw stdout from the CLI or serialized YAML/summary produced by the fallback path. */
  outputText: string;
  /** Parsed Unified Test DSL document populated when `kind === 'generate-dsl'` falls back. */
  generatedDsl?: TestDslDocument;
  /** Pre-compiled execution plan (including frozen SHA-256 hash) for `generatedDsl`. */
  compiledPlan?: CompiledExecutionPlan;
  /** Structured supplementary diagnostics such as read-only enforcement state. */
  artifacts?: Record<string, unknown>;
  /** Wall-clock elapsed time in milliseconds (clamped to >= 1ms for telemetry consistency). */
  durationMs: number;
  /** Optional error detail populated on unrecovered failures. */
  error?: string;
}

/**
 * Runtime availability and operating-mode snapshot reported by {@link ExternalAgentAdapter.healthCheck}.
 */
export interface AdapterHealth {
  /** Adapter name reporting health status. */
  adapter: string;
  /** Always `true` when deterministic fallback is available, even if the CLI binary is absent. */
  available: boolean;
  /** Active execution mode that subsequent invocations will attempt first. */
  mode: 'cli' | 'api' | 'heuristic-fallback';
  /** Human-readable CLI version string or fallback rationale. */
  details?: string;
}

/**
 * Common contract implemented by external AI coding-agent adapters in AQA.
 */
export interface ExternalAgentAdapter {
  /** Unique adapter registry key. */
  readonly name: string;
  /** Adapter category discriminator used by the AQA adapter registry. */
  readonly kind: 'external-agent';
  /** Probes binary/runtime availability without performing mutating work. */
  healthCheck(): Promise<AdapterHealth>;
  /** Executes a delegated task via live CLI or deterministic heuristic fallback. */
  invoke(task: ExternalAgentTask): Promise<ExternalAgentResult>;
}

/**
 * Zod schema validating {@link ClaudeCodeAdapter} configuration with safe offline defaults.
 * `allowedTools` defaults strictly to read-only inspection tools to prevent SUT mutation.
 */
export const ClaudeCodeConfigSchema = z.object({
  binaryPath: z.string().default('claude'),
  enableLiveCli: z.boolean().default(false),
  defaultTimeoutMs: z.number().int().positive().default(60_000),
  allowedTools: z.array(z.string()).default(['Read', 'Glob', 'Grep']),
});
/** Validated runtime configuration for {@link ClaudeCodeAdapter}. */
export type ClaudeCodeConfig = z.infer<typeof ClaudeCodeConfigSchema>;

/**
 * External-agent adapter integrating Anthropic's Claude Code CLI into AQA's QA pipeline.
 * Operates in deterministic heuristic-fallback mode unless `enableLiveCli` is explicitly enabled.
 */
export class ClaudeCodeAdapter implements ExternalAgentAdapter {
  public readonly name = 'claude-code';
  public readonly kind = 'external-agent' as const;
  private readonly config: ClaudeCodeConfig;

  /**
   * Creates a new Claude Code adapter instance with Zod-validated defaults.
   * @param config Partial configuration overrides merged with {@link ClaudeCodeConfigSchema} defaults.
   */
  constructor(config: Partial<ClaudeCodeConfig> = {}) {
    this.config = ClaudeCodeConfigSchema.parse(config);
  }

  /**
   * Verifies whether the configured `claude` binary is reachable when live mode is enabled.
   * Always reports `available: true` because the deterministic fallback remains operational
   * even when the CLI is disabled or missing from `PATH`.
   * @returns Health descriptor indicating `cli` or `heuristic-fallback` mode.
   */
  public async healthCheck(): Promise<AdapterHealth> {
    if (!this.config.enableLiveCli) {
      return {
        adapter: this.name,
        available: true,
        mode: 'heuristic-fallback',
        details: 'Deterministic fallback mode active (enableLiveCli=false)',
      };
    }
    try {
      // Short 5s probe prevents startup health checks from stalling on broken PATH shims.
      const { stdout } = await execFileAsync(this.config.binaryPath, ['--version'], {
        timeout: 5_000,
      });
      return {
        adapter: this.name,
        available: true,
        mode: 'cli',
        details: stdout.trim(),
      };
    } catch {
      return {
        adapter: this.name,
        available: true,
        mode: 'heuristic-fallback',
        details: `Binary '${this.config.binaryPath}' unavailable; falling back deterministically`,
      };
    }
  }

  /**
   * Dispatches a QA task to Claude Code in non-interactive `--print` mode, or synthesizes a
   * deterministic fallback artifact if live CLI execution is disabled or fails.
   * @param task Delegated external-agent task specification.
   * @returns Invocation result with output text and optional compiled DSL plan.
   */
  public async invoke(task: ExternalAgentTask): Promise<ExternalAgentResult> {
    const start = Date.now();
    if (this.config.enableLiveCli) {
      try {
        // `--print` forces single-shot non-interactive output; `--allowedTools` pins the
        // subprocess to the configured read-only tool allowlist to protect the target repo.
        const args = [
          '--print',
          '--output-format',
          'text',
          '--allowedTools',
          this.config.allowedTools.join(','),
          task.prompt,
        ];
        // Cap stdout buffer at 4 MiB to avoid runaway memory use from verbose model transcripts.
        const { stdout } = await execFileAsync(this.config.binaryPath, args, {
          cwd: task.workingDirectory ?? process.cwd(),
          timeout: task.timeoutMs ?? this.config.defaultTimeoutMs,
          maxBuffer: 4 * 1024 * 1024,
        });
        return {
          adapter: this.name,
          taskId: task.taskId,
          status: 'COMPLETED',
          mode: 'cli',
          outputText: stdout.trim(),
          // Clamp duration to >= 1ms so downstream metrics never divide by zero or log 0ms runs.
          durationMs: Math.max(1, Date.now() - start),
        };
      } catch {
        // Non-zero exit, missing binary, or timeout intentionally degrades to deterministic
        // fallback so pipeline orchestration stays resilient in air-gapped CI environments.
      }
    }

    if (task.kind === 'generate-dsl') {
      // Sanitize taskId to match Unified Test DSL identifier grammar before schema parsing.
      const dsl = parseTestDsl({
        id: `claude-dsl-${task.taskId.replace(/[^a-zA-Z0-9_-]/g, '-')}`,
        name: `Claude Code Proposed Case: ${task.prompt.slice(0, 60)}`,
        strategy: 'WORKFLOW_JOURNEY',
        priority: 'P1',
        requirements: ['REQ-EXT-CLAUDE'],
        rules: ['RULE-EXT-CONTRACT'],
        steps: [
          {
            id: 'probe_health',
            action: 'api.get',
            params: { url: '${env.apiBaseUrl}/health' },
            saveAs: 'healthRes',
          },
        ],
        assertions: [
          {
            id: 'assert_ok',
            type: 'equals',
            layer: 'API',
            priority: 'P1',
            target: '${healthRes.status}',
            expected: 200,
          },
        ],
      });
      // Disable strict binding validation because `${env.apiBaseUrl}` resolves lazily at runner time.
      const compiledPlan = compileTestDsl(dsl, { strictBindings: false });
      return {
        adapter: this.name,
        taskId: task.taskId,
        status: 'FALLBACK',
        mode: 'heuristic-fallback',
        outputText: serializeTestDslToYaml(dsl),
        generatedDsl: dsl,
        compiledPlan,
        durationMs: Math.max(1, Date.now() - start),
      };
    }

    // Non-DSL tasks return a deterministic read-only diagnostic summary without touching disk.
    return {
      adapter: this.name,
      taskId: task.taskId,
      status: 'FALLBACK',
      mode: 'heuristic-fallback',
      outputText: `[claude-code adapter] Analyzed read-only task (${task.kind}): ${task.prompt.slice(0, 160)}`,
      artifacts: { readOnlyEnforced: task.readOnly !== false, contextFiles: task.contextFiles ?? [] },
      durationMs: Math.max(1, Date.now() - start),
    };
  }
}

/**
 * Factory helper constructing a configured {@link ClaudeCodeAdapter}.
 * @param config Optional partial adapter configuration.
 * @returns Initialized Claude Code adapter instance.
 */
export function createClaudeCodeAdapter(
  config?: Partial<ClaudeCodeConfig>
): ClaudeCodeAdapter {
  return new ClaudeCodeAdapter(config);
}
