import { readFileSync } from "node:fs";
import { createPool, type PoolOptions, type RowDataPacket } from "mysql2/promise";
import { buildLoadedConfig, ConfigError, type Env, type LoadedConfig } from "./config.js";
import { mysqlRecorder } from "./recorder.js";

function databaseConnection(env: Env): PoolOptions {
  const dsn = env.AQA_PROXY_DATABASE_URL?.trim() || (!env.AQA_DATABASE_HOST && env.AQA_DATABASE_URL?.trim());
  if (!dsn) {
    for (const name of ["HOST", "PORT", "NAME", "USERNAME", "PASSWORD"]) {
      if (!env["AQA_DATABASE_" + name]?.trim()) throw new ConfigError("缺少 AQA_DATABASE_" + name);
    }
    const port = Number(env.AQA_DATABASE_PORT);
    if (!/^\d+$/.test(env.AQA_DATABASE_PORT!) || port < 1 || port > 65535) {
      throw new ConfigError("AQA_DATABASE_PORT 端口无效");
    }
    return {
      host: env.AQA_DATABASE_HOST,
      port,
      user: env.AQA_DATABASE_USERNAME,
      password: env.AQA_DATABASE_PASSWORD,
      database: env.AQA_DATABASE_NAME,
    };
  }
  let url: URL;
  try {
    url = new URL(dsn);
  } catch {
    throw new ConfigError("平台数据库连接地址无效");
  }
  if (!["mysql:", "mysql+pymysql:"].includes(url.protocol) || !url.hostname || url.pathname.length <= 1) {
    throw new ConfigError("模型配置需要 MySQL 平台库");
  }
  const ca = url.searchParams.get("ssl_ca");
  return {
    host: url.hostname.replace(/^\[|\]$/g, ""),
    port: Number(url.port || 3306),
    user: decodeURIComponent(url.username),
    password: decodeURIComponent(url.password),
    database: decodeURIComponent(url.pathname.slice(1)),
    ssl: ca ? { ca: readFileSync(ca), rejectUnauthorized: true } : undefined,
  };
}

export function databaseOptions(env: Env): PoolOptions {
  return {
    ...databaseConnection(env),
    charset: "utf8mb4",
    connectTimeout: 5000,
    connectionLimit: 4,
    queueLimit: 100,
  };
}

/** 读取一次完整快照。只复用相同内容的校验结果，查询失败时不使用过期密钥。 */
export function databaseLoader(env: Env, read: () => Promise<string | undefined>) {
  let previous: { json: string; loaded: LoadedConfig } | undefined;
  return async (): Promise<LoadedConfig> => {
    const stored = await read();
    // 仅缺少 global 行表示尚未配置，连接异常和无效 JSON 仍然报错。
    const json = stored === undefined ? '{"providers":{},"models":{}}' : stored;
    // 每次加载都读取当前配置，只有原始内容相同才复用解析结果。新配置校验通过后再替换缓存。
    if (previous?.json === json) return previous.loaded;
    let raw: unknown;
    try {
      raw = JSON.parse(json);
    } catch {
      throw new ConfigError("model_configs 中的 JSON 无效");
    }
    const loaded = buildLoadedConfig(raw, env, "mysql:model_configs");
    previous = { json, loaded };
    return loaded;
  };
}

export function openModelDatabase(env: Env) {
  const pool = createPool(databaseOptions(env));
  const load = databaseLoader(env, async () => {
    const [rows] = await pool.query<RowDataPacket[]>({
      sql: "SELECT config_json FROM model_configs WHERE scope = 'global'",
      timeout: 5000,
    });
    return rows[0]?.config_json;
  });
  return { load, recorder: mysqlRecorder(pool), close: () => pool.end() };
}
