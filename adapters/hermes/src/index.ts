/**
 * @module @aqa/adapter-hermes
 * External-agent protocol bridge implementing the versioned Hermes message envelope for AQA.
 *
 * Protocol invariants:
 * - Every invocation wraps caller instructions in a canonical {@link HermesEnvelope} carrying
 *   protocol identifier (`'hermes'`), schema `version`, `sessionId`, `taskId`, and typed `action`
 *   so downstream orchestrators can correlate multi-turn agent handoffs deterministically.
 * - Offline-first synthesis: when `action === 'synthesize-dsl'`, the bridge produces a validated
 *   Unified Test DSL document and compiled execution plan (`AI_EXPLORATORY` strategy) without
 *   requiring an active remote Hermes server.
 */
import { compileTestDsl, type CompiledExecutionPlan } from '@aqa/dsl-compiler';
import { parseTestDsl, serializeTestDslToYaml, type TestDslDocument } from '@aqa/test-dsl';
import { z } from 'zod';

/** Canonical workspace package identifier for the Hermes external-agent adapter. */
export const PACKAGE_NAME = '@aqa/adapter-hermes' as const;

/**
 * Zod schema validating Hermes bridge connection and protocol-version settings.
 */
export const HermesConfigSchema = z.object({
  endpointUrl: z.string().url().optional(),
  apiToken: z.string().optional(),
  protocolVersion: z.string().default('1.0'),
  timeoutMs: z.number().int().positive().default(30_000),
});
/** Validated runtime configuration for {@link HermesAdapter}. */
export type HermesConfig = z.infer<typeof HermesConfigSchema>;

/**
 * Versioned wire envelope exchanged between AQA and Hermes-compatible agent runtimes.
 */
export interface HermesEnvelope {
  /** Static wire-protocol discriminator (`'hermes'`). */
  protocol: 'hermes';
  /** Protocol schema version negotiated from {@link HermesConfig.protocolVersion}. */
  version: string;
  /** Session identifier correlating related multi-step dispatches and handoffs. */
  sessionId: string;
  /** Unique task identifier linking this envelope to an AQA orchestration step. */
  taskId: string;
  /** Semantic Hermes verb determining how the receiver handles `payload`. */
  action: 'dispatch' | 'synthesize-dsl' | 'investigate' | 'handoff';
  /** Action-specific structured payload (always includes `prompt` when created via `invoke`). */
  payload: Record<string, unknown>;
}

/**
 * Result returned by {@link HermesAdapter.invoke}, embedding the constructed wire envelope
 * alongside output text and optional compiled Unified Test DSL artifacts.
 */
export interface HermesInvocationResult {
  /** Adapter identifier (`'hermes'`). */
  adapter: 'hermes';
  /** Echoed task identifier for correlation. */
  taskId: string;
  /** Outcome status (`FALLBACK` when fulfilled by the local deterministic bridge). */
  status: 'COMPLETED' | 'FALLBACK' | 'FAILED';
  /** Execution transport mode (`'remote'` vs local `'heuristic-fallback'`). */
  mode: 'remote' | 'heuristic-fallback';
  /** Constructed Hermes wire envelope preserved for auditing and replay. */
  envelope: HermesEnvelope;
  /** Serialized YAML DSL or structured bridge summary text. */
  outputText: string;
  /** Parsed Unified Test DSL document populated when `action === 'synthesize-dsl'`. */
  generatedDsl?: TestDslDocument;
  /** Pre-compiled execution plan (with SHA-256 frozen expectation hash) for `generatedDsl`. */
  compiledPlan?: CompiledExecutionPlan;
  /** Elapsed execution time in milliseconds (clamped to >= 1ms). */
  durationMs: number;
}

/**
 * External-agent adapter contract tailored to Hermes envelope-based orchestration.
 */
export interface ExternalAgentAdapter {
  /** Unique adapter registry key. */
  readonly name: string;
  /** Adapter category discriminator for external AI agents. */
  readonly kind: 'external-agent';
  /** Reports whether a remote Hermes endpoint is configured or local fallback is active. */
  healthCheck(): Promise<{ adapter: string; available: boolean; mode: string; details?: string }>;
  /** Wraps the task in a {@link HermesEnvelope} and dispatches or synthesizes DSL locally. */
  invoke(task: {
    taskId: string;
    sessionId?: string;
    action: HermesEnvelope['action'];
    prompt: string;
    payload?: Record<string, unknown>;
  }): Promise<HermesInvocationResult>;
}

/**
 * Hermes protocol adapter enabling structured agent handoffs and exploratory DSL synthesis.
 */
export class HermesAdapter implements ExternalAgentAdapter {
  public readonly name = 'hermes';
  public readonly kind = 'external-agent' as const;
  private readonly config: HermesConfig;

