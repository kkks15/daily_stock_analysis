import {test} from "node:test";
import assert from "node:assert/strict";
import {createCipheriv, createHash, randomBytes} from "node:crypto";
import worker, {Watchlist, execute, command} from "../scripts/feishu-watchlist.mjs";

const env = {FEISHU_APP_ID: "app", FEISHU_CHAT_ID: "group", FEISHU_OWNER_OPEN_ID: "owner",
  FEISHU_ENCRYPT_KEY: randomBytes(24).toString("hex"), FEISHU_VERIFICATION_TOKEN: "test",
  FEISHU_APP_SECRET: "test", GH_TOKEN: "fake", GH_REPO: "test/repo"};
const event = () => ({schema: "2.0", header: {app_id: "app", event_type: "im.message.receive_v1"},
  event: {sender: {sender_type: "user", sender_id: {open_id: "owner"}},
    message: {message_id: "om_example", chat_id: "group", chat_type: "group", message_type: "text",
      create_time: String(Date.now()), mentions: [{key: "@_user_1"}],
      content: JSON.stringify({text: "@_user_1 查看自选"})}}});

function request(body, signed = true) {
  const iv = randomBytes(16);
  const digest = data => createHash("sha256").update(data).digest();
  const cipher = createCipheriv("aes-256-cbc", digest(env.FEISHU_ENCRYPT_KEY), iv);
  const raw = JSON.stringify({encrypt: Buffer.concat([iv, cipher.update(JSON.stringify(body)), cipher.final()]).toString("base64")});
  const stamp = String(Math.floor(Date.now() / 1000));
  const headers = signed ? {"X-Lark-Request-Timestamp":stamp, "X-Lark-Request-Nonce":"abc",
    "X-Lark-Signature":digest(stamp + "abc" + env.FEISHU_ENCRYPT_KEY + raw).toString("hex")} : {};
  return new Request("https://example.org/feishu", {method: "POST", headers, body: raw});
}

test("encrypted verification challenge and required event signature", async () => {
  const challenge = {type: "url_verification", token: "test", challenge: "xyz"};
  assert.deepEqual(await (await worker.fetch(request(challenge, false), env)).json(), {challenge:"xyz"});
  assert.equal((await worker.fetch(request({...challenge, token:"wrong"}, false), env)).status, 403);
  assert.equal((await worker.fetch(request(event(), false), env)).status, 403);
  const forged = request(event());
  forged.headers.set("X-Lark-Signature", "bad");
  assert.equal((await worker.fetch(forged, env)).status, 403);
  assert.equal((await worker.fetch(request(event()), {...env, FEISHU_APP_ID:"other"})).status, 403);
});

test("only owner in the configured group can issue fresh mentions", () => {
  assert.equal(command(event(), env).text, "查看自选");
  for (const value of [{FEISHU_OWNER_OPEN_ID:"other"}, {FEISHU_CHAT_ID:"other"}, {FEISHU_CHAT_ID:""}]) {
    assert.equal(command(event(), {...env,...value}), undefined);
  }
  for (const value of [{chat_type:"p2p"}, {mentions:[]}, {create_time:"1000000000000"}, {message_type:"file"}]) {
    const body = event();
    Object.assign(body.event.message, value);
    assert.equal(command(body, env), undefined);
  }
});

test("CRUD, limits, idempotency and separate manual dispatch", async t => {
  const calls = [];
  let value = "000001,000002";
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push([url,init.method]);
    if (init.method === "GET") return Response.json({value});
    const body = JSON.parse(init.body);
    if (init.method === "PATCH") value = body.value;
    else assert.deepEqual(body, {ref:"main", inputs:{mode:"stocks-only", force_run:true, brief_codes:"600519"}});
    return new Response(null, {status:204});
  });
  assert.match(await execute("查看", env), /000001、000002/);
  await execute("增加 000001，000003", env);
  assert.equal(value, "000001,000002,000003");
  assert.match(await execute("添加 000004 000005 000006", env), /最多/);
  await execute("删除 000001,000002,000003", env);
  assert.equal(value, "[]");
  await execute("增加000005", env);
  await execute("立即分析 600519", env);
  assert.equal(value, "000005");
  assert.match(calls.at(-1)[0], /00-daily-analysis.yml\/dispatches$/);
  const before = calls.length;
  for (const bad of ["添加 123", "删除 000001;ls", "分析", "分析 $(echo)"]) await execute(bad, env);
  assert.equal(calls.length, before);
});

test("a valid duplicated signed event is handled once", async t => {
  const storage = new Map();
  const handler = new Watchlist({storage:{get:k=>storage.get(k), put:(k,v)=>storage.set(k,v)},
    blockConcurrencyWhile:fn=>fn()}, env);
  let replies = 0, reads = 0;
  t.mock.method(globalThis, "fetch", async url => {
    if (url.endsWith("STOCK_LIST")) {reads++; return Response.json({value:"000001"});}
    if (url.endsWith("/reply")) replies++;
    return Response.json({code:0, tenant_access_token:"test"});
  });
  const config = {...env, WATCHLIST:{idFromName:()=>1, get:()=>({fetch:(url,opts)=>handler.fetch(new Request(url,opts))})}};
  for (let i=0; i<2; i++) {
    let done;
    const response = await worker.fetch(request(event()), config, {waitUntil:p=>{done=p;}});
    assert.equal(response.status, 200);
    await done;
  }
  assert.equal(reads,1);
  assert.equal(replies,1);
});
