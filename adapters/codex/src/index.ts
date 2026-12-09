/**
 * @module @aqa/adapter-codex
 * External-agent bridge wrapping the OpenAI Codex CLI (`codex exec`) for AQA workflows.
 *
 * Architectural invariants:
 * - Hard read-only sandbox redline: even if a caller passes `sandboxMode: 'workspace-write'`,
 *   this adapter unconditionally clamps the Codex CLI `--sandbox` flag to `'read-only'` so
 *   external agents can never edit target repositories or tamper with frozen expectations.
 * - Safe offline default: `enableLiveCli` defaults to `false`, guaranteeing reproducible
 *   heuristic-fallback responses in air-gapped CI runs.
 */
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { compileTestDsl, type CompiledExecutionPlan } from '@aqa/dsl-compiler';
import { parseTestDsl, serializeTestDslToYaml, type TestDslDocument } from '@aqa/test-dsl';
import { z } from 'zod';

// Promisified execFile avoids spawning an intermediate shell, eliminating prompt-injection risks.
const execFileAsync = promisify(execFile);

/** Canonical workspace package identifier for the Codex external-agent adapter. */
export const PACKAGE_NAME = '@aqa/adapter-codex' as const;

/**
 * Input task specification forwarded to {@link CodexAdapter.invoke}.
 */
export interface CodexTask {
  /** Correlation identifier used in fallback outputs and generated DSL IDs. */
  taskId: string;
  /** Semantic task category guiding fallback synthesis vs analysis summaries. */
  kind: 'generate-dsl' | 'analyze-defect' | 'audit-diff' | 'custom';
  /** Natural-language prompt passed to `codex exec`. */
  prompt: string;
  /** Optional working directory for inspecting the target repository. */
  workingDirectory?: string;
  /** Requested sandbox mode; always downgraded to `'read-only'` to enforce AQA redlines. */
  sandboxMode?: 'read-only' | 'workspace-write';
  /** Per-invocation subprocess timeout override in milliseconds. */
  timeoutMs?: number;
}

/**
 * Normalized output envelope returned by {@link CodexAdapter.invoke}.
 */
export interface CodexResult {
  /** Adapter identifier (`'codex'`). */
  adapter: string;
  /** Echoed task identifier from {@link CodexTask}. */
  taskId: string;
  /** Execution status (`COMPLETED` for live CLI, `FALLBACK` for offline synthesis). */
  status: 'COMPLETED' | 'FALLBACK' | 'FAILED';
  /** Indicates whether output originated from the live CLI or deterministic fallback. */
  mode: 'cli' | 'heuristic-fallback';
  /** Trimmed CLI stdout, serialized YAML DSL, or deterministic diagnostic summary. */
  outputText: string;
  /** Parsed Unified Test DSL document populated on `generate-dsl` fallback. */
  generatedDsl?: TestDslDocument;
  /** Pre-compiled execution plan (with frozen SHA-256 hash) for `generatedDsl`. */
  compiledPlan?: CompiledExecutionPlan;
  /** Elapsed wall-clock duration in milliseconds (clamped to >= 1ms). */
  durationMs: number;
  /** Optional error detail on unrecovered failures. */
  error?: string;
}

/**
 * External-agent adapter contract tailored to {@link CodexTask} and {@link CodexResult}.
 */
export interface ExternalAgentAdapter {
  /** Unique adapter registry key. */
  readonly name: string;
  /** Adapter category discriminator for external AI agents. */
  readonly kind: 'external-agent';
  /** Checks binary reachability and reports active execution mode. */
  healthCheck(): Promise<{ adapter: string; available: boolean; mode: string; details?: string }>;
  /** Executes a sandboxed Codex task or produces a deterministic fallback output. */
  invoke(task: CodexTask): Promise<CodexResult>;
}

/**
 * Zod schema validating {@link CodexAdapter} options with deterministic offline defaults.
 */
export const CodexConfigSchema = z.object({
  binaryPath: z.string().default('codex'),
  enableLiveCli: z.boolean().default(false),
  defaultTimeoutMs: z.number().int().positive().default(60_000),
});
/** Validated runtime configuration for {@link CodexAdapter}. */
export type CodexConfig = z.infer<typeof CodexConfigSchema>;

/**
 * External-agent adapter integrating the Codex CLI under strict read-only sandboxing.
 * Falls back deterministically to schema-valid contract DSL or read-only analysis when
 * live CLI execution is disabled or the binary is unavailable.
 */
