import {
  AqaPipelineOrchestrator,
  type RunDeepExplorationOptions,
  type RunTestSuiteOptions,
} from './orchestrator';
import type { WorkflowBudgetConfig } from './temporal';

/**
 * Activity contract bound into Temporal workers or invoked directly by the
 * in-process durable workflow engine. Each method maps 1:1 onto an idempotent
 * stage of `AqaPipelineOrchestrator`.
 */
export interface AqaActivities {
  initProjectFromProfileActivity(profileYamlPath: string): Promise<Record<string, unknown>>;
  runFullAnalysisActivity(
    projectId: string,
    options?: { repoPath?: string; gitBaseRef?: string }
  ): Promise<Record<string, unknown>>;
  runTestSuiteActivity(
    projectId: string,
    options?: RunTestSuiteOptions
  ): Promise<Record<string, unknown>>;
  runDeepExplorationActivity(
    projectId: string,
    options?: RunDeepExplorationOptions
  ): Promise<Record<string, unknown>>;
  runMutationSelfEvalActivity(
    projectId: string,
    options?: { testRunId?: string; targetScope?: string }
  ): Promise<Record<string, unknown>>;
  runReleaseCheckActivity(
    projectId: string,
    testRunId?: string
  ): Promise<Record<string, unknown>>;
  runNaturalLanguageTaskActivity(
    projectId: string,
    prompt: string,
    options?: { budget?: WorkflowBudgetConfig; testRunId?: string }
  ): Promise<Record<string, unknown>>;
}

/**
 * Temporal-compatible Activity bindings backed by `AqaPipelineOrchestrator`.
 *
 * Every activity delegates to an idempotent, checkpointed orchestrator stage so
 * Temporal retries can safely resume failed executions without duplicating
 * database rows or corrupting release verdicts.
 */
export function createAqaActivities(
  orchestrator: AqaPipelineOrchestrator = new AqaPipelineOrchestrator()
): AqaActivities {
  return {
    /** Activity 1: Onboard/upsert TargetProfile YAML into Project/Repo/Environment tables. */
    async initProjectFromProfileActivity(profileYamlPath: string) {
      return (await orchestrator.initProjectFromProfile(
        profileYamlPath
      )) as unknown as Record<string, unknown>;
    },
    /** Activity 2: Run Engine ① static/semantic intelligence + Engine ② 7 business models. */
    async runFullAnalysisActivity(
      projectId: string,
      options?: { repoPath?: string; gitBaseRef?: string }
    ) {
      return (await orchestrator.runFullAnalysis(
        projectId,
        options
      )) as unknown as Record<string, unknown>;
    },
    /** Activity 3: Generate/select frozen Test DSL cases, run runners, and verify via 8-layer Oracle. */
    async runTestSuiteActivity(projectId: string, options?: RunTestSuiteOptions) {
      return (await orchestrator.runTestSuite(
        projectId,
        options
      )) as unknown as Record<string, unknown>;
    },
    /** Activity 4: Execute multi-persona stateful browser exploration with coverage feedback. */
    async runDeepExplorationActivity(
      projectId: string,
      options?: RunDeepExplorationOptions
    ) {
      return (await orchestrator.runDeepExploration(
        projectId,
        options
      )) as unknown as Record<string, unknown>;
    },
    /** Activity 5: Run business-semantic mutation self-eval to detect weak assertions. */
    async runMutationSelfEvalActivity(
      projectId: string,
      options?: { testRunId?: string; targetScope?: string }
    ) {
      return (await orchestrator.runMutationSelfEval(
        projectId,
        options
      )) as unknown as Record<string, unknown>;
    },
    /** Activity 6: Evaluate formal release readiness verdict (`ALLOW` | `WARN` | `BLOCK`). */
    async runReleaseCheckActivity(projectId: string, testRunId?: string) {
      return (await orchestrator.runReleaseCheck(
        projectId,
        testRunId
      )) as unknown as Record<string, unknown>;
    },
    /** Activity 7: Decompose natural-language QA prompt via QA Supervisor and run stages. */
    async runNaturalLanguageTaskActivity(
      projectId: string,
      prompt: string,
      options?: { budget?: WorkflowBudgetConfig; testRunId?: string }
    ) {
      return (await orchestrator.runNaturalLanguageTask(
        projectId,
        prompt,
        options
      )) as unknown as Record<string, unknown>;
    },
  };
}
