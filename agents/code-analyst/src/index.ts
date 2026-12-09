/**
 * @module @aqa/agent-code-analyst
 * Code Analyst specialist agent (`code-analyst`) performing read-only multi-language static
 * analysis and git diff impact-radius discovery over a target repository.
 *
 * Read/write permission boundaries (`ROLE_POLICIES['code-analyst']`):
 * - Allowed: `ANALYZE_SOURCE` exclusively — reads target source trees, schemas, and git history,
 *   writing only into AQA's own Knowledge Graph database.
 * - Forbidden: `MUTATE_FROZEN_EXPECTATIONS`, `EXECUTE_TESTS`, `MODIFY_TARGET_CODE`,
 *   `RUN_DESTRUCTIVE_DB` — guarantees zero writes to the target repository or SUT database.
 * - Model tier: `ECONOMICAL` (`independentExecution: false`).
 */
import { BaseAgent, type AgentExecutionContext } from '@aqa/agent-sdk';
import { ProjectIntelligenceEngine } from '@aqa/engine-intelligence';
import { KnowledgeGraphService } from '@aqa/knowledge-graph';
import { z } from 'zod';

/** Canonical workspace package identifier for the Code Analyst agent. */
export const PACKAGE_NAME = '@aqa/agent-code-analyst' as const;

/**
 * Zod input contract configuring either a fast `diffOnly` git impact check or a full
 * multi-language repository intelligence scan.
 */
export const CodeAnalystInputSchema = z.object({
  projectId: z.string().min(1),
  repoPath: z.string().min(1),
  versionId: z.string().optional(),
  excludePaths: z.array(z.string()).optional(),
  docPaths: z.array(z.string()).optional(),
  openApiUrls: z.array(z.string()).optional(),
  gitBaseRef: z.string().optional(),
  diffOnly: z.boolean().default(false),
});

/**
 * Zod output contract reporting discovered architectural surfaces, Knowledge Graph counts,
 * and git-impacted node IDs used to scope downstream diff-targeted test generation.
 */
export const CodeAnalystOutputSchema = z.object({
  projectId: z.string(),
  filesScanned: z.number().int().nonnegative(),
  pagesDiscovered: z.number().int().nonnegative(),
  apisDiscovered: z.number().int().nonnegative(),
  tablesDiscovered: z.number().int().nonnegative(),
  nodesPersisted: z.number().int().nonnegative(),
  edgesPersisted: z.number().int().nonnegative(),
  changedFiles: z.array(z.string()),
  impactedNodeIds: z.array(z.string()),
});

/**
 * Specialist agent (`code-analyst`) that populates AQA's Knowledge Graph from repository
 * source code and computes blast-radius impact sets for PR/commit diffs.
 */
export class CodeAnalystAgent extends BaseAgent<
  typeof CodeAnalystInputSchema,
  typeof CodeAnalystOutputSchema
> {
  public readonly role = 'code-analyst' as const;
  public readonly inputSchema = CodeAnalystInputSchema;
  public readonly outputSchema = CodeAnalystOutputSchema;
  private readonly intelligenceEngine = new ProjectIntelligenceEngine();
  private readonly knowledgeGraph = new KnowledgeGraphService();

  /**
   * Executes either incremental git-diff impact analysis (`diffOnly: true`) against an
   * existing Knowledge Graph or a full multi-language static scan (`diffOnly: false`).
   * @param input Validated scan parameters including `repoPath` and optional `gitBaseRef`.
   * @param _ctx Shared agent execution context.
   * @param trace Structured trace callback emitting tool progress events.
   * @returns Discovery metrics, persisted graph totals, changed files, and impacted node IDs.
   */
  protected async run(
    input: z.infer<typeof CodeAnalystInputSchema>,
    _ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    // Enforce read-only source-analysis permission before inspecting local repository files.
    this.requirePermission('ANALYZE_SOURCE');

    if (input.diffOnly) {
      // Fast PR path: compute changed files and traverse the already-persisted Knowledge Graph
      // without paying for a full multi-language AST re-index.
      trace('TOOL', `Computing git diff impact from ${input.gitBaseRef ?? 'HEAD~1'}`);
      const diff = await this.intelligenceEngine.analyzeGitDiffImpact(
        input.projectId,
        input.repoPath,
        input.gitBaseRef
      );
      // Read existing graph totals so output telemetry remains shape-compatible with full scans.
      const graph = await this.knowledgeGraph.getGraph(input.projectId);
      return {
        projectId: input.projectId,
        filesScanned: diff.changedFiles.length,
        pagesDiscovered: diff.impact.pages.length,
        apisDiscovered: diff.impact.apis.length,
        tablesDiscovered: diff.impact.tables.length,
        nodesPersisted: graph.nodes.length,
        edgesPersisted: graph.edges.length,
        changedFiles: diff.changedFiles,
        impactedNodeIds: diff.impact.impactedNodeIds,
      };
    }

    // Full analysis path: scan ASTs, routes, DB schemas, docs, and OpenAPI specs into the graph.
    trace('TOOL', `Running full multi-language static analysis on ${input.repoPath}`);
    const summary = await this.intelligenceEngine.analyzeProject({
      projectId: input.projectId,
      versionId: input.versionId,
      repoPath: input.repoPath,
      excludePaths: input.excludePaths,
      docPaths: input.docPaths,
      openApiUrls: input.openApiUrls,
      gitBaseRef: input.gitBaseRef,
    });

    // Skip impact traversal when the repo has no detected diff against `gitBaseRef`.
    let impactedNodeIds: string[] = [];
    if (summary.gitChangedFiles.length > 0) {
      const impact = await this.knowledgeGraph.findImpactRadius(
        input.projectId,
        summary.gitChangedFiles
      );
      impactedNodeIds = impact.impactedNodeIds;
    }

    return {
      projectId: input.projectId,
      filesScanned: summary.files,
      pagesDiscovered: summary.pages,
      apisDiscovered: summary.apis,
      tablesDiscovered: summary.tables,
      nodesPersisted: summary.nodes,
      edgesPersisted: summary.edges,
      changedFiles: summary.gitChangedFiles,
      impactedNodeIds,
    };
  }
}

/**
 * Factory helper constructing a {@link CodeAnalystAgent} instance.
 * @returns Initialized Code Analyst agent.
 */
export function createCodeAnalystAgent(): CodeAnalystAgent {
  return new CodeAnalystAgent();
}
