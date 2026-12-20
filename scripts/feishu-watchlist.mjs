/**
 * Cloudflare Worker for one Feishu group and one owner. Requires an encrypted
 * Feishu event subscription, a SQLite Durable Object and the Worker secrets
 * listed in wrangler.jsonc. The existing report webhook stays in GitHub.
 */
const encode = value => new TextEncoder().encode(value);
const sha256 = value => crypto.subtle.digest("SHA-256", encode(value));
const hex = bytes => Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
const help = "请 @机器人 后输入 查看自选、增加 000001、删除 000001 或 立即分析 000001。最多 5 只，多个六位代码用空格或逗号分隔。临时分析不改变名单。";

async function decode(request, env) {
  const raw = await request.text();
  if (raw.length > 65536 || !env.FEISHU_ENCRYPT_KEY || !env.FEISHU_VERIFICATION_TOKEN) throw Error();
  const encrypted = JSON.parse(raw).encrypt;
  if (!encrypted) throw Error();
  const stamp = request.headers.get("X-Lark-Request-Timestamp");
  const nonce = request.headers.get("X-Lark-Request-Nonce");
  const signature = request.headers.get("X-Lark-Signature");
  if (signature || stamp || nonce) {
    if (!nonce || !/^\d{10}$/.test(stamp) || Math.abs(Date.now() / 1000 - Number(stamp)) > 300) throw Error();
    const expected = hex(await sha256(stamp + nonce + env.FEISHU_ENCRYPT_KEY + raw));
    if (signature !== expected) throw Error();
  }
  const data = Uint8Array.from(atob(encrypted), c => c.charCodeAt(0));
  const key = await crypto.subtle.importKey("raw", await sha256(env.FEISHU_ENCRYPT_KEY), "AES-CBC", false, ["decrypt"]);
  const clear = await crypto.subtle.decrypt({name: "AES-CBC", iv: data.slice(0, 16)}, key, data.slice(16));
  const body = JSON.parse(new TextDecoder().decode(clear));
  if (body.type === "url_verification" && body.token === env.FEISHU_VERIFICATION_TOKEN) return body;
  if (!signature || body.schema !== "2.0" || !env.FEISHU_APP_ID || body.header.app_id !== env.FEISHU_APP_ID ||
      (body.header.token != null && body.header.token !== env.FEISHU_VERIFICATION_TOKEN)) throw Error();
  return body;
}

