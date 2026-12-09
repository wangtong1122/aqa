import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { afterAll, describe, expect, it } from 'vitest';
import { disconnectDatabase, prisma } from '@aqa/database';
import { ProjectIntelligenceEngine } from '@aqa/engine-intelligence';
import { parseTargetProfile } from '@aqa/shared-types';
import { BusinessModelingEngine, detectExpectedVsActualDrift } from './index';

describe('@aqa/engine-business-model', () => {
  const intelEngine = new ProjectIntelligenceEngine(prisma);
  const modelEngine = new BusinessModelingEngine(prisma);

  afterAll(async () => {
    await disconnectDatabase();
  });

  it('detects Expected-vs-Actual drift for missing documented endpoints and retired SQL views', () => {
    const drifts = detectExpectedVsActualDrift(
      [
        {
          code: 'DOC-SPEC-1',
          name: 'Legacy API & View Spec',
          sourceUri: 'docs/legacy-spec.md',
          endpoints: [
            { method: 'POST', path: '/company-api/finops/revenue/add' },
            { method: 'POST', path: '/company-api/finops/caliber/bridge-waterfall' },
          ],
          tables: [{ name: 't_fin_revenue_detail' }],
          views: [
            { name: 'v_ai_revenue_cost' },
            { name: 'v_ai_travel_detail' }, // Missing in actual schema (retired in V33)
          ],
        },
      ],
      {
        endpoints: [
          {
            method: 'POST',
            path: '/company-api/finops/revenue/add',
            fullKey: 'POST:/company-api/finops/revenue/add',
          },
        ],
        tables: ['t_fin_revenue_detail'],
        views: ['v_ai_revenue_cost', 'v_ai_kpi_caliber'],
      },
    );

    expect(drifts).toHaveLength(2);
    expect(drifts.every((d) => d.driftStatus === 'DRIFT_DETECTED')).toBe(true);
    expect(drifts.every((d) => typeof d.driftReason === 'string' && /[\u4e00-\u9fff]/.test(d.driftReason) && d.driftReason.includes('/'))).toBe(true);
    expect(drifts.some((d) => d.expectedArtifact.includes('bridge-waterfall'))).toBe(true);
    expect(drifts.some((d) => d.expectedArtifact === 'v_ai_travel_detail')).toBe(true);
  });

  it('builds all 7 business models, separates EXPECTED vs ACTUAL rules, detects drift, and approves rules', async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'aqa-bm-repo-'));
    const project = await prisma.project.create({
      data: { slug: `bm-e2e-${Date.now()}`, name: 'Business Model E2E Project' },
    });

    try {
      fs.mkdirSync(path.join(tmpDir, 'backend/java'), { recursive: true });
      fs.mkdirSync(path.join(tmpDir, 'sql'), { recursive: true });
      fs.mkdirSync(path.join(tmpDir, 'docs'), { recursive: true });

      fs.writeFileSync(
        path.join(tmpDir, 'backend/java/FinRevenueController.java'),
        `
        @RestController
        @RequestMapping("/company-api/finops/revenue")
        public class FinRevenueController {
          @RequirePermission(all = {"finops:finance:write"})
          @PostMapping("/add")
          public String add() { return "t_fin_revenue_detail"; }

          @LuiReadTool
          @GetMapping("/list")
          public String list() { return "v_ai_revenue_cost"; }
        }
        public enum CostDisputeStatus {
          OPEN, IN_REVIEW, RESOLVED, REJECTED
        }
        `,
      );
      fs.writeFileSync(
        path.join(tmpDir, 'sql/schema.sql'),
        `
        CREATE TABLE \`t_fin_revenue_detail\` (
          \`id\` bigint NOT NULL,
          \`company_id\` bigint NOT NULL,
          \`bill_no\` varchar(64) NOT NULL,
          \`status\` varchar(32) NOT NULL COMMENT 'DRAFT APPROVED CLOSED',
          PRIMARY KEY (\`id\`),
          UNIQUE KEY \`uk_revenue_bill\` (\`company_id\`,\`bill_no\`)
        );
        CREATE OR REPLACE VIEW \`v_ai_revenue_cost\` AS
        SELECT company_id, bill_no FROM t_fin_revenue_detail;
        `,
      );
      fs.writeFileSync(
        path.join(tmpDir, 'docs/design.md'),
        `
        # 财务经营分析业务规则
        - CAL-2026-V1 收入核算必须通过 POST /company-api/finops/revenue/add 写入 \`t_fin_revenue_detail\`，并支持 \`v_ai_revenue_cost\` 查询。
        - RULE-LEGACY-VIEW 历史差旅明细分析查询 \`v_ai_travel_detail\` 并调用 POST /company-api/finops/caliber/bridge-waterfall。
        `,
      );

      const analysisSummary = await intelEngine.analyzeProject({
        projectId: project.id,
        repoPath: tmpDir,
      });

      const targetProfile = parseTargetProfile({
        project: { name: 'FinOps Demo', slug: 'finops-demo', domain: 'finops' },
        actors: [
          {
            id: 'finance-admin',
            name: 'Finance Admin',
            role: 'finops:finance:write',
            tenantId: '100',
            permissions: ['finops:read', 'finops:finance:write'],
            authStrategy: { type: 'none' },
          },
        ],
        databases: [
          {
            id: 'finops-core',
            name: 'FinOps Core MySQL',
            dialect: 'mysql',
            readOnly: true,
            allowedTables: ['v_ai_revenue_cost'],
          },
        ],
      });

      const summary = await modelEngine.buildAndPersistModels({
        projectId: project.id,
        analysisSummary,
        targetProfile,
      });

      expect(summary.entities).toBeGreaterThanOrEqual(2);
      expect(summary.stateMachines).toBeGreaterThanOrEqual(2);
      expect(summary.permissionPolicies).toBeGreaterThanOrEqual(2);
      expect(summary.expectedRules).toBeGreaterThanOrEqual(2);
      expect(summary.actualRules).toBeGreaterThanOrEqual(2);
      expect(summary.actions).toBeGreaterThanOrEqual(2);
      expect(summary.invariants).toBeGreaterThanOrEqual(2);
      expect(summary.driftCount).toBeGreaterThanOrEqual(2);

      // Verify strict EXPECTED vs ACTUAL separation in DB
      const expectedRules = await prisma.businessRule.findMany({
        where: { projectId: project.id, modelSide: 'EXPECTED' },
      });
      const actualRules = await prisma.businessRule.findMany({
        where: { projectId: project.id, modelSide: 'ACTUAL' },
      });

      expect(expectedRules.every((r) => r.trustLevel === 'HIGH')).toBe(true);
      expect(
        actualRules.every(
          (r) => r.trustLevel === 'MEDIUM' || r.trustLevel === 'PENDING_CONFIRMATION',
        ),
      ).toBe(true);

      const driftedRule = expectedRules.find((r) => r.code === 'RULE-LEGACY-VIEW');
      expect(driftedRule?.driftStatus).toBe('DRIFT_DETECTED');
      const driftedMeta = (driftedRule?.metadataJson ?? {}) as Record<string, unknown>;
      expect(typeof driftedMeta.driftReason).toBe('string');
      expect(/[\u4e00-\u9fff]/.test(String(driftedMeta.driftReason))).toBe(true);
      expect(String(driftedMeta.driftReason)).toContain('/');

      // Test approveBusinessRule -> updates approvalStatus & bumps version
      const targetToApprove = actualRules[0];
      expect(targetToApprove.version).toBe(1);

      const approved = await modelEngine.approveBusinessRule(
        targetToApprove.id,
        'qa-architect@company.com',
      );
      expect(approved.approvalStatus).toBe('APPROVED');
      expect(approved.trustLevel).toBe('HIGH');
      expect(approved.version).toBe(2);
      expect((approved.metadataJson as Record<string, unknown>).approvedBy).toBe(
        'qa-architect@company.com',
      );
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});
