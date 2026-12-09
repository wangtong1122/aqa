import http from 'node:http';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { compileTestDsl } from '@aqa/dsl-compiler';
import { createExecutionContext } from '@aqa/runner-sdk';
import {
  ApiRunner,
  DEFAULT_FINOPS_AES_KEY,
  decryptFinopsAesEcb,
  encryptFinopsAesEcb,
} from './index';

describe('@aqa/api-runner', () => {
  let server: http.Server;
  let baseUrl = '';
  let capturedProtectedHeaders: http.IncomingHttpHeaders = {};

  beforeAll(async () => {
    server = http.createServer((req, res) => {
      const chunks: Buffer[] = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        const bodyText = Buffer.concat(chunks).toString('utf8');
        if (req.url === '/company-api/anonymous/pc/login' && req.method === 'POST') {
          const parsed = JSON.parse(bodyText) as { phone: string; code: string };
          const plainPhone = decryptFinopsAesEcb(parsed.phone);
          const plainCode = decryptFinopsAesEcb(parsed.code);
          if (
            req.headers['x-web-platform'] === 'pc-emp' &&
            plainPhone === '13800138000' &&
            plainCode === '654321'
          ) {
            res.writeHead(200, {
              'content-type': 'application/json',
              'set-cookie': 'finops_session=mock_session_xyz; Path=/; HttpOnly',
            });
            res.end(JSON.stringify({ code: 0, data: { companyId: 77 } }));
            return;
          }
          res.writeHead(401, { 'content-type': 'application/json' });
          res.end(JSON.stringify({ code: 401 }));
          return;
        }

        if (
          req.url === '/company-api/anonymous/pc/getCompanyInfo' &&
          req.method === 'POST'
        ) {
          const hasCookie = (req.headers.cookie ?? '').includes('finops_session=mock_session_xyz');
          if (hasCookie && req.headers['x-web-platform'] === 'pc-emp') {
            res.writeHead(200, { 'content-type': 'application/json' });
            res.end(
              JSON.stringify({
                code: 0,
                data: { companyId: 77, teamId: 901 },
              })
            );
            return;
          }
          res.writeHead(401, { 'content-type': 'application/json' });
          res.end(JSON.stringify({ code: 401 }));
          return;
        }

        if (req.url === '/api/protected' && req.method === 'GET') {
          capturedProtectedHeaders = req.headers;
          res.writeHead(200, { 'content-type': 'application/json' });
          res.end(JSON.stringify({ ok: true, teamId: req.headers['x-team-id'] }));
          return;
        }

        res.writeHead(404);
        res.end();
      });
    });

    await new Promise<void>((resolve) => {
      server.listen(0, '127.0.0.1', () => {
        const addr = server.address();
        if (addr && typeof addr === 'object') {
          baseUrl = `http://127.0.0.1:${addr.port}`;
        }
        resolve();
      });
    });
  });

  afterAll(async () => {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });

  it('encryptFinopsAesEcb uses AES-ECB PKCS7 with default key TJngXa4Y6BSWIw== and round-trips cleanly', () => {
    expect(DEFAULT_FINOPS_AES_KEY).toBe('TJngXa4Y6BSWIw==');
    const cipher1 = encryptFinopsAesEcb('13800138000');
    const cipher2 = encryptFinopsAesEcb('13800138000', DEFAULT_FINOPS_AES_KEY);
    expect(cipher1).toBe(cipher2);
    expect(cipher1).not.toContain('13800138000');
    expect(decryptFinopsAesEcb(cipher1)).toBe('13800138000');
  });

  it('executes finops-aes-sms 2-step login and attaches session cookie & company/team headers to subsequent api.* calls', async () => {
    const plan = compileTestDsl({
      id: 'tc_finops_login',
      name: 'FinOps AES SMS login flow',
      actors: [{ id: 'emp1', role: 'EMPLOYEE', authStrategy: 'finops-aes-sms' }],
      steps: [
        {
          id: 'login',
          action: 'actor.login',
          actor: 'emp1',
          params: {
            strategy: 'finops-aes-sms',
            gatewayBaseUrl: baseUrl,
            phone: '13800138000',
            code: '654321',
            companyId: 77,
          },
          saveAs: 'authInfo',
        },
        {
          id: 'fetch_protected',
          action: 'api.get',
          actor: 'emp1',
          params: { path: '/api/protected' },
          saveAs: 'protectedResp',
        },
      ],
    });

    const ctx = createExecutionContext({
      runId: 'run_1',
      projectId: 'proj_1',
      plan,
      environment: { apiBaseUrl: baseUrl },
    });

    const runner = new ApiRunner();
    const loginRes = await runner.executeStep(plan.steps[0], ctx);
    expect(loginRes.verdict).toBe('PASSED');

    const session = ctx.getActor('emp1');
    expect(session?.headers['Cookie']).toContain('finops_session=mock_session_xyz');
    expect(session?.headers['x-web-platform']).toBe('pc-emp');
    expect(session?.headers['x-company-id']).toBe('77');
    expect(session?.headers['x-team-id']).toBe('901');

    const getRes = await runner.executeStep(plan.steps[1], ctx);
    expect(getRes.verdict).toBe('PASSED');
    expect(capturedProtectedHeaders['cookie']).toContain('finops_session=mock_session_xyz');
    expect(capturedProtectedHeaders['x-company-id']).toBe('77');
    expect(capturedProtectedHeaders['x-team-id']).toBe('901');
  });
});
