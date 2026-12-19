import { randomUUID } from "node:crypto";
import { createClient } from "redis";
import type { Env } from "./config.js";

// Redis 服务端时钟可避免代理副本之间的时间偏差。每个请求独占一个成员，退出异常后自动过期。
const acquire = `
local ts = redis.call('TIME')
local now = ts[1]*1000 + math.floor(ts[2]/1000)
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
if redis.call('ZCARD',KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('ZADD',KEYS[1],now+tonumber(ARGV[2]),ARGV[3])
redis.call('PEXPIRE',KEYS[1],ARGV[2])
return 1`;

type Client = ReturnType<typeof createClient>;
let connecting: Promise<Client> | undefined;
async function connection(url:string) {
  // 首次并发请求共用一次连接尝试。连接失败后清空 Promise，让下一次请求可以重新连接。
  if (!connecting) {
    const client = createClient({url, socket:{connectTimeout:1000,reconnectStrategy:false}, disableOfflineQueue:true});
    client.on("error",()=>{ /* 连接状态由下一个请求检查，避免日志输出连接参数。 */ });
    connecting=client.connect().then(()=>client).catch(error=>{connecting=undefined;throw error});
  }
  const client=await connecting;
  if(!client.isReady) {
    connecting=undefined;
    throw new Error("Redis unavailable");
  }
  return client;
}

export async function reserveModel(env:Env, alias:string, timeoutMs:number) {
  // 未启用 Redis 时仍返回可调用的释放函数。只有明确超额才返回 null，服务异常则向上传递。
  if(!env.AQA_REDIS_URL) return async ()=>{};
  const limits=JSON.parse(env.AQA_MODEL_LIMITS || '{"*":8}') as Record<string,number>;
  const limit=Object.hasOwn(limits,alias) ? limits[alias] : limits["*"] ?? 8;
  if(!Number.isSafeInteger(limit)||limit<1) throw new Error("Invalid model concurrency");
  const client=await connection(env.AQA_REDIS_URL);
  const key=(env.AQA_PREFIX || "aqa_dev")+":inflight:"+alias;
  const token=randomUUID();
  // 租期略长于转发超时，给取消和收尾留出时间。释放时只删除本次请求的成员。
  const accepted=await client.eval(acquire,{keys:[key],arguments:[String(limit),String(timeoutMs+5000),token]});
  if(accepted!==1) return null;
  return async ()=>{await client.zRem(key,token).catch(()=>{});};
}
