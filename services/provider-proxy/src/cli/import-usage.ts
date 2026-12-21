/** 一次性搬迁旧代理日志。仅显式执行时读文件，不改动原始日志。 */
import { createReadStream } from "node:fs";
import { createInterface } from "node:readline";
import { createPool, type ResultSetHeader } from "mysql2/promise";
import { databaseOptions } from "../database.js";
import { mysqlRecorder } from "../recorder.js";
import { redactData } from "../redact.js";

async function main() {
  const [usagePath, ...tracePaths] = process.argv.slice(2);
  if (!usagePath) throw new Error("用法: import-usage.js <usage.jsonl> [trace.jsonl ...]");
  const pool = createPool(databaseOptions(process.env));
  const recorder = mysqlRecorder(pool);
  try {
    for (const file of [usagePath, ...tracePaths]) {
      const lines = createInterface({ input: createReadStream(file), crlfDelay: Infinity });
      let line = 0, written = 0, skipped = 0;
      for await (const raw of lines) {
        line++;
        if (!raw.trim()) continue;
        try {
          const row = JSON.parse(raw);
          if (!row.request_id || typeof row.request_id !== "string") throw new Error();
          if (file === usagePath) {
            await recorder.record(row);
          } else {
            const [result] = await pool.execute<ResultSetHeader>(
              "UPDATE model_requests SET trace = ? WHERE request_id = ? AND trace IS NULL",
              [JSON.stringify(redactData(row)), row.request_id]
            );
            if (!result.affectedRows) {
              skipped++;
              continue;
            }
          }
          written++;
        } catch (error) {
          const code = (error as { code?: string })?.code;
          if (code === "ER_DUP_ENTRY") {
            skipped++;
            continue;
          }
          // 驱动异常可能含 SQL 和请求片段，只报告位置和错误码。
          throw new Error(`${file} 第 ${line} 行导入失败（${code ?? "记录格式无效"}），修复后可重跑`);
        }
      }
      console.log(`${file} 写入 ${written} 条，跳过 ${skipped} 条`);
    }
  } finally {
    await pool.end();
  }
}

main().catch((error) => {
  console.error(error.message);
  process.exitCode = 1;
});
