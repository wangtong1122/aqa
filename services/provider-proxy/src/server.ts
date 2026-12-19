/**
 * Provider Proxy 进程入口：加载并校验配置（失败即退出），启动 HTTP 服务，处理优雅退出。
 */
import { ConfigError, loadConfig } from "./config.js";
import { openModelDatabase } from "./database.js";
import { createLogger, type LogLevel } from "./logger.js";
import { createProxyApp, createProxyContext } from "./proxy.js";

const logger = createLogger({ level: (process.env.AQA_LOG_LEVEL as LogLevel | undefined) ?? "info" });

async function main() {
  let database: ReturnType<typeof openModelDatabase> | undefined;
  let app: ReturnType<typeof createProxyApp>;
  let loaded: ReturnType<typeof loadConfig>;
  try {
    if (process.env.AQA_PROXY_CONFIG_SOURCE === "file") {
      loaded = loadConfig(process.env);
    } else {
      database = openModelDatabase(process.env);
      loaded = await database.load();
    }
    const ctx = createProxyContext(loaded, process.env, logger);
    ctx.loadModels = database?.load;
    app = createProxyApp(ctx);
  } catch (error) {
    logger.error(error instanceof ConfigError ? "配置校验失败，拒绝启动" : "启动失败", {
      error: error instanceof Error ? error.message : String(error),
    });
    await database?.close();
    process.exitCode = 1;
    return;
  }

  for (const warning of loaded.warnings) {
    logger.warn(warning);
  }
  if (loaded.source.endsWith("models.example.yaml")) {
    logger.warn("未找到 config/models.yaml，已回退使用 models.example.yaml（仅限非生产环境）", {
      config: loaded.source,
    });
  }

  app.server.on("error", (error) => {
    logger.error("HTTP 服务异常", { error: error.message });
    process.exit(1);
  });

  app.server.listen(loaded.port, loaded.host, () => {
    logger.info("provider proxy 已启动", {
      host: loaded.host,
      port: loaded.port,
      config: loaded.source,
      models: Object.keys(loaded.config.models),
      usage_log: loaded.usageLogPath,
      trace_enabled: loaded.trace.enabled,
      trace_dir: loaded.trace.enabled ? loaded.trace.dir : undefined,
      allow_unauthenticated: loaded.allowUnauthenticated,
    });
  });

  let shuttingDown = false;
  const shutdown = (signal: string) => {
    if (shuttingDown) return;
    shuttingDown = true;
    logger.info("收到退出信号，停止接收新连接", { signal });
    app.server.close();
    app.server.closeIdleConnections();
    const force = setTimeout(() => {
      logger.warn("等待进行中请求超时，强制退出");
      app.server.closeAllConnections();
      process.exit(0);
    }, 15_000);
    force.unref();
    void app.idle().then(async () => {
      await database?.close();
      logger.info("已退出");
      process.exit(0);
    });
  };
  process.on("SIGTERM", () => shutdown("SIGTERM"));
  process.on("SIGINT", () => shutdown("SIGINT"));
}

void main();
