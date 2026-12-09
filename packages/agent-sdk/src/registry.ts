/**
 * Role-keyed dispatch registry for specialist QA agents.
 * Enforces a clean 1-to-1 binding between each logical {@link AgentRole} and its
 * concrete {@link BaseAgent} implementation, allowing runtimes to verify all 13
 * roles are mounted at boot rather than failing mid-workflow.
 */
import { AGENT_ROLES, type AgentRole } from './roles';
import type {
  AgentExecutionContext,
  AgentExecutionResult,
  BaseAgent,
} from './base-agent';

/**
 * Central registry that stores, verifies, and invokes {@link BaseAgent} instances
 * by their canonical {@link AgentRole}.
 */
export class AgentRegistry {
  private readonly agents = new Map<AgentRole, BaseAgent>();

  /**
   * Registers (or replaces) a concrete agent under its declared `agent.role`.
   * Returns `this` to support fluent composition-root registration chains.
   * @param agent Specialist agent instance to bind.
   * @returns This registry instance for method chaining.
   */
  public register(agent: BaseAgent): this {
    this.agents.set(agent.role, agent);
    return this;
  }

  /**
   * Looks up the registered agent for `role`, returning `undefined` if unmounted.
   * @param role Logical agent role identifier.
   * @returns Registered {@link BaseAgent} or `undefined`.
   */
  public get(role: AgentRole): BaseAgent | undefined {
    return this.agents.get(role);
  }

  /**
   * Resolves a registered agent or throws immediately if the role is missing.
   * Used by {@link invoke} so misconfigured runtimes fail with a clear diagnostic
   * naming the missing role.
   * @param role Logical agent role identifier.
   * @returns Registered {@link BaseAgent}.
   * @throws {Error} When `role` has not been registered.
   */
  public require(role: AgentRole): BaseAgent {
    const agent = this.agents.get(role);
    if (!agent) {
      throw new Error(`Agent role '${role}' is not registered in AgentRegistry`);
    }
    return agent;
  }

  /**
   * Checks whether a concrete agent is mounted for `role`.
   * @param role Logical agent role identifier.
   * @returns `true` if registered; otherwise `false`.
   */
  public has(role: AgentRole): boolean {
    return this.agents.has(role);
  }

  /**
   * Returns all currently registered {@link AgentRole} keys in registration order.
   * @returns Array of mounted role identifiers.
   */
  public listRoles(): AgentRole[] {
    return Array.from(this.agents.keys());
  }

  /**
   * Returns all registered {@link BaseAgent} instances in registration order.
   * @returns Snapshot array of mounted agents.
   */
  public listAgents(): BaseAgent[] {
    return Array.from(this.agents.values());
  }

  /**
   * Compares mounted keys against the canonical 13-role {@link AGENT_ROLES} list
   * to identify any missing specialist implementations.
   * @returns Array of unregistered {@link AgentRole} identifiers (empty when complete).
   */
  public getMissingRoles(): AgentRole[] {
    return AGENT_ROLES.filter((role) => !this.agents.has(role));
  }

  /**
   * Boot-time completeness invariant guaranteeing all 13 logical QA roles are wired.
   * Failing fast here prevents a supervisor plan from discovering an unmounted
   * specialist (e.g., `test-verifier` or `evolution-agent`) mid-pipeline.
   * @throws {Error} Listing the count and names of any missing roles.
   */
  public assertAllRolesRegistered(): void {
    const missing = this.getMissingRoles();
    if (missing.length > 0) {
      throw new Error(
        `AgentRegistry is missing ${missing.length} logical roles: ${missing.join(', ')}`
      );
    }
  }

  /**
   * Dispatches an input payload to the agent bound to `role` through its standardized
   * {@link BaseAgent.execute} lifecycle (validation, permissions, tracing, budgets).
   * @typeParam TInput Expected input type accepted by the target agent.
   * @typeParam TOutput Expected output type produced on success.
   * @param role Logical role to invoke.
   * @param input Raw input payload validated by the agent's `inputSchema`.
   * @param ctx Active execution context for this invocation.
   * @returns Standardized {@link AgentExecutionResult} envelope.
   * @throws {Error} If `role` is not registered in this registry.
   */
  public async invoke<TInput = unknown, TOutput = unknown>(
    role: AgentRole,
    input: TInput,
    ctx: AgentExecutionContext
  ): Promise<AgentExecutionResult<TOutput>> {
    const agent = this.require(role);
    return (await agent.execute(input, ctx)) as AgentExecutionResult<TOutput>;
  }
}
