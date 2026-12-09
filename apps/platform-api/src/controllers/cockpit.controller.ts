import { Controller, Get, Inject, Query } from '@nestjs/common';
import { createSuccessEnvelope, type ApiEnvelope } from '@aqa/shared-types';
import { CockpitService } from '../services/cockpit.service';

/**
 * Exposes executive Quality Cockpit KPIs for the primary Console Web dashboard.
 *
 * Explicit `@Inject(CockpitService)` prevents DI resolution failures when
 * transpiled under `tsx` / `esbuild` without `emitDecoratorMetadata`.
 */
@Controller('cockpit')
export class CockpitController {
  constructor(@Inject(CockpitService) private readonly cockpitService: CockpitService) {}

  /**
   * Aggregates project quality score, release verdict, rule drift counters,
   * defect severity trends, recent runs, and 14-dimension coverage overview.
   */
  @Get('summary')
  public async getSummary(
    @Query('projectId') projectId?: string
  ): Promise<ApiEnvelope<unknown>> {
    const summary = await this.cockpitService.getSummary(projectId);
    return createSuccessEnvelope(summary);
  }
}
