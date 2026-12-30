import { checkPassphrase } from "./auth";
import { secretEquals } from "./pcs";

// Reuse the existing SQLite-backed namespace, with names that can never be
// chosen for a PC. Session revocation must not depend on KV propagation.
const COOKIE = "__Host-winhand";
const TTL = 8 * 60 * 60;
const attributes = "Path=/; Secure; HttpOnly; SameSite=Strict";

function idOf(request: Request) {
  return request.headers.get("cookie")?.match(/(?:^|;\s*)__Host-winhand=([a-f0-9-]{36})(?:;|$)/)?.[1];
}
function session(env: Env, id: string) {
  return env.BRIDGE.get(env.BRIDGE.idFromName("owner:" + id));
}

export async function sessionStorage(request: Request, storage: DurableObjectStorage, env: Env) {
  if (request.method === "POST") {
    const expires = Date.now() + TTL * 1000;
    await storage.put("owner", { expires, fingerprint: await fingerprint(env) });
    await storage.setAlarm(expires);
    return new Response(null, { status: 204 });
  }
  if (request.method === "DELETE") {
    await storage.delete("owner");
    return new Response(null, { status: 204 });
  }
  const record = await storage.get<{expires: number; fingerprint: string}>("owner");
  const ok = record && record.expires > Date.now() && await secretEquals(record.fingerprint, await fingerprint(env));
  return new Response(null, { status: ok ? 204 : 401 });
}

async function fingerprint(env: Env) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode("winhand:owner:" + env.OWNER_PASSPHRASE));
  return btoa(String.fromCharCode(...new Uint8Array(digest)));
}

export async function isOwner(request: Request, env: Env) {
  const id = idOf(request);
  if (!id || !env.OWNER_PASSPHRASE) return false;
  return (await session(env, id).fetch("https://bridge/session")).status === 204;
}

export function sameOrigin(request: Request, origin: string) {
  return request.headers.get("origin") === origin && ["same-origin", "none", null].includes(request.headers.get("sec-fetch-site"));
}

export async function ownerLogin(request: Request, env: Env, passphrase: string, destination = "/manage") {
  const error = await checkPassphrase(request, env, passphrase);
  if (error) return error;
  const id = crypto.randomUUID();
  const created = await session(env, id).fetch("https://bridge/session", { method:"POST" });
  if (!created.ok) return { status: 503, error: "登录暂时不可用，请稍后重试。" };
  return redirect(destination, id, TTL);
}

export async function ownerLogout(request: Request, env: Env) {
  const id = idOf(request);
  if (id && !(await session(env,id).fetch("https://bridge/session", { method:"DELETE" })).ok)
    return new Response("退出未完成。请返回管理中心重试。",{status:503,headers:{"cache-control":"no-store"}});
  return redirect("/", "", 0);
}

function redirect(location: string, id: string, age: number) {
  return new Response(null, { status:303, headers:{
    location, "set-cookie": COOKIE + "=" + id + "; Max-Age=" + age + "; " + attributes, "cache-control": "no-store",
  }});
}