  /**
   * Constructs a Hermes adapter with Zod-validated defaults.
   * @param config Optional partial Hermes configuration overrides.
   */
  constructor(config: Partial<HermesConfig> = {}) {
    this.config = HermesConfigSchema.parse(config);
  }

  /**
   * Reports adapter availability and transport mode (`'remote'` when `endpointUrl` is set,
   * otherwise `'heuristic-fallback'` for the local protocol bridge).
   * @returns Health snapshot indicating readiness.
   */
  public async healthCheck() {
    return {
      adapter: this.name,
      available: true,
      mode: this.config.endpointUrl ? 'remote' : 'heuristic-fallback',
      details: this.config.endpointUrl
        ? `Hermes endpoint configured at ${this.config.endpointUrl}`
        : 'Hermes protocol local bridge ready (no remote endpoint configured)',
    };
  }

  /**
   * Builds a version-stamped {@link HermesEnvelope} ready for logging, signing, or transport.
   * Centralizing envelope assembly guarantees consistent protocol metadata across actions.
   * @param taskId Correlation identifier for the unit of work.
   * @param sessionId Session identifier grouping related dispatches.
   * @param action Typed Hermes verb.
   * @param payload Structured action arguments.
   * @returns Canonical Hermes protocol envelope.
   */
  public createEnvelope(
    taskId: string,
    sessionId: string,
    action: HermesEnvelope['action'],
    payload: Record<string, unknown>
  ): HermesEnvelope {
    return {
      protocol: 'hermes',
      version: this.config.protocolVersion,
      sessionId,
      taskId,
      action,
      payload,
    };
  }

  /**
   * Packages an AQA task into a {@link HermesEnvelope} and executes deterministic local
   * routing or exploratory Unified Test DSL synthesis.
   * @param task Hermes task descriptor containing action verb, prompt, and optional payload.
   * @returns Invocation result containing the wire envelope and synthesized artifacts.
   */
  public async invoke(task: {
    taskId: string;
    sessionId?: string;
    action: HermesEnvelope['action'];
    prompt: string;
    payload?: Record<string, unknown>;
  }): Promise<HermesInvocationResult> {
    const start = Date.now();
    // Derive a deterministic sessionId from taskId when omitted so traces remain correlatable.
    // Spread caller payload after `prompt` so explicit payload fields can augment context cleanly.
    const envelope = this.createEnvelope(
      task.taskId,
      task.sessionId ?? `hermes-session-${task.taskId}`,
      task.action,
      { prompt: task.prompt, ...(task.payload ?? {}) }
    );

    if (task.action === 'synthesize-dsl') {
      // Sanitize taskId to conform to Unified Test DSL ID rules before schema validation.
      const dsl = parseTestDsl({
        id: `hermes-dsl-${task.taskId.replace(/[^a-zA-Z0-9_-]/g, '-')}`,
        name: `Hermes Scenario: ${task.prompt.slice(0, 60)}`,
        strategy: 'AI_EXPLORATORY',
        priority: 'P1',
        requirements: ['REQ-EXT-HERMES'],
        rules: ['RULE-HERMES-FLOW'],
        steps: [
          {
            id: 'hermes_probe',
            action: 'api.get',
            params: { url: '${env.apiBaseUrl}/health' },
            saveAs: 'probe',
          },
        ],
        assertions: [
          {
            id: 'hermes_assert_ok',
            type: 'equals',
            layer: 'API',
            priority: 'P1',
            target: '${probe.status}',
            expected: 200,
          },
        ],
      });
      // Disable strict bindings so `${env.apiBaseUrl}` resolves against the target profile at runtime.
      const compiledPlan = compileTestDsl(dsl, { strictBindings: false });
      return {
        adapter: 'hermes',
        taskId: task.taskId,
        status: 'FALLBACK',
        mode: 'heuristic-fallback',
        envelope,
        outputText: serializeTestDslToYaml(dsl),
        generatedDsl: dsl,
        compiledPlan,
        // Clamp elapsed time to >= 1ms to keep duration telemetry strictly positive.
        durationMs: Math.max(1, Date.now() - start),
      };
    }

    // Non-synthesis verbs (`dispatch`, `investigate`, `handoff`) emit a deterministic local trace.
    return {
      adapter: 'hermes',
      taskId: task.taskId,
      status: 'FALLBACK',
      mode: 'heuristic-fallback',
      envelope,
      outputText: `[hermes v${this.config.protocolVersion}] Routed action '${task.action}' for task '${task.taskId}': ${task.prompt.slice(0, 140)}`,
      durationMs: Math.max(1, Date.now() - start),
    };
  }
}

/**
 * Factory helper constructing a configured {@link HermesAdapter}.
 * @param config Optional partial Hermes configuration.
 * @returns Initialized Hermes adapter instance.
 */
export function createHermesAdapter(config?: Partial<HermesConfig>): HermesAdapter {
  return new HermesAdapter(config);
}
