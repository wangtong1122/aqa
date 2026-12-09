import {
  BadRequestException,
  Body,
  Controller,
  Delete,
  Get,
  Inject,
  Param,
  Patch,
  Post,
} from '@nestjs/common';
import {
  createSuccessEnvelope,
  type ApiEnvelope,
  type SecurityComplianceRuleInput,
} from '@aqa/shared-types';
import {
  SecurityComplianceService,
  type TriggerSecurityAuditDto,
  type UpdateSecurityRuleDto,
} from '../services/security-compliance.service';

/**
 * Exposes the Security & Corporate Compliance Module REST routes under `/api/v1`:
 * - Rule Catalog & CRUD (`GET/POST /projects/:id/security/rules`, `PATCH/DELETE /security/rules/:ruleId`)
 * - 3-Pillar Audit Trigger & History (`POST /projects/:id/security/audit`, `GET /projects/:id/security/runs`, `GET /security/runs/:runId`)
 * - 1-Click Finding-to-Defect Conversion (`POST /security/runs/:runId/findings/:ruleCode/create-defect`)
 *
 * Uses explicit `@Inject(...)` so NestJS DI works reliably under both `tsc` and `tsx`.
 */
@Controller()
export class SecurityComplianceController {
  constructor(
    @Inject(SecurityComplianceService)
    private readonly securityService: SecurityComplianceService
  ) {}

  /**
   * Lists all security & corporate compliance rules for a project, automatically
   * seeding the 14 built-in enterprise baseline rules on first access.
   */
  @Get('projects/:id/security/rules')
  public async listRules(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const rules = await this.securityService.listRules(id);
    return createSuccessEnvelope(rules);
  }

  /**
   * Creates a custom extensible corporate security/compliance rule (`builtIn: false`).
   */
  @Post('projects/:id/security/rules')
  public async createRule(
    @Param('id') id: string,
    @Body() body?: SecurityComplianceRuleInput
  ): Promise<ApiEnvelope<unknown>> {
    if (!body || typeof body !== 'object') {
      throw new BadRequestException('Security compliance rule body is required');
    }
    const created = await this.securityService.createRule(id, body);
    return createSuccessEnvelope(created);
  }

  /**
   * Updates rule metadata, configuration JSON, remediation, severity, or enabled
   * state and increments the rule's optimistic version counter.
   */
  @Patch('security/rules/:ruleId')
  public async updateRule(
    @Param('ruleId') ruleId: string,
    @Body() body?: UpdateSecurityRuleDto
  ): Promise<ApiEnvelope<unknown>> {
    if (!body || typeof body !== 'object') {
      throw new BadRequestException('Security compliance rule update body is required');
    }
    const updated = await this.securityService.updateRule(ruleId, body);
    return createSuccessEnvelope(updated);
  }

  /**
   * Deletes a custom corporate compliance rule; rejects deleting built-in rules
   * with HTTP 400 ("内置安全规范不可删除，可通过停用开关禁用").
   */
  @Delete('security/rules/:ruleId')
  public async deleteRule(
    @Param('ruleId') ruleId: string
  ): Promise<ApiEnvelope<unknown>> {
    const result = await this.securityService.deleteRule(ruleId);
    return createSuccessEnvelope(result);
  }

  /**
   * Triggers a live 3-pillar corporate security & compliance audit (privilege
   * escalation matrix, crypto/privacy standards, corporate governance & AI safety)
   * and persists the resulting `SecurityAuditRun` snapshot.
   */
  @Post('projects/:id/security/audit')
  public async triggerAudit(
    @Param('id') id: string,
    @Body() body?: TriggerSecurityAuditDto
  ): Promise<ApiEnvelope<unknown>> {
    const run = await this.securityService.runAudit(id, body ?? {});
    return createSuccessEnvelope(run);
  }

  /**
   * Lists persisted `SecurityAuditRun` history for a project ordered newest first.
   */
  @Get('projects/:id/security/runs')
  public async listRuns(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const runs = await this.securityService.listRuns(id);
    return createSuccessEnvelope(runs);
  }

  /**
   * Returns full `SecurityAuditRun` details including `findingsJson`, RBAC matrix,
   * domain scorecards, and cryptographic/privacy compliance breakdown.
   */
  @Get('security/runs/:runId')
  public async getRun(@Param('runId') runId: string): Promise<ApiEnvelope<unknown>> {
    const run = await this.securityService.getRun(runId);
    return createSuccessEnvelope(run);
  }

  /**
   * Converts a failing or warning security finding from a `SecurityAuditRun`
   * into a deduplicated `Defect` (`category: 'SECURITY_PERMISSION'`, `source: 'AUTO'`).
   */
  @Post('security/runs/:runId/findings/:ruleCode/create-defect')
  public async createDefectFromFinding(
    @Param('runId') runId: string,
    @Param('ruleCode') ruleCode: string
  ): Promise<ApiEnvelope<unknown>> {
    const result = await this.securityService.createDefectFromFinding(runId, ruleCode);
    return createSuccessEnvelope(result);
  }
}
