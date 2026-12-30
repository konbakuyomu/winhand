import type { OAuthAuthorizationServer } from "@cloudflare/workers-oauth-provider";
import {
  OWNER,
  authorizationServer,
  authorize,
  checkPassphrase,
  grantPc,
  listGrants,
  resourceOf,
  resourceServer,
  revokeGrants,
  type Props,
} from "./auth";
import { Bridge } from "./bridge";
import { FLEET, fromForm, lookup, policyRequest, type Access } from "./access";
import { fleet } from "./fleet";
import { script } from "./web-script";
import { HOOK_PATH, hookRequest } from "./hook";
import { expiredScript, installScript } from "./install";
import { type HomeView, type PcView, homePage, landingPage, confirmation } from "./pages";
import { pairing, type Review } from "./pairing";
import { isOwner, ownerLogin, ownerLogout, sameOrigin } from "./owner";
import {
  LEGACY_PC,
  type Route,
  baseOf,
  deviceTokenFits,
  listPcs,
  pairCodeName,
  removePc,
  routeOf,
  validName,
} from "./pcs";

export { Bridge };

// One-time file links (/t/<token>) are capabilities checked by the agent; an IP that keeps
// presenting unknown tokens is turned away for a while.
const TRANSFER_PATH = /^\/t\/([A-Za-z0-9_-]{43})$/;
const MAX_TRANSFER_FAILURES = 20;
const FAILURE_WINDOW_S = 15 * 60;
const INSTALL_PATH = /^\/i\/([A-Za-z0-9_-]{22})$/;
const PRM = "/.well-known/oauth-protected-resource";

/** Each computer has its own Bridge: its connection, calls in flight and offline time. */
function bridge(env: Env, pc: string) {
  return env.BRIDGE.get(env.BRIDGE.idFromName(`pc:${pc}`));
}

function originOf(env: Env, url: URL): string {
  return env.PUBLIC_ORIGIN?.replace(/\/$/, "") || url.origin;
}

function html(body: string, status = 200): Response {
  return new Response(body, { status, headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store",
    "referrer-policy":"same-origin", "x-frame-options":"DENY", "x-content-type-options":"nosniff",
    "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; img-src 'self' data:; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
  } });
}

