import {test} from "node:test";
import {strict as assert} from "node:assert";
import {reserveModel} from "../src/limits.js";
import {spawnSync} from "node:child_process";

test("local deployments need no external limit service",async()=>{
  const release=await reserveModel({},"demo",1000);
  assert.ok(release);
  await release();
});

test("independent model quotas and release across requests",{skip:!process.env.AQA_TEST_REDIS_URL},()=>{
  const run=spawnSync(process.execPath,["--import","tsx","--input-type=module","-e",`
    import {reserveModel} from "./src/limits.ts";
    import assert from "node:assert/strict";
    const env={AQA_PREFIX:"aqa_test_"+process.pid,AQA_REDIS_URL:process.env.AQA_TEST_REDIS_URL,AQA_MODEL_LIMITS:'{"*":1}'};
    const a=await reserveModel(env,"A",2000);
    assert.ok(a);
    assert.equal(await reserveModel(env,"A",2000),null);
    const b=await reserveModel(env,"B",2000);
    assert.ok(b);
    await a(); await b();
    const c=await reserveModel(env,"A",2000);
    assert.ok(c);
    await c();
    process.exit(0);
  `],{timeout:10000});
  assert.equal(run.status,0,run.stderr.toString());
});
