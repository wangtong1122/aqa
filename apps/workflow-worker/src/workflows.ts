import { createAqaActivities, type AqaActivities } from './activities';
import type { RunDeepExplorationOptions, RunTestSuiteOptions } from './orchestrator';
import {
  AQA_WORKFLOW_TASK_QUEUE,
  DEFAULT_TEMPORAL_RETRY_POLICY,
  TEMPORAL_WORKFLOW_NAMES,
  type WorkflowBudgetConfig,
} from './temporal';

/**
 * Declarative Temporal worker registration manifest exposing the task queue,
 * workflow entry names, and default non-retryable security error policy.
 */
export interface TemporalWorkflowManifest {
  taskQueue: string;
  workflows: typeof TEMPORAL_WORKFLOW_NAMES;
  retryPolicy: typeof DEFAULT_TEMPORAL_RETRY_POLICY;
}

/** Singleton Temporal manifest exported for worker bootstrap and introspection. */
export const AQA_TEMPORAL_MANIFEST: TemporalWorkflowManifest = {
  taskQueue: AQA_WORKFLOW_TASK_QUEUE,
  workflows: TEMPORAL_WORKFLOW_NAMES,
  retryPolicy: DEFAULT_TEMPORAL_RETRY_POLICY,
};

/**
 * Workflow 1: Onboards or updates a target project from a `TargetProfile` YAML file.
 * Delegates strictly through `activities` so Temporal replay stays deterministic.
 */
export async function aqaInitProjectWorkflow(
  profileYamlPath: string,
  activities: AqaActivities = createAqaActivities()
): Promise<Record<string, unknown>> {
  return activities.initProjectFromProfileActivity(profileYamlPath);
}

/**
 * Workflow 2: Executes full static/semantic project analysis (Engine ① + ② + Risk + Coverage).
 */
export async function aqaFullAnalysisWorkflow(
  projectId: string,
  options?: { repoPath?: string; gitBaseRef?: string },
  activities: AqaActivities = createAqaActivities()
): Promise<Record<string, unknown>> {
  return activities.runFullAnalysisActivity(projectId, options);
}

/**
 * Workflow 3: Generates, compiles, executes, and verifies frozen Unified Test DSL suites.
 */
export async function aqaTestSuiteWorkflow(
  projectId: string,
  options?: RunTestSuiteOptions,
  activities: AqaActivities = createAqaActivities()
): Promise<Record<string, unknown>> {
  return activities.runTestSuiteActivity(projectId, options);
}

/**
 * Workflow 4: Runs multi-persona stateful autonomous exploration with coverage feedback.
 */
export async function aqaDeepExplorationWorkflow(
  projectId: string,
  options?: RunDeepExplorationOptions,
  activities: AqaActivities = createAqaActivities()
): Promise<Record<string, unknown>> {
  return activities.runDeepExplorationActivity(projectId, options);
}

/**
 * Workflow 5: Evaluates business-semantic mutation kill score and surfaces blind spots.
 */
export async function aqaMutationSelfEvalWorkflow(
  projectId: string,
  options?: { testRunId?: string; targetScope?: string },
  activities: AqaActivities = createAqaActivities()
): Promise<Record<string, unknown>> {
  return activities.runMutationSelfEvalActivity(projectId, options);
}

/**
 * Workflow 6: Computes and persists a formal Release Readiness Gate decision.
 */
export async function aqaReleaseCheckWorkflow(
  projectId: string,
  testRunId?: string,
  activities: AqaActivities = createAqaActivities()
): Promise<Record<string, unknown>> {
  return activities.runReleaseCheckActivity(projectId, testRunId);
}

/**
 * Workflow 7: Interprets a natural-language QA request via QA Supervisor and
 * executes the resulting multi-stage pipeline end-to-end.
 */
export async function aqaNaturalLanguageTaskWorkflow(
  projectId: string,
  prompt: string,
  options?: { budget?: WorkflowBudgetConfig; testRunId?: string },
  activities: AqaActivities = createAqaActivities()
): Promise<Record<string, unknown>> {
  return activities.runNaturalLanguageTaskActivity(projectId, prompt, options);
}