function text(body: string, status = 200): Response {
  return new Response(body, { status, headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" } });
}

function json(body: unknown, status = 200): Response {
  return Response.json(body, { status, headers: { "cache-control": "no-store", "access-control-allow-origin": "*" } });
}

// The authorization server for the current list of computers, kept per isolate: the list changes
// only when a computer is paired or removed, and building it costs CPU on every request otherwise.
let cachedServer: { key: string; server: OAuthAuthorizationServer<Env> | null } | undefined;

/** The computers and the authorization server for them (null while no computer is paired). */
async function directory(env: Env, origin: string) {
  const legacy = Boolean(env.AGENT_TOKEN);
  const pcs = await listPcs(env);
  const key = JSON.stringify([origin, pcs, legacy, env.CIMD ?? ""]);
  if (cachedServer?.key !== key) cachedServer = { key, server: authorizationServer(env, { origin, pcs, legacy }) };
  return { pcs, legacy, server: cachedServer.server };
}

function bridgeRequest(path: string, base: string, request: Request, user: string, identity?:{client:string;grant:string;pc:string;access?:Access}): Request {
  const target = new URL("https://bridge/forward");
  target.searchParams.set("path", path);
  target.searchParams.set("base", base);
  const headers = new Headers(request.headers);
  for (const h of [...headers.keys()]) if (h.toLowerCase().startsWith("x-winhand-")) headers.delete(h);
  headers.set("x-winhand-user", user);
  if (identity) {
    headers.set("x-winhand-client", encodeURIComponent(identity.client));
    headers.set("x-winhand-grant", identity.grant);
    headers.set("x-winhand-target", identity.pc);
    if (identity.access) headers.set("x-winhand-access",identity.access);
  }
  return new Request(target, { method: request.method, headers, body: request.body, signal: request.signal });
}

async function transferLink(request: Request, env: Env, pc: string, base: string, token: string): Promise<Response> {
  if (!["GET", "PUT", "POST"].includes(request.method)) {
    return new Response("method not allowed", { status: 405, headers: { allow: "GET, PUT, POST" } });
  }
  const ip = request.headers.get("cf-connecting-ip") ?? "unknown";
  const failKey = `winhand:tfail:${ip}`;
  const failures = Number((await env.OAUTH_KV.get(failKey)) ?? "0");
  if (failures >= MAX_TRANSFER_FAILURES) return new Response("too many invalid links; try later", { status: 429 });
  const response = await bridge(env, pc).fetch(bridgeRequest(`/transfer/${token}`, base, request, "transfer-link"));
  if (response.status === 404) {
    await env.OAUTH_KV.put(failKey, String(failures + 1), { expirationTtl: FAILURE_WINDOW_S });
  }
  return response;
}

type PcStatus = { online?: boolean; agent?: { version?: unknown;paused?:boolean } | null; offlineSince?: number | null;
  events?:{id:string;phase:string;client:string;at:number}[] };

async function pcStatus(env: Env, pc: string): Promise<PcStatus> {
  return (await (await bridge(env, pc).fetch("https://bridge/status")).json()) as PcStatus;
}

/** Whether a computer is online, for scripts: a cloud session can loop on it until the PC is back.
 * Like the page, it shows only online/offline and the winhand version, never the PC's Windows name. */
function statusFields(status: PcStatus) {
  const since = status.online ? null : (status.offlineSince ?? null);
  return {
    online: Boolean(status.online),
    version: typeof status.agent?.version === "string" ? status.agent.version : null,
    offline_since: since ? new Date(since).toISOString() : null,
    offline_for_s: since ? Math.round((Date.now() - since) / 1000) : 0,
  };
}

// Only exposed to the local installer through the trusted self-host boundary.
export async function upgradeProbe(env: Env) {
  const pcs = await Promise.all((await listPcs(env)).map(async name => {
    const state = await pcStatus(env, name);
    if (typeof state.online !== "boolean") throw Error("missing device status");
    return {name, online: state.online};
  }));
  return privateJson({pcs});
}

function privateJson(value: unknown, status = 200) {
  return Response.json(value, {status, headers: {"cache-control":"private, no-store", "x-content-type-options":"nosniff"}});
}

const needOwner = () => privateJson({error:"请先登录 WinHand 管理中心。"}, 401);

/** Owner-only summary. Legacy device credentials only see their own online fields. */
async function statusSummary(env: Env): Promise<Response> {
  const pcs = await listPcs(env);
  const all = await Promise.all(pcs.map(async (name) => {
    try {
      const s=await pcStatus(env,name);
      return {name,...statusFields(s),paused:s.agent?.paused??null,events:s.events??[]};
    }
    catch {return {name,online:null,version:null,offline_since:null,offline_for_s:0}}
  }));
  const legacy = env.AGENT_TOKEN ? all.find((pc) => pc.name === LEGACY_PC) : undefined;
  if (!legacy) return privateJson({ pcs: all });
  const { name: _name, ...fields } = legacy;
  return privateJson({ ...fields, pcs: all });
}

async function home(request: Request, env: Env, origin: string, extra: Partial<HomeView> = {}, status = 200): Promise<Response> {
  const { pcs, legacy, server } = await directory(env, origin);
  const views: PcView[] = await Promise.all(
    pcs.map(async (name) => {
      const [s, label] = await Promise.all([pcStatus(env,name).catch(()=>null), env.OAUTH_KV.get("winhand:label:"+name)]);
      return {
        name,
        label: label || name,
        online: s ? Boolean(s.online) : null,
        version: typeof s?.agent?.version === "string" ? s.agent.version : null,
        offlineForMs: !s?.online && s?.offlineSince ? Date.now() - s.offlineSince : null,
        legacy: legacy && name === LEGACY_PC,
      };
    }),
  );
  const grants = server ? await listGrants(server.getOAuthApi(env)).catch(()=>null) : [];
  const clients = grants ? await Promise.all(grants.map(async g => ({
    pc: grantPc(origin, g), id:g.id, client:g.clientId, created:g.createdAt,
    label: typeof g.metadata?.client === "string" ? g.metadata.client : g.clientId,
    policy: typeof g.metadata?.policy==="string"?await lookup(env,g.metadata.policy):null,
  }))).catch(()=>null) : null;
  return html(homePage({ origin, pcs: views, clients, ...extra }), status);
}

/** The owner makes a one-time install command for a computer, new or paired again. */
async function pair(request: Request, env: Env, origin: string): Promise<Response> {
  if (request.method !== "POST") return Response.redirect(`${origin}/`, 303);
  const data = await request.formData();
  const name = String(data.get("name") ?? "").trim().toLowerCase();
  const refused = await checkPassphrase(request, env, String(data.get("passphrase") ?? ""));
  if (refused) return html(landingPage(refused.error), refused.status);
  if (!validName(name)) {
    const notice = { text: "电脑名称只能用小写字母、数字和中间的连字符，最长 32 个字符。", error: true };
    return home(request, env, origin, { notice, openSetup: true }, 400);
  }
  if ((await listPcs(env)).includes(name) && data.get("replace") !== name)
    return home(request,env,origin,{replace:name, openSetup:true},409);
  const issued=await pairing(env,{op:"issue",origin,name,replace:data.get("replace")===name});
  if (!issued.ok) return text("暂时无法生成安装命令。",503);
  const {code}=await issued.json<{code:string}>();
  return home(request, env, origin, { command: { name, line: `irm ${origin}/i/${code} | iex` } });
}

/** GET: the install script; it does not use the code up, so link previews are harmless. POST: the
 * script uses the code up and gets the computer's new device token and addresses. */
async function install(request: Request, env: Env, origin: string, code: string): Promise<Response> {
  if (request.method === "GET" || request.method === "HEAD") {
    const name = await pairCodeName(env, code);
    return text(name ? installScript(origin, code) : expiredScript(origin));
  }
  if (request.method !== "POST") return new Response("method not allowed", { status: 405, headers: { allow: "GET, POST" } });
  return pairing(env,{op:"legacy",origin,code});
}

async function confirmDevice(request:Request,env:Env,origin:string,url:URL) {
  const post=request.method==="POST";
  if (!post && request.method!=="GET") return text("method not allowed",405);
  if (post && !sameOrigin(request,origin)) return text("请从本站重新提交。",403);
  const form=post?await request.formData():null;
  const code=String(form?.get("code")??url.searchParams.get("code")??"").replace(/[- ]/g,"");
  if (!await isOwner(request,env)) return html(landingPage(post?"网页登录已过期，请重新核对。":undefined,
    /^\d{6}$/.test(code)?"/confirm?code="+code:"/confirm"),post?401:200);
  if (!code && !post) return html(confirmation(origin));
  const op=form?.get("action")??"review";
  if (op!=="review" && op!=="approve" && op!=="deny") return text("无效请求。",400);
  const response=await pairing(env,{op,origin,code,id:String(form?.get("id")??""),reviewed:String(form?.get("reviewed")??""),
    ip:request.headers.get("cf-connecting-ip")??"unknown"});
  const data=await response.json<Review & {error?:string;occupied?:boolean}>();
  return html(confirmation(origin,response.ok?data:undefined,data.error),response.status);
}

/** The owner forgets a computer: its token, its sign-ins and its connection go. */
async function remove(request: Request, env: Env, origin: string): Promise<Response> {
  if (request.method !== "POST") return Response.redirect(`${origin}/`, 303);
  const data = await request.formData();
  const name = String(data.get("name") ?? "").trim().toLowerCase();
  const refused = await checkPassphrase(request, env, String(data.get("passphrase") ?? ""));
  if (refused) return html(landingPage(refused.error), refused.status);
  const { pcs, legacy, server } = await directory(env, origin);
  if (!pcs.includes(name)) return home(request, env, origin, { notice: { text: `没有叫 ${name} 的电脑。`, error: true } }, 404);
  let failed = 0;
  if (server) {
    const oauth = server.getOAuthApi(env);
    const mine = (await listGrants(oauth)).filter((grant) => grantPc(origin, grant) === name);
    failed = (await revokeGrants(oauth, mine)).failed;
  }
  if (!(await policyRequest(env,{op:"detach",name})).ok) return text("多机授权未能撤销，请复查。",503);
  await removePc(env, name);
  await env.OAUTH_KV.delete("winhand:label:"+name);
  const disconnected = await bridge(env, name).fetch("https://bridge/disconnect", { method: "POST" })
    .then(response => response.ok).catch(() => false);
  const kept = legacy && name === LEGACY_PC ? "它的旧令牌 AGENT_TOKEN 还在，删掉这个密钥才算完全移除。" : "";
  if (failed || !disconnected) {
    const problems = (failed ? `${failed} 个登录未退出，请在客户端列表核对。` : "") +
      (!disconnected ? "无法确认原连接已断开，请在原机停止连接。" : "");
    return home(request, env, origin, { notice: { text: `已撤下 ${name} 的设备令牌。${problems}${kept}`, error: true } }, 500);
  }
  return home(request, env, origin, { notice: { text: `已移除 ${name}。${kept}` } });
}

/** The owner signs every client out of every computer (a leaked or forgotten sign-in). */
async function signOutAll(request: Request, env: Env, origin: string): Promise<Response> {
  if (request.method !== "POST") return Response.redirect(`${origin}/`, 303);
  const data = await request.formData();
  const refused = await checkPassphrase(request, env, String(data.get("passphrase") ?? ""));
  if (refused) return html(landingPage(refused.error), refused.status);
  const { server } = await directory(env, origin);
  if (!server) return home(request, env, origin, { notice: { text: "现在没有登录。" } });
  const oauth = server.getOAuthApi(env);
  const grants=await listGrants(oauth);
  for (const item of grants) if (typeof item.metadata?.policy==="string") {
    const deleted = await policyRequest(env,{op:"delete",key:item.metadata.policy});
    if (!deleted.ok) return text("未能清除全部统一连接器权限，请核对登录列表并重试。",503);
  }
  const { revoked, failed } = await revokeGrants(oauth, grants);
  if (failed) {
    return home(request, env, origin, { notice: { text: `已退出 ${revoked} 个登录，${failed} 个没退出成功，请再试一次。`, error: true } }, 500);
  }
  return home(request, env, origin, { notice: { text: `已退出 ${revoked} 个登录。各处再用时，重新输入主人口令登录。` } });
}

/** A computer's MCP endpoints, behind its own OAuth resource; they reach its PC as /mcp/... */
function mcp(request: Request, env: Env, ctx: ExecutionContext, origin: string, route: Route, server: OAuthAuthorizationServer<Env>) {
  const base = baseOf(origin, route);
  const handler = {
    async fetch(inner: Request, innerEnv: Env) {
      const url = new URL(inner.url);
      const rest = routeOf(url.pathname, route.legacy)?.rest ?? route.rest;
      // The resource server has verified the audience. Get the stable grant
      // identity from the token record, never from client-supplied headers.
      const token=inner.headers.get("authorization")?.match(/^Bearer (\S+)$/i)?.[1];
      const record=token && await server.getOAuthApi(innerEnv).unwrapToken<Props>(token);
      if (!record || record.userId!==OWNER || !record.grantId) return text("请重新授权。",401);
      const target=record.grant.props.pc;
      if (target ? target!==route.pc : !route.legacy) return text("此登录不能访问这台电脑。",403);
      return bridge(innerEnv, route.pc).fetch(bridgeRequest(rest + url.search, base, inner, OWNER,
        {grant:record.grantId,client:record.grant.clientId,pc:route.pc}));
    },
  };
  return resourceServer(server, origin, route.pc, route.legacy, handler).fetch(request, env, ctx);
}

/** Everything under one computer's address space. */
async function computer(request: Request, env: Env, ctx: ExecutionContext, origin: string, route: Route): Promise<Response> {
  if (route.rest === "/agent") {
    const auth = request.headers.get("authorization") ?? "";
    const token = auth.startsWith("Bearer ") ? auth.slice(7) : "";
    if (!(await deviceTokenFits(env, route.pc, token))) return new Response("bad agent token", { status: 401 });
    return bridge(env, route.pc).fetch(new Request("https://bridge/connect", request));
  }
  const { pcs, server } = await directory(env, origin);
  if (route.rest === "/status.json") {
    if (!(await isOwner(request,env))) {
      const token=request.headers.get("authorization")?.match(/^Bearer ([^ ]+)$/i)?.[1];
      if (!token) return needOwner();
      const allowed=await deviceTokenFits(env,route.pc,token) ||
        (server && pcs.includes(route.pc) && await server.validateToken(resourceOf(origin,route.pc,route.legacy),token,env));
      if (!allowed) return needOwner();
    }
    if (!pcs.includes(route.pc)) return privateJson({error:"电脑已移除"},404);
    return privateJson({name:route.pc,...statusFields(await pcStatus(env,route.pc))});
  }
  if (!pcs.includes(route.pc)) return new Response("not found", { status: 404 });
  const base = baseOf(origin, route);
  const link = route.rest.match(TRANSFER_PATH);
  if (link) return transferLink(request, env, route.pc, base, link[1]);
  const hook = route.rest.match(HOOK_PATH);
  if (hook) {
    return hookRequest(request, env, hook[1], (forwarded) => {
      const target = new URL(forwarded.url);
      target.searchParams.set("base", base);
      return bridge(env, route.pc).fetch(new Request(target, forwarded));
    });
  }
  if ((route.rest === "/mcp" || route.rest.startsWith("/mcp/")) && server) return mcp(request, env, ctx, origin, route, server);
  return new Response("not found", { status: 404 });
}

/**
 * Protected-resource metadata. A client that looks for it at the path-specific location (RFC 9728
 * path insertion) of one of a computer's other MCP servers (/pc/<name>/mcp/<server>) gets that
 * computer's resource: one sign-in covers all of a computer's MCP servers.
 */
async function resourceMetadata(request: Request, env: Env, ctx: ExecutionContext, origin: string, below: string): Promise<Response> {
  const legacy = Boolean(env.AGENT_TOKEN);
  const route = below === "" ? (legacy ? { pc: LEGACY_PC, rest: "/mcp", legacy: true } : null) : routeOf(below, legacy);
  if (!route || !(route.rest === "/mcp" || route.rest.startsWith("/mcp/"))) return new Response(null, { status: 404 });
  const { pcs, server } = await directory(env, origin);
  if (!server || !pcs.includes(route.pc)) return new Response(null, { status: 404 });
  const canonical = `${origin}${PRM}${new URL(resourceOf(origin, route.pc, route.legacy)).pathname}`;
  const metadataOnly = { fetch: () => new Response(null, { status: 404 }) };
  return resourceServer(server, origin, route.pc, route.legacy, metadataOnly).fetch(new Request(canonical, request), env, ctx);
}

/**
 * Some clients (the Python MCP SDK among them) send a confidential client's credentials both in
 * the Authorization header and in the form body. RFC 6749 says to use one method, and the OAuth
 * library rejects the request outright; when both copies agree, keep only the header.
 */
async function singleClientAuth(request: Request): Promise<Request> {
  const auth = request.headers.get("authorization") ?? "";
  const type = request.headers.get("content-type") ?? "";
  if (!auth.startsWith("Basic ") || !type.includes("application/x-www-form-urlencoded")) return request;
  const form = new URLSearchParams(await request.clone().text());
  if (!form.has("client_secret")) return request;
  let id = "";
  let secret = "";
  try {
    const decoded = atob(auth.slice(6).trim());
    const colon = decoded.indexOf(":");
    id = decodeURIComponent(decoded.slice(0, colon));
    secret = decodeURIComponent(decoded.slice(colon + 1));
  } catch {
    return request;
  }
  if (form.get("client_secret") !== secret || (form.has("client_id") && form.get("client_id") !== id)) return request;
  form.delete("client_secret");
  form.delete("client_id");
  const headers = new Headers(request.headers);
  headers.delete("content-length");
  return new Request(request.url, { method: "POST", headers, body: form.toString() });
}

function isAuthorizationServerPath(pathname: string): boolean {
  return pathname.startsWith("/.well-known/oauth-authorization-server") || pathname === "/oauth/token" || pathname === "/oauth/register";
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    const origin = originOf(env, url);
    const route = routeOf(url.pathname, Boolean(env.AGENT_TOKEN));
    if (route) return computer(request, env, ctx, origin, route);
    if (url.pathname==="/fleet/mcp" || url.pathname===PRM+"/fleet/mcp") {
      const {server}=await directory(env,origin);
      if (!server) return text("请先在管理中心添加一台电脑。",503);
      return fleet(server,origin,async (pc,identity,inner)=>{
        const base=baseOf(origin,{pc,legacy:false});
        return bridge(env,pc).fetch(bridgeRequest("/scoped",base,inner,OWNER,identity));
      }).fetch(request,env,ctx);
    }
    if (url.pathname === PRM || url.pathname.startsWith(`${PRM}/`)) {
      return resourceMetadata(request, env, ctx, origin, url.pathname.slice(PRM.length));
    }
    if (isAuthorizationServerPath(url.pathname)) {
      const { server } = await directory(env, origin);
      if (!server) {
        return json({ error: "temporarily_unavailable", error_description: `no computer is paired yet; pair one at ${origin}/` }, 503);
      }
      const forwarded = url.pathname === "/oauth/token" && request.method === "POST" ? await singleClientAuth(request) : request;
      return server.fetch(forwarded, env, ctx);
    }
    if (url.pathname === "/authorize") {
      if (request.method==="POST" && !sameOrigin(request,origin)) return text("请从本站重新提交。",403);
      const { server } = await directory(env, origin);
      if (!server) return html(landingPage("暂时无法授权。请先登录管理中心，确认电脑已经配对。"),503);
      return authorize(request, env, server, origin);
    }
    const code = url.pathname.match(INSTALL_PATH);
    if (code) return install(request, env, origin, code[1]);
    if (url.pathname==="/confirm") return confirmDevice(request,env,origin,url);
    if (url.pathname==="/device") {
      if (request.method!=="POST" || !request.headers.get("content-type")?.startsWith("application/json"))
        return text("请从 WinHand 安装向导发起请求。",400);
      const body=await request.text();
      if (body.length>2048) return text("请求过长。",413);
      let data;
      try { data=JSON.parse(body); } catch {return text("无效请求。",400)}
      if (!data || !["start","cancel","poll","claim"].includes(data.op) ||
          Object.values(data).some(v=>typeof v!=="string")) return text("无效请求。",400);
      return pairing(env,{op:data.op,origin,name:data.name,system:data.system,code:data.code,id:data.id,proof:data.proof,
        ip:request.headers.get("cf-connecting-ip")??"unknown"});
    }
    if (url.pathname === "/winhand.js") return new Response(script,{headers:{"content-type":"application/javascript; charset=utf-8"}});
    if (url.pathname === "/health") return privateJson({ok:true});
    if (url.pathname === "/status.json") {
      if (await isOwner(request,env)) return statusSummary(env);
      if (env.AGENT_TOKEN) {
        const token=request.headers.get("authorization")?.match(/^Bearer ([^ ]+)$/i)?.[1];
        const {server}=await directory(env,origin);
        if (token && (await deviceTokenFits(env,LEGACY_PC,token) || await server?.validateToken(resourceOf(origin,LEGACY_PC,true),token,env)))
          return privateJson(statusFields(await pcStatus(env,LEGACY_PC)));
      }
      return needOwner();
    }
    if (url.pathname === "/") return html(landingPage());
    if (url.pathname === "/manage") return await isOwner(request,env) ? home(request,env,origin) : html(landingPage("请先验证主人身份。",
      url.searchParams.get("tab")==="clients"?"/manage#clients":"/manage"),401);
    if (["/login","/logout","/rename","/revoke","/access"].includes(url.pathname)) {
      if (request.method!=="POST" || !sameOrigin(request,origin)) return text("请从本站重新提交。",403);
      if (url.pathname==="/logout") return ownerLogout(request,env);
      const data=await request.formData();
      if (url.pathname==="/login") {
        const next=String(data.get("next")??"");
        const destination=/^\/(?:confirm(?:\?code=\d{6})?|manage(?:#clients)?|authorize\?[\x21-\x7e]{1,8192})$/.test(next)?next:"/manage";
        const result=await ownerLogin(request,env,String(data.get("passphrase")??""),destination);
        return result instanceof Response ? result : html(landingPage(result.error,destination),result.status);
      }
      if (!await isOwner(request,env)) return html(landingPage("登录已过期，请重新登录。"),401);
      const name=String(data.get("name")??"");
      const {pcs,server}=await directory(env,origin);
      if (url.pathname==="/rename") {
        const label=String(data.get("label")??"").trim();
        if (!pcs.includes(name) || !label || label.length>48 || /[\u0000-\u001f\u202a-\u202e\u2066-\u2069]/.test(label))
          return home(request,env,origin,{notice:{error:true,text:"请选择已配对的电脑，填写 1–48 个字符的显示名。"}},400);
        await env.OAUTH_KV.put("winhand:label:"+name,label);
        return new Response(null,{status:303,headers:{location:"/manage?pc="+name}});
      }
      const grant=String(data.get("grant")??"");
      if (!server) return text("没有可撤销的授权。",404);
      const oauth=server.getOAuthApi(env);
      const item=(await listGrants(oauth)).find(g=>g.id===grant && grantPc(origin,g)===name);
      if (!item) return home(request,env,origin,{notice:{error:true,text:"授权已变更，请重新核对。"}},409);
      const key=item.metadata?.policy;
      if (url.pathname==="/access") {
        if (name!==FLEET || typeof key!=="string") return text("此登录仅对应单台电脑。",409);
        const old=await lookup(env,key);
        const previous=String(data.get("revision")??"");
        if (!old || old.revision!==previous || old.client!==item.clientId) return text("授权已更新，请返回管理中心复查。",409);
        const policy=fromForm(data,pcs,old.client,old.label,old);
        const update=await policyRequest(env,{op:"put",policy,previous});
        if (!update.ok) return text("未保存，请重新核对授权范围。",409);
        return new Response(null,{status:303,headers:{location:"/manage#clients"}});
      }
      if (typeof key==="string" && !(await policyRequest(env,{op:"delete",key})).ok) return text("撤销失败，请复查。",503);
      const result=await revokeGrants(oauth,[item]);
      if (result.failed) return home(request,env,origin,{notice:{error:true,text:"撤销未完成，请复查并重试。"}},500);
      return new Response(null,{status:303,headers:{location:"/manage#clients"}});
    }
    if (["/pair","/remove","/signout"].includes(url.pathname) && request.headers.has("origin") && !sameOrigin(request,origin))
      return text("请从本站重新提交。",403);
    if (url.pathname === "/pair") return pair(request, env, origin);
    if (url.pathname === "/remove") return remove(request, env, origin);
    if (url.pathname === "/signout") return signOutAll(request, env, origin);
    return new Response("not found", { status: 404 });
  },
} satisfies ExportedHandler<Env>;
