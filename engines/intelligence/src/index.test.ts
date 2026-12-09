import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { afterAll, describe, expect, it } from 'vitest';
import { disconnectDatabase, prisma } from '@aqa/database';
import {
  ProjectIntelligenceEngine,
  analyzeJavaFile,
  analyzeMarkdownDoc,
  analyzeOpenApiSpec,
  analyzePrismaSchema,
  analyzeSqlDdl,
  analyzeTypeScriptFile,
  analyzeVueRouter,
  analyzeVueSfc,
} from './index';

describe('@aqa/engine-intelligence', () => {
  const engine = new ProjectIntelligenceEngine(prisma);

  afterAll(async () => {
    await disconnectDatabase();
  });

  it('extracts NestJS controllers, routes, guards, service deps, and Prisma models via ts-morph', () => {
    const tsCode = `
      import { Controller, Get, Post, UseGuards, Inject } from '@nestjs/common';

      @Controller('billing')
      @UseGuards(AuthGuard)
      export class BillingController {
        constructor(@Inject(BillingService) private readonly billingService: BillingService) {}

        @Get('invoices')
        @Permissions('billing:read')
        listInvoices() {
          return this.billingService.findAll();
        }

        @Post('refunds')
        @Permissions('billing:refund')
        createRefund() {
          return this.billingService.refund();
        }
      }
    `;

    const res = analyzeTypeScriptFile(tsCode, 'apps/api/src/billing.controller.ts');
    expect(res.apis).toHaveLength(2);
    expect(res.apis[0].fullKey).toBe('GET:/billing/invoices');
    expect(res.apis[0].guards).toContain('AuthGuard');
    expect(res.apis[0].permissionsAll).toContain('billing:read');
    expect(res.apis[0].serviceDependencies).toContain('BillingService');
    expect(res.apis[1].fullKey).toBe('POST:/billing/refunds');

    const prismaSchema = `
      model Invoice {
        id        String @id
        code      String @unique
        companyId Int
        @@unique([companyId, code])
        @@map("t_billing_invoice")
      }
      enum InvoiceStatus {
        DRAFT
        PAID
        REFUNDED
      }
    `;
    const prismaRes = analyzePrismaSchema(prismaSchema, 'prisma/schema.prisma');
    expect(prismaRes.models).toHaveLength(1);
    expect(prismaRes.models[0].mappedTableName).toBe('t_billing_invoice');
    expect(prismaRes.models[0].uniqueConstraints).toEqual([['companyId', 'code']]);
    expect(prismaRes.enums[0].values).toEqual(['DRAFT', 'PAID', 'REFUNDED']);
  });

  it('extracts Vue 3 SFC controls, API client calls, and Vue Router permissions', () => {
    const vueCode = `
      <template>
        <div>
          <h1>收入列账管理</h1>
          <el-form :model="queryForm" @submit.prevent="onSearch">
            <el-button @click="handleCreate">新增收入</el-button>
            <el-button @click="handleExport">导出明细</el-button>
          </el-form>
          <el-table :data="rows" />
          <el-drawer title="详情抽屉" />
        </div>
      </template>
      <script setup lang="ts">
      async function load() {
        await requestFinops("revenue/list");
        await axios.post("/company-api/finops/revenue/add", {});
      }
      const canWrite = canUsePermission("finops:finance:write");
      </script>
    `;
    const page = analyzeVueSfc(vueCode, 'apps/web/src/features/revenue/pages/RevenuePage.vue');
    expect(page.title).toBe('收入列账管理');
    expect(page.isPage).toBe(true);
    expect(page.actions.some((a) => a.kind === 'button' && a.label === '新增收入')).toBe(true);
    expect(page.actions.some((a) => a.kind === 'form')).toBe(true);
    expect(page.actions.some((a) => a.kind === 'drawer')).toBe(true);
    expect(page.actions.some((a) => a.kind === 'table')).toBe(true);
    expect(page.apiCalls).toContain('revenue/list');
    expect(page.apiCalls).toContain('/company-api/finops/revenue/add');
    expect(page.permissionsChecked).toContain('finops:finance:write');

    const routerCode = `
      const basePath = "/projectpilot/revenue";
      export const routes = [
        {
          path: basePath,
          name: "revenue-list",
          meta: {
            title: "收入管理",
            requiredPermissions: ["finops:read", "finops:finance:write"]
          }
        }
      ];
    `;
    const routes = analyzeVueRouter(routerCode, 'apps/web/src/router/index.ts');
    expect(routes).toHaveLength(1);
    expect(routes[0].path).toBe('/projectpilot/revenue');
    expect(routes[0].requiredPermissions).toEqual(['finops:read', 'finops:finance:write']);
  });

  it('extracts Java Spring Boot routes, @RequirePermission, @LuiReadTool, and SQL DDL tables/views', () => {
    const javaCode = `
      @RestController
      @RequestMapping("/company-api/finops/revenue")
      public class FinRevenueController {
        private final FinRevenueDetailService service;

        @RequirePermission(
            all = {"finops:export"},
            any = {"finops:read", "finops:finance:write"}
        )
        @LuiReadTool
        @GetMapping("/export")
        public ResponseEntity<byte[]> export(String period) {
          return null;
        }

        @RequirePermission(all = {"finops:finance:write"})
        @PostMapping("/add")
        public ResponseVo add(String body) {
          return null;
        }
      }
      public enum DisputeStatus {
        OPEN, IN_REVIEW, RESOLVED, REJECTED
      }
    `;
    const javaRes = analyzeJavaFile(javaCode, 'fs-backend/FinRevenueController.java');
    expect(javaRes.apis).toHaveLength(2);
    expect(javaRes.apis[0].fullKey).toBe('GET:/company-api/finops/revenue/export');
    expect(javaRes.apis[0].permissionsAll).toContain('finops:export');
    expect(javaRes.apis[0].permissionsAny).toEqual(['finops:read', 'finops:finance:write']);
    expect(javaRes.apis[0].luiReadTool).toBe(true);
    expect(javaRes.apis[1].fullKey).toBe('POST:/company-api/finops/revenue/add');
    expect(javaRes.enums[0].name).toBe('DisputeStatus');
    expect(javaRes.enums[0].values).toContain('RESOLVED');

    const sqlDdl = `
      CREATE TABLE \`t_fin_caliber_rule\` (
        \`id\` bigint NOT NULL,
        \`company_id\` bigint NOT NULL,
        \`rule_code\` varchar(64) NOT NULL,
        \`status\` varchar(32) NOT NULL COMMENT 'DRAFT ACTIVE CLOSED',
        PRIMARY KEY (\`id\`),
        UNIQUE KEY \`uk_caliber_rule\` (\`company_id\`,\`rule_code\`)
      ) COMMENT='考核口径规则表';

      CREATE OR REPLACE VIEW \`v_ai_labor_masked\` AS
      SELECT l.company_id AS company_id,
             SUM(l.actual_cost) AS actual_cost -- 需 finops:rate:view_raw 权限可见
      FROM t_fin_caliber_rule l;
    `;
    const sqlRes = analyzeSqlDdl(sqlDdl, 'sql/01_finops_core_schema.sql');
    expect(sqlRes.tables).toHaveLength(1);
    expect(sqlRes.tables[0].name).toBe('t_fin_caliber_rule');
    expect(sqlRes.tables[0].uniqueKeys[0].columns).toEqual(['company_id', 'rule_code']);
    expect(sqlRes.views).toHaveLength(1);
    expect(sqlRes.views[0].name).toBe('v_ai_labor_masked');
    expect(sqlRes.views[0].isAiSafeView).toBe(true);
    expect(sqlRes.views[0].baseTables).toContain('t_fin_caliber_rule');
    expect(sqlRes.views[0].permissionHints).toContain('finops:rate:view_raw');
  });

  it('extracts OpenAPI specs and Markdown rule IDs, endpoints, views, and retired flags', () => {
    const openapiYaml = `
openapi: 3.0.3
info:
  title: FinOps Gateway
  version: 1.0.0
paths:
  /company-api/finops/report/summary:
    post:
      operationId: getSummary
      summary: Executive financial summary
      responses:
        '200': { description: OK }
        '403': { description: Forbidden }
`;
    const spec = analyzeOpenApiSpec(openapiYaml, 'docs/openapi.yaml');
    expect(spec).not.toBeNull();
    expect(spec!.endpoints[0].fullKey).toBe('POST:/company-api/finops/report/summary');
    expect(spec!.endpoints[0].errorResponses).toContain('403');

    const md = `
# 口径规则与数据视图规范

- CAL-2026-V1 考核口径核算必须满足收支平衡，涉及 \`t_fin_caliber_rule\` 和 \`v_ai_kpi_caliber\`。
- RULE-EXPORT-01 导出接口 GET /company-api/finops/revenue/export 必须校验权限。
- 历史说明：V33 已下线 \`v_ai_travel_detail\` 视图，不再提供差旅明细独立视图。
`;
    const doc = analyzeMarkdownDoc(md, 'docs/caliber-spec.md');
    expect(doc.ruleCandidates.map((r) => r.code)).toContain('CAL-2026-V1');
    expect(doc.ruleCandidates.map((r) => r.code)).toContain('RULE-EXPORT-01');
    expect(doc.endpointRefs.some((e) => e.path === '/company-api/finops/revenue/export')).toBe(true);
    const retiredView = doc.entityRefs.find((e) => e.name === 'v_ai_travel_detail');
    expect(retiredView?.markedRetired).toBe(true);
  });

  it('analyzes a multi-language repository end-to-end and persists graph, requirements, and features', async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'aqa-intel-repo-'));
    const project = await prisma.project.create({
      data: { slug: `intel-e2e-${Date.now()}`, name: 'Intelligence E2E Project' },
    });

    try {
      fs.mkdirSync(path.join(tmpDir, 'apps/api/src'), { recursive: true });
      fs.mkdirSync(path.join(tmpDir, 'apps/web/src/pages'), { recursive: true });
      fs.mkdirSync(path.join(tmpDir, 'apps/web/src/router'), { recursive: true });
      fs.mkdirSync(path.join(tmpDir, 'backend/java'), { recursive: true });
      fs.mkdirSync(path.join(tmpDir, 'sql'), { recursive: true });
      fs.mkdirSync(path.join(tmpDir, 'docs'), { recursive: true });
      // Directory that must be excluded
      fs.mkdirSync(path.join(tmpDir, 'node_modules/fake-pkg'), { recursive: true });
      fs.writeFileSync(path.join(tmpDir, 'node_modules/fake-pkg/ignored.ts'), '@Controller("ignored") export class Ignored {}');

      fs.writeFileSync(
        path.join(tmpDir, 'apps/api/src/chat.controller.ts'),
        `@Controller('chat')\nexport class ChatController {\n  @Get('sessions') list() { return []; }\n  @Get('sessions/:id') detail() { return {}; }\n}\n`,
      );
      fs.writeFileSync(
        path.join(tmpDir, 'apps/web/src/pages/RevenuePage.vue'),
        `<template><h1>Revenue Ledger</h1><el-button @click="save">Save</el-button></template><script setup lang="ts">requestFinops("revenue/add");</script>`,
      );
      fs.writeFileSync(
        path.join(tmpDir, 'apps/web/src/router/index.ts'),
        `export const routes = [{ path: "/finops/revenue", component: () => import("../pages/RevenuePage.vue"), meta: { title: "Revenue", requiredPermissions: ["finops:read"] } }];`,
      );
      fs.writeFileSync(
        path.join(tmpDir, 'backend/java/FinRevenueController.java'),
        `@RestController\n@RequestMapping("/company-api/finops/revenue")\npublic class FinRevenueController {\n  @RequirePermission(all = {"finops:finance:write"})\n  @PostMapping("/add")\n  public String add() { return "t_fin_revenue_detail"; }\n  @GetMapping("/{id}")\n  public String detail() { return "t_fin_revenue_detail"; }\n}\n`,
      );
      fs.writeFileSync(
        path.join(tmpDir, 'sql/schema.sql'),
        `CREATE TABLE \`t_fin_revenue_detail\` (\`id\` bigint NOT NULL, \`bill_no\` varchar(64) NOT NULL, \`status\` varchar(32) COMMENT 'DRAFT APPROVED', PRIMARY KEY (\`id\`), UNIQUE KEY \`uk_bill\` (\`bill_no\`));\nCREATE OR REPLACE VIEW \`v_ai_revenue_cost\` AS SELECT id FROM t_fin_revenue_detail;\n`,
      );
      fs.writeFileSync(
        path.join(tmpDir, 'docs/spec.md'),
        `# Revenue Spec\n- CAL-2026-V1 收入列账必须通过 POST /company-api/finops/revenue/add 写入 \`t_fin_revenue_detail\` 并由 \`v_ai_revenue_cost\` 查询。\n`,
      );

      const summary = await engine.analyzeProject({
        projectId: project.id,
        repoPath: tmpDir,
      });

      expect(summary.files).toBe(6);
      expect(summary.apis).toBe(4);
      expect(summary.pages).toBe(1);
      expect(summary.tables).toBe(1);
      expect(summary.views).toBe(1);
      expect(summary.requirements).toBeGreaterThanOrEqual(2);
      expect(summary.features).toBeGreaterThanOrEqual(2);
      expect(summary.nodes).toBeGreaterThan(5);
      expect(summary.edges).toBeGreaterThan(3);

      // Verify API_ENDPOINT nodes persist clean uppercase httpMethod & hasPathParams metadata
      const apiNodes = await prisma.knowledgeNode.findMany({
        where: { projectId: project.id, nodeType: 'API_ENDPOINT' },
      });
      const listSessionsNode = apiNodes.find((n) => n.key === 'GET:/chat/sessions');
      const detailSessionNode = apiNodes.find((n) => n.key === 'GET:/chat/sessions/:id');
      const javaDetailNode = apiNodes.find((n) => n.key === 'GET:/company-api/finops/revenue/{id}');
      expect((listSessionsNode?.propertiesJson as Record<string, unknown>)?.httpMethod).toBe('GET');
      expect((listSessionsNode?.propertiesJson as Record<string, unknown>)?.hasPathParams).toBe(false);
      expect((detailSessionNode?.propertiesJson as Record<string, unknown>)?.httpMethod).toBe('GET');
      expect((detailSessionNode?.propertiesJson as Record<string, unknown>)?.hasPathParams).toBe(true);
      expect((javaDetailNode?.propertiesJson as Record<string, unknown>)?.httpMethod).toBe('GET');
      expect((javaDetailNode?.propertiesJson as Record<string, unknown>)?.hasPathParams).toBe(true);

      // Verify ROUTE --MAPS_TO--> PAGE edge was persisted
      const routePageEdges = await prisma.knowledgeEdge.findMany({
        where: { projectId: project.id, edgeType: 'MAPS_TO' },
      });
      expect(routePageEdges.length).toBeGreaterThanOrEqual(1);

      const persistedReqs = await prisma.requirement.findMany({ where: { projectId: project.id } });
      expect(persistedReqs.some((r) => r.code === 'CAL-2026-V1')).toBe(true);
    } finally {
      await prisma.project.delete({ where: { id: project.id } });
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});
