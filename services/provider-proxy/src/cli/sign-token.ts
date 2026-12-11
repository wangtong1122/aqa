/**
 * 手工签发任务 token（本地调试用）：
 *   npm run sign-token -- --tid t1 --prj demo --wf case_design --mdl glm-5.1 --ttl 3600
 *
 * 密钥读取顺序：--secret-env 指定的环境变量 > 配置文件 proxy.task_token_secret_env > AQA_TASK_TOKEN_SECRET。
 */
import { readFileSync } from "node:fs";
import { parseArgs } from "node:util";
import { parse as parseYaml } from "yaml";
import { resolveConfigPath } from "../config.js";
import { signTaskToken, type TaskTokenPayload } from "../task-token.js";

function secretEnvFromConfig(): string | undefined {
  try {
    const raw = parseYaml(readFileSync(resolveConfigPath(process.env), "utf8")) as {
      proxy?: { task_token_secret_env?: unknown };
    };
    const name = raw?.proxy?.task_token_secret_env;
    return typeof name === "string" && name.trim() ? name.trim() : undefined;
  } catch {
    return undefined;
  }
}

function main() {
  const { values } = parseArgs({
    options: {
      tid: { type: "string" },
      prj: { type: "string", default: "" },
      wf: { type: "string", default: "" },
      mdl: { type: "string" },
      ttl: { type: "string", default: "3600" },
      "secret-env": { type: "string" },
      json: { type: "boolean", default: false },
      help: { type: "boolean", short: "h", default: false },
    },
    strict: true,
  });

  if (values.help || !values.tid) {
    process.stderr.write(
      "用法: npm run sign-token -- --tid <任务ID> [--prj <项目>] [--wf <工作流>] [--mdl <模型别名>] [--ttl <秒，默认3600>] [--secret-env <环境变量名>] [--json]\n"
    );
    process.exitCode = values.help ? 0 : 2;
    return;
  }

  const ttl = Number(values.ttl);
  if (!Number.isInteger(ttl) || ttl <= 0) {
    process.stderr.write(`--ttl 必须是正整数秒：${values.ttl}\n`);
    process.exitCode = 2;
    return;
  }

  const secretEnv = values["secret-env"] || secretEnvFromConfig() || "AQA_TASK_TOKEN_SECRET";
  const secret = process.env[secretEnv];
  if (!secret || secret.length < 32) {
    process.stderr.write(`环境变量 ${secretEnv} 未设置或长度不足 32 字符\n`);
    process.exitCode = 1;
    return;
  }

  const payload: TaskTokenPayload = {
    tid: values.tid,
    prj: values.prj ?? "",
    wf: values.wf ?? "",
    ...(values.mdl ? { mdl: values.mdl } : {}),
    exp: Math.floor(Date.now() / 1000) + ttl,
  };
  const token = signTaskToken(payload, secret);
  process.stdout.write(values.json ? `${JSON.stringify({ token, payload })}\n` : `${token}\n`);
}

main();