export class CodexAdapter implements ExternalAgentAdapter {
  public readonly name = 'codex';
  public readonly kind = 'external-agent' as const;
  private readonly config: CodexConfig;

  /**
   * Constructs a Codex adapter with Zod-validated configuration defaults.
   * @param config Partial configuration overrides.
   */
  constructor(config: Partial<CodexConfig> = {}) {
    this.config = CodexConfigSchema.parse(config);
  }

  /**
   * Probes whether the configured `codex` binary responds to `--version` when live mode is on.
   * Always returns `available: true` because deterministic fallback guarantees availability.
   * @returns Health summary with resolved execution mode (`cli` or `heuristic-fallback`).
   */
  public async healthCheck() {
    if (!this.config.enableLiveCli) {
      return {
        adapter: this.name,
        available: true,
        mode: 'heuristic-fallback',
        details: 'Sandboxed deterministic fallback active (enableLiveCli=false)',
      };
    }
    try {
      // Bound version probe to 5s so degraded local toolchains do not block health checks.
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
        details: `Codex CLI '${this.config.binaryPath}' not installed; using deterministic fallback`,
      };
    }
  }

  /**
   * Executes a Codex task inside an enforced `read-only` sandbox or falls back to
   * deterministic contract DSL compilation / diagnostic output.
   * @param task External-agent task payload.
   * @returns Normalized execution result with duration telemetry.
   */
  public async invoke(task: CodexTask): Promise<CodexResult> {
    const start = Date.now();
    // Hard AQA safety redline: intentionally override even explicit 'workspace-write'
    // requests to 'read-only' so external agents can never modify SUT code or test fixtures.
    const sandbox = task.sandboxMode === 'workspace-write' ? 'read-only' : 'read-only';

    if (this.config.enableLiveCli) {
      try {
        // Bound stdout to 4 MiB and pass prompt as a discrete argv entry via execFile.
        const { stdout } = await execFileAsync(
          this.config.binaryPath,
          ['exec', '--sandbox', sandbox, task.prompt],
          {
            cwd: task.workingDirectory ?? process.cwd(),
            timeout: task.timeoutMs ?? this.config.defaultTimeoutMs,
            maxBuffer: 4 * 1024 * 1024,
          }
        );
        return {
          adapter: this.name,
          taskId: task.taskId,
          status: 'COMPLETED',
          mode: 'cli',
          outputText: stdout.trim(),
          durationMs: Math.max(1, Date.now() - start),
        };
      } catch {
        // Any CLI error degrades gracefully to deterministic fallback for offline resilience.
      }
    }

    if (task.kind === 'generate-dsl') {
      // Normalize taskId characters to satisfy Unified Test DSL identifier constraints.
      const dsl = parseTestDsl({
        id: `codex-dsl-${task.taskId.replace(/[^a-zA-Z0-9_-]/g, '-')}`,
        name: `Codex Synthesized Verification: ${task.prompt.slice(0, 60)}`,
        strategy: 'CONTRACT_SCHEMA',
        priority: 'P1',
        requirements: ['REQ-EXT-CODEX'],
        rules: ['RULE-CONTRACT-SCHEMA'],
        steps: [
          {
            id: 'codex_api_probe',
            action: 'api.get',
            params: { url: '${env.apiBaseUrl}/api/v1/health' },
            saveAs: 'apiRes',
          },
        ],
        assertions: [
          {
            id: 'codex_assert_200',
            type: 'equals',
            layer: 'API',
            priority: 'P1',
            target: '${apiRes.status}',
            expected: 200,
          },
        ],
      });
      // Allow deferred `${env.apiBaseUrl}` resolution by disabling strict compile-time bindings.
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

    return {
      adapter: this.name,
      taskId: task.taskId,
      status: 'FALLBACK',
      mode: 'heuristic-fallback',
      outputText: `[codex adapter (${sandbox})] Deterministic analysis for task ${task.taskId}: ${task.prompt.slice(0, 160)}`,
      durationMs: Math.max(1, Date.now() - start),
    };
  }
}

/**
 * Factory helper constructing a configured {@link CodexAdapter}.
 * @param config Optional partial adapter configuration.
 * @returns Initialized Codex adapter instance.
 */
export function createCodexAdapter(config?: Partial<CodexConfig>): CodexAdapter {
  return new CodexAdapter(config);
}
