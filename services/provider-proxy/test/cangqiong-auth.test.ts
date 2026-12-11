// 移植自 data-agent/apps/api/test/cangqiong-openai-auth.test.ts。
// 差异：数据回流头改由参数传入原始值（此处使用 data-agent 原常量的原始值以保持断言不变）。
import { strict as assert } from "node:assert";
import test from "node:test";
import {
  buildCangqiongCsid,
  buildCangqiongOpenAIHeaders,
  encodeCangqiongDataReturnHeaders,
} from "../src/cangqiong-auth.js";

const dataAgentDataReturnHeaders = {
  x_systemname: "集中运营平台",
  x_ai_domain: "经营管理领域",
  x_ai_industry: "供应链领域",
  x_ai_scene_name: "采购目录管理",
  x_source: "business",
  x_category: "universal_domain_multi_round",
};

test("buildCangqiongOpenAIHeaders builds the applied Cangqiong Authorization payload", () => {
  const uuid = "6746bacef80647f5bb135157fbb39876";
  const appId = "nlzxglfx";
  const upstreamUrl = "http://10.20.9.52:9050/groupaceBwaXq/api/v1/qwen3/chat/completions";
  const { csid, headers } = buildCangqiongOpenAIHeaders(
    {
      appId,
      authorizationPrefix: "none",
      dataReturnHeaders: dataAgentDataReturnHeaders,
    },
    upstreamUrl,
    () => uuid,
    () => new Date("2026-07-03T09:25:03.000Z")
  );

  assert.equal(csid, "nlzxglfx202607031725036746bacef80647f5bb135157fbb39876");
  assert.deepEqual(
    {
      x_systemname: headers.x_systemname,
      x_ai_domain: headers.x_ai_domain,
      x_ai_industry: headers.x_ai_industry,
      x_ai_scene_name: headers.x_ai_scene_name,
      x_source: headers.x_source,
      x_category: headers.x_category,
    },
    {
      x_systemname: "6ZuG5Lit6L+Q6JCl5bmz5Y+w",
      x_ai_domain: "57uP6JCl566h55CG6aKG5Z+f",
      x_ai_industry: "5L6b5bqU6ZO+6aKG5Z+f",
      x_ai_scene_name: "6YeH6LSt55uu5b2V566h55CG",
      x_source: "YnVzaW5lc3M=",
      x_category: "dW5pdmVyc2FsX2RvbWFpbl9tdWx0aV9yb3VuZA==",
    }
  );
  assert.equal(
    headers.Authorization,
    Buffer.from(JSON.stringify({ csid, appid: appId }), "utf8").toString("base64")
  );

  const payload = JSON.parse(Buffer.from(headers.Authorization!, "base64").toString("utf8"));
  assert.deepEqual(payload, { appid: appId, csid });
});

test("buildCangqiongCsid falls back to raw Authorization when configured", () => {
  const { headers } = buildCangqiongOpenAIHeaders(
    {
      appId: "app2",
      authorizationPrefix: "none",
    },
    "https://example.com/chat/completions",
    () => "abcdef"
  );

  assert.ok(!headers.Authorization!.startsWith("Bearer "));
});

test("buildCangqiongOpenAIHeaders adds Bearer prefix when authorizationPrefix=bearer", () => {
  const { headers } = buildCangqiongOpenAIHeaders(
    { appId: "app2", authorizationPrefix: "bearer" },
    "https://example.com/chat/completions",
    () => "abcdef"
  );
  assert.ok(headers.Authorization!.startsWith("Bearer "));
});

test("buildCangqiongCsid uses China timestamp and a normalized request id", () => {
  const csid = buildCangqiongCsid(
    "app3",
    "https://example.com/very-long-capability-name/chat/completions",
    "abc-def",
    new Date("2026-07-03T09:25:03.000Z")
  );

  assert.equal(csid, "app320260703172503abcdef00000000000000000000000000");
});

test("encodeCangqiongDataReturnHeaders base64-encodes raw UTF-8 values from config", () => {
  assert.deepEqual(encodeCangqiongDataReturnHeaders({ x_ai_scene_name: "智能测试", x_source: "business" }), {
    x_ai_scene_name: Buffer.from("智能测试", "utf8").toString("base64"),
    x_source: "YnVzaW5lc3M=",
  });
});
