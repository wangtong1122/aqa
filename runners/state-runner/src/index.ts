/**
 * @module @aqa/state-runner
 *
 * Model-based state machine verification runner powered by `fast-check`.
 *
 * Generates randomized sequences of lifecycle events, compares the expected
 * finite-state transition matrix against an optional live or mocked SUT
 * (`applyTransition`), verifies that forbidden transitions (e.g., `ARCHIVED ->
 * DRAFT`) are strictly rejected, checks all post-transition invariants after
 * every step, and shrinks violating event sequences to the shortest failing
 * reproducer.
 */
import fc from 'fast-check';
import type { CompiledStep } from '@aqa/dsl-compiler';
import {
  interpolateTemplate,
  matchActionPattern,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';

/**
 * Single directed transition edge in a business entity lifecycle state machine.
 */
export interface StateTransitionSpec {
  /** Triggering domain event or action name (e.g. `submit`, `approve`, `reopen`). */
  event: string;
  /** Source lifecycle state. */
  from: string;
  /** Expected destination lifecycle state. */
  to: string;
  /** When `true`, any SUT accepting this edge triggers an immediate model failure. */
  forbidden?: boolean;
  /** Optional runtime precondition predicate evaluated before applying the edge. */
  guard?: (model: StateMachineRuntimeModel) => boolean;
  /** Optional model state mutation applied after a valid transition succeeds. */
  effect?: (model: StateMachineRuntimeModel) => void;
}

/**
 * Post-transition invariant verified after EVERY valid state change.
 */
export interface StateInvariantSpec {
  /** Human-readable invariant name reported on violation. */
  name: string;
  /** Predicate returning `true` iff the model remains consistent. */
  check: (model: StateMachineRuntimeModel) => boolean;
}

/**
 * Mutable model state tracked throughout a single `fast-check` event sequence.
 */
export interface StateMachineRuntimeModel {
  /** Active lifecycle state name. */
  currentState: string;
  /** Chronological history of visited states starting from `initialState`. */
  history: string[];
  /** Arbitrary auxiliary domain attributes updated by transition `effect`s. */
  data: Record<string, unknown>;
}

/**
 * Declarative finite-state machine specification verified by `StateRunner`.
 */
export interface StateMachineDefinition {
  name: string;
  initialState: string;
  states: string[];
  transitions: StateTransitionSpec[];
  invariants?: StateInvariantSpec[];
  initialData?: Record<string, unknown>;
}

/**
 * Aggregated result of running `fast-check` model-based state verification.
 */
export interface StateRunOutcome {
  /** `true` when all randomized event sequences honored transitions & invariants. */
  passed: boolean;
  /** Number of `fast-check` sequences executed. */
  runsExecuted: number;
  /** Total valid transitions applied across all runs. */
  transitionsExecuted: number;
  /** Distinct states reached during verification (for state coverage reporting). */
  visitedStates: string[];
  /** Distinct `from->to:event` edges traversed during verification. */
  visitedTransitions: string[];
  /** Number of shrinking steps performed by `fast-check` on failure. */
  numShrinks: number;
  /** Minimized failing event sequence when `passed === false`. */
  failingSequence?: string[];
  /** Specific guard, forbidden-edge, or invariant violation message. */
  violation?: string;
}

/**
 * Runner adapter executing `state.*`, `event.transition`, and
 * `assert.stateMachine` DSL steps.
 */
export class StateRunner implements RunnerAdapter {
  /** Unique runner adapter name. */
  public readonly name = 'state-runner';
  /** Canonical runner category. */
  public readonly kind = 'state' as const;
  /** Supported DSL action patterns. */
  public readonly supportedActions = [
    'state.*',
    'event.transition',
    'assert.stateMachine',
  ] as const;

  /** Returns `true` when `action` matches a state-machine verification pattern. */
  canHandle(action: string): boolean {
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /**
   * Executes `fast-check` model-based state machine sequences, checking every
   * transition guard, undefined/forbidden edge rejection, state membership,
   * and post-transition invariant with automatic counterexample shrinking.
   */
  verifyStateMachine(
    definition: StateMachineDefinition,
    options: {
      numRuns?: number;
      maxSequenceLength?: number;
      seed?: number;
      applyTransition?: (
        event: string,
        current: StateMachineRuntimeModel
      ) => { nextState?: string; rejected?: boolean; dataPatch?: Record<string, unknown> };
    } = {}
  ): StateRunOutcome {
    const numRuns = options.numRuns ?? 30;
    const maxLen = options.maxSequenceLength ?? 15;
    const seed = options.seed ?? 42;
    const validStates = new Set(definition.states);
    const allEvents = Array.from(new Set(definition.transitions.map((t) => t.event)));

    if (allEvents.length === 0) {
      return {
        passed: true,
        runsExecuted: 0,
        transitionsExecuted: 0,
        visitedStates: [definition.initialState],
        visitedTransitions: [],
        numShrinks: 0,
      };
    }

    const visitedStates = new Set<string>([definition.initialState]);
    const visitedTransitions = new Set<string>();
    let totalTransitions = 0;
    let lastViolation: string | undefined;

    const sequenceArb = fc.array(fc.constantFrom(...allEvents), {
      minLength: 1,
      maxLength: maxLen,
    });

    const checkResult = fc.check(
      fc.property(sequenceArb, (events) => {
        const model: StateMachineRuntimeModel = {
          currentState: definition.initialState,
          history: [definition.initialState],
          data: { ...(definition.initialData ?? {}) },
        };

        for (const eventName of events) {
          const matching = definition.transitions.find(
            (t) => t.from === model.currentState && t.event === eventName
          );

          if (!matching) {
            // Undefined transition: fail immediately if the SUT silently transitions anyway
            if (options.applyTransition) {
              const sutRes = options.applyTransition(eventName, model);
              if (!sutRes.rejected && sutRes.nextState && sutRes.nextState !== model.currentState) {
                lastViolation = `Illegal transition accepted by SUT: (${model.currentState}) --[${eventName}]--> (${sutRes.nextState})`;
                return false;
              }
            }
            continue;
          }

          if (matching.forbidden) {
            // Explicitly forbidden edge: SUT MUST reject it
            if (options.applyTransition) {
              const sutRes = options.applyTransition(eventName, model);
              if (!sutRes.rejected) {
                lastViolation = `Forbidden transition (${matching.from} -> ${matching.to} via ${eventName}) was NOT rejected`;
                return false;
              }
            }
            continue;
          }

          if (matching.guard && !matching.guard(model)) {
            continue;
          }

          let nextState = matching.to;
          if (options.applyTransition) {
            const sutRes = options.applyTransition(eventName, model);
            if (sutRes.rejected) {
              lastViolation = `Valid transition (${matching.from} --[${eventName}]--> ${matching.to}) was unexpectedly rejected`;
              return false;
            }
            if (sutRes.nextState) {
              nextState = sutRes.nextState;
            }
            if (sutRes.dataPatch) {
              Object.assign(model.data, sutRes.dataPatch);
            }
          }

          if (!validStates.has(nextState)) {
            lastViolation = `Transition (${matching.from} --[${eventName}]--> ${nextState}) landed in undeclared state '${nextState}'`;
            return false;
          }

          if (nextState !== matching.to) {
            lastViolation = `Transition (${matching.from} --[${eventName}]--> expected '${matching.to}', got '${nextState}')`;
            return false;
          }

          model.currentState = nextState;
          model.history.push(nextState);
          if (matching.effect) {
            matching.effect(model);
          }

          visitedStates.add(nextState);
          visitedTransitions.add(`${matching.from}->${matching.to}:${eventName}`);
          totalTransitions += 1;

          // Verify ALL declared invariants after every single transition
          for (const inv of definition.invariants ?? []) {
            if (!inv.check(model)) {
              lastViolation = `Invariant '${inv.name}' violated in state '${model.currentState}' after event '${eventName}'`;
              return false;
            }
          }
        }

        return true;
      }),
      { numRuns, seed }
    );

    if (checkResult.failed) {
      const errMsg =
        checkResult.errorInstance instanceof Error
          ? checkResult.errorInstance.message
          : checkResult.errorInstance !== undefined &&
              checkResult.errorInstance !== null
            ? String(checkResult.errorInstance)
            : undefined;
      return {
        passed: false,
        runsExecuted: checkResult.numRuns,
        transitionsExecuted: totalTransitions,
        visitedStates: Array.from(visitedStates),
        visitedTransitions: Array.from(visitedTransitions),
        numShrinks: checkResult.numShrinks,
        failingSequence: checkResult.counterexample?.[0],
        violation: lastViolation ?? errMsg,
      };
    }

    return {
      passed: true,
      runsExecuted: checkResult.numRuns,
      transitionsExecuted: totalTransitions,
      visitedStates: Array.from(visitedStates),
      visitedTransitions: Array.from(visitedTransitions),
      numShrinks: checkResult.numShrinks,
    };
  }

  /**
   * Executes a compiled state-machine step, writing the full `StateRunOutcome`
   * (including `passed`, `visitedStates`, `visitedTransitions`, and any
   * `failingSequence`) to `context.variables[step.saveAs]`.
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);

    try {
      const states = Array.isArray(params.states)
        ? (params.states as string[])
        : ['INIT', 'ACTIVE', 'COMPLETED'];
      const initialState = String(params.initialState ?? states[0] ?? 'INIT');
      const rawTransitions = Array.isArray(params.transitions)
        ? (params.transitions as Array<{
            event?: string;
            from: string;
            to: string;
            forbidden?: boolean;
          }>)
        : [];

      const transitions: StateTransitionSpec[] = rawTransitions.map((t, idx) => ({
        event: t.event ?? `transition_${idx}`,
        from: t.from,
        to: t.to,
        forbidden: t.forbidden,
      }));

      const outcome = this.verifyStateMachine(
        {
          name: String(params.name ?? step.id),
          initialState,
          states,
          transitions,
          initialData:
            typeof params.initialData === 'object' && params.initialData !== null
              ? (params.initialData as Record<string, unknown>)
              : undefined,
        },
        {
          numRuns: typeof params.numRuns === 'number' ? params.numRuns : 25,
          maxSequenceLength:
            typeof params.maxSequenceLength === 'number'
              ? params.maxSequenceLength
              : 12,
          seed: typeof params.seed === 'number' ? params.seed : 42,
        }
      );

      if (step.saveAs) {
        context.setVar(step.saveAs, outcome);
      }

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: outcome.passed ? 'PASSED' : 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output: outcome,
        error: outcome.passed
          ? undefined
          : {
              message: outcome.violation ?? 'State machine invariant violation',
              code: 'STATE_MACHINE_VIOLATION',
              details: {
                failingSequence: outcome.failingSequence,
                numShrinks: outcome.numShrinks,
              },
            },
      };
    } catch (err) {
      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        error: {
          message: err instanceof Error ? err.message : String(err),
          code: 'STATE_RUNNER_ERROR',
        },
      };
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/state-runner' as const;
