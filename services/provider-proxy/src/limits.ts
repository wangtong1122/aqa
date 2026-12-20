import { randomUUID } from "node:crypto";
import { createClient, createCluster } from "redis";
import { ConfigError, type Env } from "./config.js";

// Redis 服务端时钟可避免代理副本之间的时间偏差。每个请求独占一个成员，退出异常后自动过期。
const acquire = `
local ts = redis.call('TIME')
local now = ts[1]*1000 + math.floor(ts[2]/1000)
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
if redis.call('ZCARD',KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('ZADD',KEYS[1],now+tonumber(ARGV[2]),ARGV[3])
redis.call('PEXPIRE',KEYS[1],ARGV[2])
return 1`;

function endpoint(host: string, rawPort: string) {
  const port = Number(rawPort);
  if (!host || /[\s/@]/.test(host) || !/^\d+$/.test(rawPort) || port < 1 || port > 65535) {
    throw new ConfigError("Redis 需要有效的 host 和 port");
  }
  return { host: host.replace(/^\[|\]$/g, ""), port };
}

function redisFactory(env: Env) {
  const password = env.AQA_REDIS_PASSWORD;
  if (!password?.trim()) throw new ConfigError("缺少 AQA_REDIS_PASSWORD");
  const raw = env.AQA_REDIS_TIMEOUT ?? "3s";
  if (!/^[1-9]\d*s$/.test(raw)) throw new ConfigError("AQA_REDIS_TIMEOUT 应为正整数秒，例如 3s");
  const timeout = Number(raw.slice(0, -1)) * 1000;
  const socket = { connectTimeout: timeout, reconnectStrategy: false as const };
  const defaults = { password, disableOfflineQueue: true, socket };
  const commandOptions = { timeout };
  const nodes = env.AQA_REDIS_CLUSTER_NODES?.trim();
  if (nodes) {
    if (env.AQA_REDIS_HOST || env.AQA_REDIS_PORT) {
      throw new ConfigError("AQA_REDIS_CLUSTER_NODES 与单入口 HOST、PORT 不能同时配置");
    }
    const rootNodes = nodes.split(",").map((entry) => {
      const node = entry.trim();
      const i = node.lastIndexOf(":");
      if (i < 1) throw new ConfigError("AQA_REDIS_CLUSTER_NODES 需要逗号分隔的 host:port");
      return { socket: endpoint(node.slice(0, i), node.slice(i + 1)) };
    });
    return () => createCluster({ rootNodes, defaults, commandOptions });
  }
  const address = endpoint(env.AQA_REDIS_HOST ?? "", env.AQA_REDIS_PORT ?? "");
  return () => createClient({ ...defaults, socket: { ...socket, ...address }, commandOptions });
}

export function createModelLimiter(env: Env) {
  const create = redisFactory(env);
  const prefix = env.AQA_PREFIX;
  if (!prefix?.trim()) throw new ConfigError("缺少 AQA_PREFIX");
  let limits: Record<string, number>;
  try {
    limits = JSON.parse(env.AQA_MODEL_LIMITS ?? '{"*":8}');
    if (!limits || typeof limits !== "object" || Array.isArray(limits) ||
        Object.values(limits).some((limit) => !Number.isSafeInteger(limit) || limit < 1)) {
      throw new Error();
    }
  } catch {
    throw new ConfigError("AQA_MODEL_LIMITS 必须是模型别名到正整数的 JSON 对象");
  }

  type Client = ReturnType<typeof create>;
  let connecting: Promise<Client> | undefined;

  // 并发请求共用连接。连接失败后允许下一次请求重试，当前请求由代理返回 503。
  async function connect() {
    const client = create();
    client.on("error", () => { /* 避免在日志中打印连接参数 */ });
    try {
      await client.connect();
      return client;
    } catch (error) {
      connecting = undefined;
      throw error;
    }
  }

  async function execute<T>(operation: (client: Client) => Promise<T>) {
    const pending = connecting ??= connect();
    const client = await pending;
    try {
      return await operation(client);
    } catch (error) {
      if (connecting === pending) {
        connecting = undefined;
        if (client.isOpen) client.destroy();
      }
      throw error;
    }
  }

  return {
    async ready() {
      await execute((client) => client.ping());
    },
    async reserve(alias: string, timeoutMs: number) {
      const limit = Object.hasOwn(limits, alias) ? limits[alias] : limits["*"] ?? 8;
      const key = prefix + ":inflight:" + alias;
      const token = randomUUID();
      const accepted = await execute((client) => client.eval(acquire, {
        keys: [key], arguments: [String(limit), String(timeoutMs + 5000), token],
      }));
      if (accepted !== 1) return null;
      return async () => {
        // 释放失败时由租期回收，已完成的上游请求无需重试。
        await execute((client) => client.zRem(key, token)).catch(() => {});
      };
    },
    async close() {
      const client = await connecting;
      connecting = undefined;
      if (client?.isOpen) client.destroy();
    },
  };
}

export type ModelLimiter = ReturnType<typeof createModelLimiter>;