export function command(body, env) {
  if (body.header?.event_type !== "im.message.receive_v1") return;
  const {sender, message} = body.event || {};
  if (!env.FEISHU_CHAT_ID || !env.FEISHU_OWNER_OPEN_ID ||
      sender?.sender_type !== "user" || sender.sender_id?.open_id !== env.FEISHU_OWNER_OPEN_ID ||
      message?.chat_type !== "group" || message.chat_id !== env.FEISHU_CHAT_ID ||
      message.message_type !== "text" || !/^om_[\w-]+$/.test(message.message_id) ||
      !/^\d{13}$/.test(message.create_time) || Math.abs(Date.now() - Number(message.create_time)) > 300000) return;
  // Subscribe only to im:message.group_at_msg:readonly. Never grant full chat history.
  const text = JSON.parse(message.content).text.trim();
  const mention = message.mentions?.[0]?.key;
  if (!mention || !text.startsWith(mention)) return;
  return {id: message.message_id, text: text.slice(mention.length).trim().replace(/^\//, "")};
}

function parse(raw) {
  const list = [...new Set(raw.trim().split(/[\s，,]+/))];
  if (list.length <= 5 && list.every(x => /^\d{6}$/.test(x))) return list;
}

async function api(url, method, headers, data) {
  const response = await fetch(url, {
    method, redirect: "error", headers: {"Content-Type": "application/json", ...headers},
    body: data && JSON.stringify(data), signal: AbortSignal.timeout(5500),
  });
  if (!response.ok) throw Error("Remote request failed");
  return response;
}

export async function execute(text, env) {
  const match = /^(增加|添加|删除|立即分析|分析)\s*(.*)$/.exec(text);
  const args = match && parse(match[2]);
  const view = /^(查看|查看自选股?|自选股?|查看股票代码|列表)$/.test(text);
  if (!view && !args) return help;
  if (!env.GH_TOKEN || !/^[\w.-]+\/[\w.-]+$/.test(env.GH_REPO)) throw Error();
  const github = (path, method = "GET", data) =>
    api("https://api.github.com/repos/" + env.GH_REPO + "/actions/" + path, method,
        {Authorization: "Bearer " + env.GH_TOKEN, "User-Agent": "Feishu-Watchlist"}, data);
  if (match?.[1].endsWith("分析")) {
    await github("workflows/00-daily-analysis.yml/dispatches", "POST", {
      ref: "main", inputs: {mode: "stocks-only", force_run: true, brief_codes: args.join(",")},
    });
    return "已提交临时分析 " + args.join("、") + "。报告由原机器人推送，超额时仅发行情摘要。";
  }
  const path = "variables/STOCK_LIST";
  const {value} = await (await github(path)).json();
  const current = value === "[]" ? [] : parse(value);
  if (!current) return "原名单格式异常，未修改。请检查 GitHub 的 STOCK_LIST 变量。";
  const next = view ? current : match[1] === "删除" ? current.filter(x => !args.includes(x)) :
    [...new Set([...current, ...args])];
  if (next.length > 5) return "自选股最多 5 只。请先删除再添加，本次未修改。";
  const csv = next.join(",") || "[]";
  if (!view && next.join(",") !== current.join(",")) {
    await github(path, "PATCH", {name: "STOCK_LIST", value: csv});
  }
  return "当前自选股（" + next.length + "/5） " + (next.join("、") || "无，定时只分析大盘");
}

async function reply(id, text, env) {
  const base = "https://open.feishu.cn/open-apis/";
  const auth = await (await api(base + "auth/v3/tenant_access_token/internal", "POST", {}, {
    app_id: env.FEISHU_APP_ID, app_secret: env.FEISHU_APP_SECRET,
  })).json();
  if (auth.code !== 0 || !auth.tenant_access_token) throw Error();
  const response = await api(base + "im/v1/messages/" + id + "/reply", "POST",
    {Authorization: "Bearer " + auth.tenant_access_token},
    {msg_type: "text", content: JSON.stringify({text})});
  if ((await response.json()).code !== 0) throw Error();
}

export class Watchlist {
  constructor(state, env) {
    this.state = state;
    this.env = env;
  }

  async fetch(request) {
    const {id, text} = await request.json();
    const result = await this.state.blockConcurrencyWhile(async () => {
      const storage = this.state.storage;
      const recent = (await storage.get("recent") || []).filter(row => row.at > Date.now() - 660000);
      if (recent.some(row => row.id === id)) return;
      if (recent.length >= 200) return "操作过于频繁，请稍后重试。";
      // Claim before any external side effect, even if the HTTP reply is lost.
      await storage.put("recent", [...recent, {id, at: Date.now()}]);
      try {
        return await execute(text, this.env);
      } catch {
        return "无法确认执行结果，请先查看名单或 GitHub Actions 记录，避免重复提交。";
      }
    });
    if (result) await reply(id, result, this.env);
    return new Response("ok");
  }
}

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "POST" || new URL(request.url).pathname !== "/feishu") {
      return new Response(null, {status: 404});
    }
    try {
      const body = await decode(request, env);
      if (body.type === "url_verification") return Response.json({challenge: body.challenge});
      const item = command(body, env);
      if (item && env.FEISHU_APP_SECRET) {
        const handler = env.WATCHLIST.get(env.WATCHLIST.idFromName("owner"));
        ctx.waitUntil(handler.fetch("https://internal/command", {method: "POST", body: JSON.stringify(item)})
          .then(r => r.body?.cancel()).catch(() => console.error("Feishu command or reply failed")));
      }
      return Response.json({});
    } catch {
      return new Response(null, {status: 403});
    }
  },
};
