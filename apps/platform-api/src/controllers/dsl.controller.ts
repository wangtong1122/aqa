import { Body, Controller, HttpException, HttpStatus, Post } from '@nestjs/common';
import {
  compileTestDsl,
  DslCompileError,
  type CompileOptions,
} from '@aqa/dsl-compiler';
import { createSuccessEnvelope } from '@aqa/shared-types';
import {
  DslValidationError,
  parseTestDsl,
  safeParseTestDsl,
  serializeTestDslToYaml,
} from '@aqa/test-dsl';

/**
 * Stateless Unified Test DSL v1.0 schema validation and compilation endpoints.
 * Powers the live YAML editor inside the Test Assets console module and allows
 * CI pipelines to pre-compute deterministic SHA-256 `frozenExpectationHash`
 * digests before persisting test cases.
 */
@Controller('dsl')
export class DslController {
  /**
   * Validates raw YAML or JSON Test DSL input against the Zod v1.0 schema.
   * Returns `{ valid: false, errors, issues }` inside HTTP 201 rather than
   * throwing 400 so live editors can render inline line-by-line diagnostics.
   */
  @Post('validate')
  public validate(
    @Body() body: { dsl?: unknown; dslYaml?: string; dslJson?: unknown; content?: string }
  ) {
    // Support multiple payload keys (`dsl`, `dslYaml`, `content`, `dslJson`) for CLI/UI compatibility
    const input = body?.dsl ?? body?.dslYaml ?? body?.content ?? body?.dslJson ?? body;
    const result = safeParseTestDsl(input);

    if (!result.success || !result.data) {
      const issues = result.error?.issues ?? [];
      return createSuccessEnvelope({
        valid: false,
        errors: issues.map((i) => `${i.path}: ${i.message}`),
        issues,
        message: result.error?.message ?? 'Invalid Test DSL',
      });
    }

    const parsed = result.data;
    return createSuccessEnvelope({
      valid: true,
      dsl: parsed,
      parsed,
      yaml: serializeTestDslToYaml(parsed),
      stepCount: parsed.steps.length,
      assertionCount: parsed.assertions.length,
      errors: [],
      issues: [],
    });
  }

  /**
   * Parses and compiles a Unified Test DSL document into a `CompiledExecutionPlan`
   * with a tamper-evident SHA-256 `frozenExpectationHash`, required runner list,
   * resource estimates, and static binding diagnostics.
   */
  @Post('compile')
  public compile(
    @Body()
    body: {
      dsl?: unknown;
      dslYaml?: string;
      dslJson?: unknown;
      content?: string;
      options?: CompileOptions;
    }
  ) {
    const input = body?.dsl ?? body?.dslYaml ?? body?.content ?? body?.dslJson ?? body;
    try {
      const parsed = parseTestDsl(input);
      // Default strictBindings=false during interactive authoring so profile-injected vars compile cleanly
      const plan = compileTestDsl(parsed, {
        strictBindings: body?.options?.strictBindings ?? false,
        ...body?.options,
      });
      return createSuccessEnvelope({
        compiled: true,
        plan,
        compiledPlan: plan,
        frozenExpectationHash: plan.frozenExpectationHash,
        stepCount: plan.steps.length,
        assertionCount: plan.assertions.length,
        requiredRunners: plan.requiredRunners,
        estimatedStepCount: plan.estimatedStepCount,
        estimatedRequestCount: plan.estimatedRequestCount,
        diagnostics: plan.diagnostics,
        warnings: plan.diagnostics
          .filter((d) => d.severity === 'warning')
          .map((d) => d.message),
        yaml: serializeTestDslToYaml(parsed),
      });
    } catch (error) {
      if (error instanceof DslValidationError) {
        throw new HttpException(
          `DSL validation failed: ${error.issues.map((i) => `${i.path}: ${i.message}`).join('; ')}`,
          HttpStatus.BAD_REQUEST
        );
      }
      if (error instanceof DslCompileError) {
        throw new HttpException(error.message, HttpStatus.BAD_REQUEST);
      }
      throw error;
    }
  }
}
