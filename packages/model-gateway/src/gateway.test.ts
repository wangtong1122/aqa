import http, { type IncomingMessage, type ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { z } from 'zod';
import {
  OPENAI_COMPATIBLE_PRESETS,
  OpenAICompatibleProvider,
  TokenBudgetExceededError,
  createModelGateway,
  decryptModelSecret,
  encryptModelSecret,
  extractJsonBlock,
  isEncryptedModelSecret,
  maskApiKey,
  normalizeOpenAIBaseUrl,
  testOpenAICompatibleConnection,
  type ModelProvider,
  type ModelTier,
} from './index';

describe('@aqa/model-gateway', () => {
  it('routes all 3 tiers to deterministic local heuristic fallback when no keys configured', async () => {
    const gw = createModelGateway({ defaultProvider: 'mock' });
    const tiers: ModelTier[] = ['REASONING', 'ECONOMICAL', 'VISION'];

    for (const tier of tiers) {
      const res = await gw.complete({
        tier,
        taskHint: 'generic-check',
        messages: [{ role: 'user', content: `Analyze system behavior for tier ${tier}` }],
      });
      expect(res.provider).toBe('local-heuristic');
      expect(res.tier).toBe(tier);
      expect(res.fallbackUsed).toBe(true);
      expect(res.content.length).toBeGreaterThan(10);
      expect(res.usage.totalTokens).toBeGreaterThan(0);
    }

    const summary = gw.getUsageSummary();
    expect(summary.totalRequests).toBe(3);
    expect(summary.byTier.REASONING.requests).toBe(1);
    expect(summary.byTier.ECONOMICAL.requests).toBe(1);
    expect(summary.byTier.VISION.requests).toBe(1);
  });

  it('produces validated structured JSON for supervisor intent parsing', async () => {
    const gw = createModelGateway({ defaultProvider: 'local-heuristic' });
    const IntentSchema = z.object({
      intentSummary: z.string(),
      mode: z.string(),
      stages: z.array(z.string()).min(1),
      strategies: z.array(z.string()).min(1),
      personas: z.array(z.string()).min(1),
      confidence: z.number(),
    });

    const { data, response } = await gw.completeJson(
      {
        tier: 'REASONING',
        taskHint: 'supervisor-intent',
        messages: [
          {
            role: 'user',
            content: '对当前系统执行权限隔离测试和深度自主探索，并做发布前评估',
          },
        ],
      },
      IntentSchema
    );

    expect(response.provider).toBe('local-heuristic');
    expect(data.stages).toContain('test-full');
    expect(data.stages).toContain('explore');
    expect(data.stages).toContain('release-check');
    expect(data.strategies).toContain('SECURITY_ABUSE');
  });

  it('falls back cleanly to local heuristic when an external provider throws', async () => {
    const gw = createModelGateway({ defaultProvider: 'openai', fallbackToLocal: true });
    const failingOpenAi: ModelProvider = {
      kind: 'openai',
      name: 'Mock Failing OpenAI',
      isConfigured: () => true,
      defaultModelForTier: () => 'gpt-4.1',
      complete: async () => {
        throw new Error('Upstream 503 unavailable');
      },
    };
    gw.registerProvider(failingOpenAi);

    const res = await gw.complete({
      tier: 'REASONING',
      messages: [{ role: 'user', content: 'Check resilience' }],
    });

    expect(res.provider).toBe('local-heuristic');
    expect(res.fallbackUsed).toBe(true);
  });

  it('enforces token and request budgets strictly', async () => {
    const gw = createModelGateway({
      defaultProvider: 'local-heuristic',
      budget: { maxRequests: 1, maxTotalTokens: 500 },
    });

    await gw.complete({
      tier: 'ECONOMICAL',
      messages: [{ role: 'user', content: 'First request' }],
    });

    await expect(
      gw.complete({
        tier: 'ECONOMICAL',
        messages: [{ role: 'user', content: 'Second request should fail budget' }],
      })
    ).rejects.toThrow(TokenBudgetExceededError);
  });

  describe('AES-256-GCM secret encryption & API key masking', () => {
    it('encrypts with random 12-byte IVs, decrypts losslessly, and detects tampering or wrong key', () => {
      const sampleKey = 'sk-proj-aqa-live-test-key-9f2a';
      const customPassphrase = `ephemeral-test-kdf-${Date.now()}`;

      const encA = encryptModelSecret(sampleKey, customPassphrase);
      const encB = encryptModelSecret(sampleKey, customPassphrase);

      // Envelope format: v1:<24-hex IV>:<32-hex authTag>:<cipherHex>
      expect(encA).toMatch(/^v1:[0-9a-f]{24}:[0-9a-f]{32}:[0-9a-f]+$/);
      expect(encB).toMatch(/^v1:[0-9a-f]{24}:[0-9a-f]{32}:[0-9a-f]+$/);
      // Distinct random IVs ensure identical plaintexts never produce identical ciphertexts.
      expect(encA).not.toBe(encB);
      expect(encA).not.toContain(sampleKey);
      expect(isEncryptedModelSecret(encA)).toBe(true);
      expect(isEncryptedModelSecret('not-encrypted')).toBe(false);

      expect(decryptModelSecret(encA, customPassphrase)).toBe(sampleKey);
      expect(decryptModelSecret(encB, customPassphrase)).toBe(sampleKey);

      // Default host/env fallback key derivation round-trips deterministically too.
      const defaultEnc = encryptModelSecret(sampleKey);
      expect(decryptModelSecret(defaultEnc)).toBe(sampleKey);

      // Empty plaintext / empty ciphertext return empty strings safely.
      expect(encryptModelSecret('')).toBe('');
      expect(decryptModelSecret('')).toBe('');

      // Wrong master key must fail GCM authentication tag verification.
      expect(() => decryptModelSecret(encA, `${customPassphrase}-wrong`)).toThrow(
        /authentication tag|mismatch/i
      );

      // Tampering with ciphertext must be rejected by GCM integrity verification.
      const parts = encA.split(':');
      const flippedTail = parts[3].startsWith('0') ? `1${parts[3].slice(1)}` : `0${parts[3].slice(1)}`;
      const tampered = [parts[0], parts[1], parts[2], flippedTail].join(':');
      expect(() => decryptModelSecret(tampered, customPassphrase)).toThrow();

      // Malformed envelope format must throw clearly.
      expect(() => decryptModelSecret('invalid-payload')).toThrow(/Invalid encrypted model secret/);
    });

    it('masks API keys safely across standard, short, and empty inputs', () => {
      expect(maskApiKey('sk-1234567890abcdef9f2a')).toBe('sk-****9f2a');
      expect(maskApiKey('sk-abcdefgh1234')).toBe('sk-****1234');
      expect(maskApiKey('short')).toBe('****');
      expect(maskApiKey('12345678')).toBe('****');
      expect(maskApiKey('')).toBe('');
      expect(maskApiKey('   ')).toBe('');
      expect(maskApiKey(null)).toBe('');
      expect(maskApiKey(undefined)).toBe('');
    });
  });

  describe('OpenAI-compatible presets, hot-reload & live stub HTTP connection probe', () => {
    let stubServer: http.Server;
    let stubBaseUrl: string;
    const capturedRequests: Array<{
      url: string;
      headers: http.IncomingHttpHeaders;
      body: Record<string, unknown>;
    }> = [];

    beforeAll(async () => {
      stubServer = http.createServer((req: IncomingMessage, res: ServerResponse) => {
        const chunks: Buffer[] = [];
        req.on('data', (chunk: Buffer) => chunks.push(chunk));
        req.on('end', () => {
          const rawBody = Buffer.concat(chunks).toString('utf8');
          let parsedBody: Record<string, unknown> = {};
          try {
            parsedBody = rawBody ? (JSON.parse(rawBody) as Record<string, unknown>) : {};
          } catch {
            parsedBody = {};
          }

          capturedRequests.push({
            url: req.url ?? '',
            headers: req.headers,
            body: parsedBody,
          });

          const pathname = req.url ?? '';

          // Simulated slow endpoint for timeout verification.
          if (pathname === '/slow/v1/chat/completions') {
            setTimeout(() => {
              if (!res.writableEnded) {
                res.writeHead(200, { 'content-type': 'application/json' });
                res.end(
                  JSON.stringify({
                    model: parsedBody.model ?? 'slow-model',
                    choices: [{ message: { content: 'OK' }, finish_reason: 'stop' }],
                  })
                );
              }
            }, 600);
            return;
          }

          // Simulated 401 unauthorized endpoint.
          if (pathname === '/auth-fail/v1/chat/completions') {
            res.writeHead(401, { 'content-type': 'application/json' });
            res.end(JSON.stringify({ error: { message: 'Invalid API key provided' } }));
            return;
          }

          // Simulated 429 rate-limited endpoint.
          if (pathname === '/rate-limit/v1/chat/completions') {
            res.writeHead(429, { 'content-type': 'application/json' });
            res.end(JSON.stringify({ error: { message: 'Rate limit exceeded' } }));
            return;
          }

          // Simulated 500 server error endpoint for fallbackToLocal testing.
          if (pathname === '/server-error/v1/chat/completions') {
            res.writeHead(500, { 'content-type': 'application/json' });
            res.end(JSON.stringify({ error: { message: 'Internal gateway failure' } }));
            return;
          }

          // Simulated DeepSeek / reasoning endpoint that rejects `response_format` with HTTP 400
          // and responds with `<think>...</think>` reasoning traces plus exact upstream usage tokens.
          if (pathname === '/deepseek-reasoning/v1/chat/completions') {
            if (parsedBody.response_format !== undefined) {
              res.writeHead(400, { 'content-type': 'application/json' });
              res.end(
                JSON.stringify({
                  error: { message: 'response_format json_object is not supported for reasoning model' },
                })
              );
              return;
            }
            const requestedModel = String(parsedBody.model ?? 'deepseek-v4-pro');
            res.writeHead(200, { 'content-type': 'application/json' });
            res.end(
              JSON.stringify({
                id: 'chatcmpl-deepseek-reason-1',
                model: requestedModel,
                choices: [
                  {
                    index: 0,
                    message: {
                      role: 'assistant',
                      content:
                        '<think>先分析内部字段 {"decoy": true}，确认角色越权证据。</think>\n```json\n{"summary":"发现只读角色可见系统管理菜单","findings":[{"kind":"RBAC_VIOLATION","severity":"CRITICAL","confidence":0.95}]}\n```',
                    },
                    finish_reason: 'stop',
                  },
                ],
                usage: {
                  prompt_tokens: 321,
                  completion_tokens: 89,
                  total_tokens: 410,
                },
              })
            );
            return;
          }

          // Simulated reasoning endpoint where `content` is null/empty and JSON lives in `reasoning_content`.
          if (pathname === '/reasoning-content-only/v1/chat/completions') {
            const requestedModel = String(parsedBody.model ?? 'deepseek-reasoner');
            res.writeHead(200, { 'content-type': 'application/json' });
            res.end(
              JSON.stringify({
                id: 'chatcmpl-reasoning-only-1',
                model: requestedModel,
                choices: [
                  {
                    index: 0,
                    message: {
                      role: 'assistant',
                      content: null,
                      reasoning_content: '{"selectedIndices":[1,2],"reason":"优先探测权限管理页面"}',
                    },
                    finish_reason: 'stop',
                  },
                ],
                usage: {
                  prompt_tokens: 150,
                  completion_tokens: 42,
                  total_tokens: 192,
                },
              })
            );
            return;
          }

          // Standard OpenAI-compatible Chat Completions stub.
          if (pathname === '/v1/chat/completions') {
            const requestedModel = String(parsedBody.model ?? 'stub-model');
            res.writeHead(200, { 'content-type': 'application/json' });
            res.end(
              JSON.stringify({
                id: 'chatcmpl-stub-1',
                model: requestedModel,
                choices: [
                  {
                    index: 0,
                    message: {
                      role: 'assistant',
                      content: 'OK',
                    },
                    finish_reason: 'stop',
                  },
                ],
                usage: {
                  prompt_tokens: 12,
                  completion_tokens: 4,
                  total_tokens: 16,
                },
              })
            );
            return;
          }

          // Fallback 404 for unknown paths (e.g., wrong Base URL).
          res.writeHead(404, { 'content-type': 'application/json' });
          res.end(JSON.stringify({ error: { message: `Not found: ${pathname}` } }));
        });
      });

      await new Promise<void>((resolve) => {
        stubServer.listen(0, '127.0.0.1', () => resolve());
      });
      const address = stubServer.address() as AddressInfo;
      stubBaseUrl = `http://127.0.0.1:${address.port}`;
    });

    afterAll(async () => {
      await new Promise<void>((resolve, reject) => {
        stubServer.close((err) => (err ? reject(err) : resolve()));
      });
    });

    it('exports all 7 Chinese-labeled OpenAI-compatible provider presets', () => {
      expect(OPENAI_COMPATIBLE_PRESETS).toHaveLength(7);
      const names = OPENAI_COMPATIBLE_PRESETS.map((p) => p.name);
      expect(names).toEqual([
        'OpenAI 官方',
        'DeepSeek',
        '通义千问 DashScope',
        '智谱 GLM',
        'Moonshot Kimi',
        'Ollama 本地',
        '自定义企业 OpenAI 兼容网关',
      ]);
      const ollama = OPENAI_COMPATIBLE_PRESETS.find((p) => p.id === 'ollama');
      expect(ollama?.requiresApiKey).toBe(false);
    });

    it('normalizes OpenAI base URLs and supports per-tier models + extraHeaders on OpenAICompatibleProvider', () => {
      expect(normalizeOpenAIBaseUrl('https://api.deepseek.com/v1///')).toEqual({
        baseUrl: 'https://api.deepseek.com/v1',
        completionsEndpoint: 'https://api.deepseek.com/v1/chat/completions',
      });
      expect(normalizeOpenAIBaseUrl('https://api.openai.com/v1/chat/completions/')).toEqual({
        baseUrl: 'https://api.openai.com/v1',
        completionsEndpoint: 'https://api.openai.com/v1/chat/completions',
      });

      const provider = new OpenAICompatibleProvider({
        apiKey: 'sk-custom-key-1234',
        baseUrl: `${stubBaseUrl}/v1/chat/completions/`,
        extraHeaders: { 'X-Corp-Gateway': 'aqa-gateway-v1' },
        models: {
          REASONING: 'deepseek-reasoner',
          ECONOMICAL: 'deepseek-chat',
          VISION: 'qwen-vl-max',
        },
      });

      expect(provider.isConfigured()).toBe(true);
      expect(provider.getBaseUrl()).toBe(`${stubBaseUrl}/v1`);
      expect(provider.defaultModelForTier('REASONING')).toBe('deepseek-reasoner');
      expect(provider.defaultModelForTier('ECONOMICAL')).toBe('deepseek-chat');
      expect(provider.defaultModelForTier('VISION')).toBe('qwen-vl-max');
    });

    it('hot-reloads ModelGateway via applyRuntimeConfig and cleanly resets via resetToLocalHeuristic', async () => {
      const gw = createModelGateway({
        defaultProvider: 'local-heuristic',
        budget: { maxTotalTokens: 100_000 },
      });

      expect(gw.getActiveRuntimeMeta()).toEqual({
        hasApiKey: false,
        fallbackToLocal: true,
        providerKind: 'local-heuristic',
      });

      // Hot-reload live OpenAI-compatible runtime profile against local stub server.
      gw.applyRuntimeConfig({
        configId: 'cfg-deepseek-01',
        name: 'DeepSeek 官方',
        providerKind: 'openai',
        baseUrl: `${stubBaseUrl}/v1/`,
        apiKey: 'sk-live-stub-9999',
        models: {
          REASONING: 'deepseek-reasoner',
          ECONOMICAL: 'deepseek-chat',
          VISION: 'qwen-vl-max',
        },
        extraHeaders: {
          'X-Workspace-Id': 'finops-qa',
        },
        timeoutMs: 5_000,
        maxTotalTokens: 350_000,
        fallbackToLocal: false,
      });

      expect(gw.getBudget().maxTotalTokens).toBe(350_000);
      expect(gw.getActiveRuntimeMeta()).toEqual({
        configId: 'cfg-deepseek-01',
        configName: 'DeepSeek 官方',
        baseUrl: `${stubBaseUrl}/v1`,
        hasApiKey: true,
        fallbackToLocal: false,
        providerKind: 'openai',
      });

      const activeProvider = gw.resolveProvider();
      expect(activeProvider.kind).toBe('openai');
      expect(gw.resolveModelForTier(activeProvider, 'REASONING')).toBe('deepseek-reasoner');
      expect(gw.resolveModelForTier(activeProvider, 'ECONOMICAL')).toBe('deepseek-chat');
      expect(gw.resolveModelForTier(activeProvider, 'VISION')).toBe('qwen-vl-max');

      const beforeCount = capturedRequests.length;
      const liveResp = await gw.complete({
        tier: 'REASONING',
        messages: [{ role: 'user', content: 'Hello stub' }],
      });
      expect(liveResp.provider).toBe('openai');
      expect(liveResp.model).toBe('deepseek-reasoner');
      expect(liveResp.content).toBe('OK');
      expect(liveResp.fallbackUsed).toBe(false);

      const sent = capturedRequests[beforeCount];
      expect(sent.url).toBe('/v1/chat/completions');
      expect(sent.headers.authorization).toBe('Bearer sk-live-stub-9999');
      expect(sent.headers['x-workspace-id']).toBe('finops-qa');
      expect(sent.body.model).toBe('deepseek-reasoner');

      // Hot-reload to an erroring endpoint with fallbackToLocal: false must propagate error.
      gw.applyRuntimeConfig({
        configId: 'cfg-err-01',
        name: 'Failing Gateway',
        providerKind: 'openai',
        baseUrl: `${stubBaseUrl}/server-error/v1`,
        apiKey: 'sk-err-key',
        models: { ECONOMICAL: 'err-model' },
        fallbackToLocal: false,
      });
      await expect(
        gw.complete({
          tier: 'ECONOMICAL',
          messages: [{ role: 'user', content: 'Trigger 500' }],
        })
      ).rejects.toThrow(/OpenAI provider error \(500\)/);

      // Hot-reload to an unauthenticated local Ollama-style endpoint (empty API key).
      gw.applyRuntimeConfig({
        configId: 'cfg-ollama-01',
        name: 'Ollama 本地',
        providerKind: 'openai',
        baseUrl: `${stubBaseUrl}/v1`,
        apiKey: '',
        models: { ECONOMICAL: 'qwen2.5:7b' },
        fallbackToLocal: true,
      });
      expect(gw.getActiveRuntimeMeta().hasApiKey).toBe(false);
      const ollamaBefore = capturedRequests.length;
      const ollamaResp = await gw.complete({
        tier: 'ECONOMICAL',
        messages: [{ role: 'user', content: 'Local Ollama probe' }],
      });
      expect(ollamaResp.provider).toBe('openai');
      expect(ollamaResp.model).toBe('qwen2.5:7b');
      expect(capturedRequests[ollamaBefore].headers.authorization).toBeUndefined();

      // Cleanly reset back to deterministic local-heuristic mode.
      gw.resetToLocalHeuristic();
      const resetProvider = gw.resolveProvider();
      expect(resetProvider.kind).toBe('local-heuristic');
      expect(gw.resolveModelForTier(resetProvider, 'REASONING')).toBe(
        'aqa-heuristic-reasoning-v1'
      );
      expect(gw.getBudget().maxTotalTokens).toBe(100_000);
      expect(gw.getActiveRuntimeMeta()).toEqual({
        hasApiKey: false,
        fallbackToLocal: true,
        providerKind: 'local-heuristic',
      });

      const localResp = await gw.complete({
        tier: 'REASONING',
        messages: [{ role: 'user', content: 'Verify reset mode' }],
      });
      expect(localResp.provider).toBe('local-heuristic');
      expect(localResp.fallbackUsed).toBe(true);
    });

    it('probes OpenAI-compatible endpoints via testOpenAICompatibleConnection with Chinese diagnostics', async () => {
      // 1. Success probe with trailing /chat/completions normalization and custom headers.
      const before = capturedRequests.length;
      const okRes = await testOpenAICompatibleConnection({
        baseUrl: `${stubBaseUrl}/v1/chat/completions/`,
        apiKey: 'sk-probe-1234',
        model: 'deepseek-chat',
        extraHeaders: { 'X-Probe-Client': 'aqa-console' },
        timeoutMs: 3_000,
      });

      expect(okRes.ok).toBe(true);
      expect(okRes.statusCode).toBe(200);
      expect(okRes.endpoint).toBe(`${stubBaseUrl}/v1/chat/completions`);
      expect(okRes.model).toBe('deepseek-chat');
      expect(okRes.replyPreview).toBe('OK');
      expect(okRes.latencyMs).toBeGreaterThanOrEqual(1);
      expect(okRes.message).toContain('连接成功');

      const probeReq = capturedRequests[before];
      expect(probeReq.headers.authorization).toBe('Bearer sk-probe-1234');
      expect(probeReq.headers['x-probe-client']).toBe('aqa-console');
      expect(probeReq.body).toEqual({
        model: 'deepseek-chat',
        messages: [{ role: 'user', content: '请仅回复 OK' }],
        max_tokens: 16,
        temperature: 0,
      });

      // 2. 401 unauthorized diagnostic.
      const authRes = await testOpenAICompatibleConnection({
        baseUrl: `${stubBaseUrl}/auth-fail/v1`,
        apiKey: 'sk-bad',
        model: 'gpt-4.1',
      });
      expect(authRes.ok).toBe(false);
      expect(authRes.statusCode).toBe(401);
      expect(authRes.message).toContain('鉴权失败 (HTTP 401)');

      // 3. 404 not found diagnostic.
      const notFoundRes = await testOpenAICompatibleConnection({
        baseUrl: `${stubBaseUrl}/wrong-prefix`,
        apiKey: 'sk-ok',
        model: 'missing-model',
      });
      expect(notFoundRes.ok).toBe(false);
      expect(notFoundRes.statusCode).toBe(404);
      expect(notFoundRes.message).toContain('接口地址或模型不存在 (HTTP 404)');

      // 4. 429 rate limit diagnostic.
      const rateLimitRes = await testOpenAICompatibleConnection({
        baseUrl: `${stubBaseUrl}/rate-limit/v1`,
        apiKey: 'sk-ok',
        model: 'gpt-4.1',
      });
      expect(rateLimitRes.ok).toBe(false);
      expect(rateLimitRes.statusCode).toBe(429);
      expect(rateLimitRes.message).toContain('触发限流或额度不足 (HTTP 429)');

      // 5. Timeout diagnostic against slow stub endpoint.
      const timeoutRes = await testOpenAICompatibleConnection({
        baseUrl: `${stubBaseUrl}/slow/v1`,
        apiKey: 'sk-ok',
        model: 'slow-model',
        timeoutMs: 120,
      });
      expect(timeoutRes.ok).toBe(false);
      expect(timeoutRes.message).toContain('连接超时');

      // 6. Unreachable port diagnostic (bind ephemeral port and close immediately).
      const tempServer = http.createServer();
      await new Promise<void>((resolve) => tempServer.listen(0, '127.0.0.1', () => resolve()));
      const closedPort = (tempServer.address() as AddressInfo).port;
      await new Promise<void>((resolve) => tempServer.close(() => resolve()));

      const refusedRes = await testOpenAICompatibleConnection({
        baseUrl: `http://127.0.0.1:${closedPort}/v1`,
        apiKey: 'sk-ok',
        model: 'gpt-4.1',
        timeoutMs: 2_000,
      });
      expect(refusedRes.ok).toBe(false);
      expect(refusedRes.message).toContain('无法连接目标地址');
    });

    it('extractJsonBlock strips DeepSeek <think>...</think> reasoning blocks before decoding JSON', () => {
      // Case 1: Closed <think> containing decoy JSON braces followed by fenced JSON.
      const withThinkAndFence =
        '<think>Consider candidate {"fake": 123} before deciding.</think>\n```json\n{"selectedIndices":[0,2],"reason":"高风险路由"}\n```';
      expect(JSON.parse(extractJsonBlock(withThinkAndFence))).toEqual({
        selectedIndices: [0, 2],
        reason: '高风险路由',
      });

      // Case 2: Multiple <think> blocks followed by bare JSON object.
      const multiThink =
        '<think>Step 1 {a:1}</think>\n<THINK>Step 2 [1,2]</THINK>\n{"summary":"无异常","findings":[]}';
      expect(JSON.parse(extractJsonBlock(multiThink))).toEqual({
        summary: '无异常',
        findings: [],
      });

      // Case 3: Orphan closing </think> tag when gateway omits opening tag.
      const orphanClose = 'internal chain-of-thought {"noise": true}\n</think>\n{"ok":true}';
      expect(JSON.parse(extractJsonBlock(orphanClose))).toEqual({ ok: true });
    });

    it('retries cleanly without response_format on HTTP 400, inspects reasoning_content, and reads exact upstream usage', async () => {
      const gw = createModelGateway({
        defaultProvider: 'local-heuristic',
        budget: { maxTotalTokens: 100_000 },
      });

      // Activate stub DeepSeek reasoning endpoint that rejects `response_format` with HTTP 400.
      gw.applyRuntimeConfig({
        configId: 'cfg-deepseek-v4',
        name: 'DeepSeek Reasoning Stub',
        providerKind: 'openai',
        baseUrl: `${stubBaseUrl}/deepseek-reasoning/v1`,
        apiKey: 'sk-ds-test-key',
        models: { REASONING: 'deepseek-v4-pro', ECONOMICAL: 'deepseek-v4-flash' },
        fallbackToLocal: false,
      });

      const AuditSchema = z.object({
        summary: z.string(),
        findings: z.array(
          z.object({
            kind: z.string(),
            severity: z.string(),
            confidence: z.number(),
          })
        ),
      });

      const beforeCount = capturedRequests.length;
      const { data, response } = await gw.completeJson(
        {
          tier: 'REASONING',
          taskHint: 'explore-semantic-audit',
          messages: [
            { role: 'system', content: 'Return JSON only.' },
            { role: 'user', content: 'Audit EXEC_LEADER page' },
          ],
        },
        AuditSchema
      );

      // Verify exactly two requests were issued: first with response_format (400), second without (200).
      expect(capturedRequests.length - beforeCount).toBe(2);
      expect(capturedRequests[beforeCount].body.response_format).toEqual({ type: 'json_object' });
      expect(capturedRequests[beforeCount + 1].body.response_format).toBeUndefined();

      // Verify <think> block was stripped cleanly and exact upstream usage tokens were preserved.
      expect(response.provider).toBe('openai');
      expect(response.model).toBe('deepseek-v4-pro');
      expect(response.fallbackUsed).toBe(false);
      expect(response.usage.promptTokens).toBe(321);
      expect(response.usage.completionTokens).toBe(89);
      expect(response.usage.totalTokens).toBe(410);
      expect(data.summary).toBe('发现只读角色可见系统管理菜单');
      expect(data.findings).toHaveLength(1);
      expect(data.findings[0].kind).toBe('RBAC_VIOLATION');

      // Verify reasoning_content fallback when `choice.message.content` is null.
      const reasoningOnlyProvider = new OpenAICompatibleProvider({
        apiKey: 'sk-ds-reason',
        baseUrl: `${stubBaseUrl}/reasoning-content-only/v1`,
        models: { ECONOMICAL: 'deepseek-reasoner' },
      });
      const rcResp = await reasoningOnlyProvider.complete(
        {
          tier: 'ECONOMICAL',
          messages: [{ role: 'user', content: 'Select next actions' }],
        },
        'deepseek-reasoner'
      );
      expect(JSON.parse(rcResp.content)).toEqual({
        selectedIndices: [1, 2],
        reason: '优先探测权限管理页面',
      });
      expect(rcResp.usage.promptTokens).toBe(150);
      expect(rcResp.usage.completionTokens).toBe(42);
      expect(rcResp.usage.totalTokens).toBe(192);
    });
  });
});
