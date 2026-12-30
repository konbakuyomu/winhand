import { DurableObject } from "cloudflare:workers";
import { sessionStorage } from "./owner";
import { pairingStorage, purgeExpired } from "./pairing";
import { policyStorage } from "./access";
import {
  type AgentFrame,
  CHUNK_BYTES,
  forwardableRequestHeaders,
  forwardableResponseHeaders,
  fromBase64,
  type RelayFrame,
  toBase64,
} from "./protocol";

type Pending = {
  client?:string;
  /** The agent connection the answer comes on; null while it waits for the agent to resume it. */
  socket: WebSocket | null;
  head: (response: Response) => void;
  fail: (message: string, status?: number) => void;
  writer?: WritableStreamDefaultWriter<Uint8Array>;
  started: boolean;
  /** JSON-RPC ids of the request (null: not a JSON-RPC request). */
  ids: unknown[] | null;
  /** The response streams as server-sent events. */
  sse?: boolean;
  /** The bytes streamed so far end between two events. */
  between?: boolean;
  /** Answer frames handled so far (the head is frame 0): where a resumed answer picks up. */
  frames: number;
  /** While orphaned: fails the call when the agent does not come back to resume it. */
  orphaned?: ReturnType<typeof setTimeout>;
};

const HEAD_TIMEOUT_MS = 120_000;
// A session-start hook gives up after 25 s (its curl): the relay answers well before that, so the
// session is told why it got no rules, and a PC that is off delays a session start only briefly.
const HOOK_HEAD_TIMEOUT_MS = 15_000;
const HOOK_GRACE_MS = 5_000;
// The agent drops off for seconds at a time (winhand restarting or updating, the PC's network
// switching). A request arriving then waits this long for it to come back before failing.
const DEFAULT_GRACE_S = 20;
// Offline longer than this: answer at once instead of waiting the grace period on every call (a PC
// asleep for hours made each call wait 20 s, and parallel calls 60 s, for nothing).
const LONG_OFFLINE_MS = 120_000;

// One Bridge instance per device. The agent keeps a single WebSocket open to it;
// every authenticated MCP request is pushed down that socket and the agent's
// response is streamed back. The socket uses the hibernation API, so an idle
// connection costs nothing and survives Durable Object eviction.
export class Bridge extends DurableObject<Env> {
  private pending = new Map<string, Pending>();
  private events: Array<{id:string;client:string;phase:"request"|"response"|"failed";at:number}>=[];
  private record(id:string,phase:"request"|"response"|"failed") {
    const client=this.pending.get(id)?.client;
    if (!client) return;
    this.events.push({id,client,phase,at:Date.now()});
    if (this.events.length>24) this.events.shift();
  }
  private waiters: Array<() => void> = [];

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    // Keep-alive pings are answered without waking the object.
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  private agent(): WebSocket | undefined {
    return this.ctx.getWebSockets("agent").find((ws) =>
      ws.readyState === WebSocket.OPEN &&
      (ws.deserializeAttachment() as { active?: boolean } | null)?.active !== false
    );
  }

  async alarm() {
    if (await this.ctx.storage.get("owner")) await this.ctx.storage.delete("owner");
    else await purgeExpired(this.ctx.storage);
  }

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    if (url.pathname === "/session") return sessionStorage(request, this.ctx.storage, this.env);
    if (url.pathname === "/policy") {
      const input = await request.json<Parameters<typeof policyStorage>[0]>();
      return this.ctx.blockConcurrencyWhile(() => policyStorage(input,this.ctx.storage));
    }
    if (url.pathname === "/pairing") {
      const input = await request.json<Parameters<typeof pairingStorage>[0]>();
      return this.ctx.blockConcurrencyWhile(() => pairingStorage(input, this.ctx.storage, this.env));
    }
    if (url.pathname === "/connect") return this.acceptAgent(request);
    if (url.pathname === "/status") return Response.json(await this.status());
    if (url.pathname === "/disconnect") return this.disconnect();
    const base = url.searchParams.get("base") ?? "";
    return this.forward(request, url.searchParams.get("path") ?? "/mcp", request.headers.get("x-winhand-user") ?? "", base);
  }

  private async status() {
    const socket = this.agent();
    const hello = socket ? (socket.deserializeAttachment() as Record<string, unknown> | null) : null;
    const offlineSince = socket ? null : ((await this.ctx.storage.get<number>("offlineSince")) ?? null);
    return { online: Boolean(socket), agent: hello, inFlight: this.pending.size, offlineSince,
      events:socket?this.events.filter(e=>Date.now()-e.at<15000):[] };
  }

  private graceMs(): number {
    const configured = Number(this.env.AGENT_GRACE_S);
    return (Number.isFinite(configured) && configured >= 0 ? configured : DEFAULT_GRACE_S) * 1000;
  }

  /** The agent's socket, waiting up to the grace period (or `limitMs`) for it to (re)connect. */
  private async waitForAgent(limitMs?: number): Promise<WebSocket | undefined> {
    const socket = this.agent();
    if (socket || limitMs === 0) return socket;
    await new Promise<void>((resolve) => {
      const done = () => {
        clearTimeout(timer);
        resolve();
      };
      const timer = setTimeout(() => {
        this.waiters = this.waiters.filter((w) => w !== done);
        resolve();
      }, Math.min(this.graceMs(), limitMs ?? Infinity));
      this.waiters.push(done);
    });
    return this.agent();
  }

  private wakeWaiters() {
    const waiting = this.waiters;
    this.waiters = [];
    for (const wake of waiting) wake();
  }

  /** The computer was removed: close its connection (its token no longer opens a new one). */
  private disconnect(): Response {
    for (const socket of this.ctx.getWebSockets("agent")) {
      try {
        socket.serializeAttachment({ ...(socket.deserializeAttachment() as object | null), active: false });
        socket.close(1008, "this computer was removed from the relay");
      } catch {
        // already closed
      }
    }
    return new Response(null, { status: 204 });
  }

  /** Why a call got no answer; `base` is the computer's public address space (status.json is there). */
  private async offlineMessage(waitedMs: number, base: string): Promise<string> {
    const since = await this.ctx.storage.get<number>("offlineSince");
    const when = since ? ` since ${new Date(since).toISOString()} (${describe(Date.now() - since)} ago)` : "";
    const waited = waitedMs
      ? `waited ${Math.round(waitedMs / 1000)} s for it to reconnect`
      : "did not wait, it has been away for minutes";
    const watch = base
      ? ` Check ${base}/status.json with an authorized connector or owner session; "online": true means it is back. Never paste credentials into chat.`
      : "";
    return (
      `winhand on the PC is offline${when}; ${waited}. ` +
      "Likely the PC is asleep or off, winhand is restarting or updating, or its network changed. " +
      "Try again later; once it is back, call history() to see whether earlier calls ran before resending them." +
      watch
    );
  }

  private acceptAgent(request: Request): Response {
    if (request.headers.get("Upgrade")?.toLowerCase() !== "websocket") {
      return new Response("expected a WebSocket upgrade", { status: 426 });
    }
    // A newer connection from the agent replaces any stale one.
    const old = this.ctx.getWebSockets("agent");
    for (const socket of old) {
      try {
        socket.serializeAttachment({ ...(socket.deserializeAttachment() as object | null), active: false });
        socket.close(4000, "replaced by a new agent connection");
      } catch {
        // already closed
      }
    }
    this.orphanOrFail(
      old,
      "winhand reconnected to the relay while this call was in flight; check history() before resending",
    );
    const pair = new WebSocketPair();
    this.ctx.acceptWebSocket(pair[1], ["agent"]);
    pair[1].serializeAttachment({ connectedAt: new Date().toISOString(), active: true });
    // first frame on every connection: calls cut off by a drop can be resumed here
    this.send(pair[1], { type: "welcome", resume: 1 });
    this.ctx.waitUntil(this.ctx.storage.delete("offlineSince"));
    return new Response(null, { status: 101, webSocket: pair[0] });
  }

  /** Whether the agent on this connection said it keeps calls across a drop (hello resume: 1). */
  private resumes(socket: WebSocket): boolean {
    return (socket.deserializeAttachment() as { resume?: number } | null)?.resume === 1;
  }

  /**
   * The calls on these connections lost their way back. An agent that resumes keeps running them:
   * they wait (the grace period) for it to come back and ask for the frames the relay missed.
   * The others fail now, with `message`.
   */
  private orphanOrFail(sockets: WebSocket[], message: string) {
    for (const [id, entry] of this.pending) {
      if (!entry.socket || !sockets.includes(entry.socket)) continue;
      if (!this.resumes(entry.socket)) {
        if (entry.started) endStream(entry, message);
        else entry.fail(message);
        this.pending.delete(id);
        continue;
      }
      entry.socket = null;
      entry.orphaned = setTimeout(() => {
        if (this.pending.get(id) !== entry || entry.socket) return;
        if (entry.started) endStream(entry, message);
        else entry.fail(message);
        this.pending.delete(id);
      }, this.graceMs());
    }
  }

  /** A (re)connected agent listed the calls it still serves: pick each orphaned one up again. */
  private resumeCalls(ws: WebSocket, listed: string[]) {
    const still = new Set(listed);
    for (const [id, entry] of this.pending) {
      if (entry.socket) continue;
      if (entry.orphaned !== undefined) clearTimeout(entry.orphaned);
      entry.orphaned = undefined;
      if (still.has(id)) {
        entry.socket = ws;
        this.send(ws, { type: "resume", id, from: entry.frames });
      } else {
        const message = "winhand on the PC lost this call while it was disconnected (it restarted?); check history() before resending";
        if (entry.started) endStream(entry, message);
        else entry.fail(message);
        this.pending.delete(id);
      }
    }
    // calls the relay no longer waits for (the caller gave up, or the relay restarted)
    for (const id of still) {
      if (!this.pending.has(id)) this.send(ws, { type: "cancel", id });
    }
  }

  private send(socket: WebSocket, frame: RelayFrame) {
    socket.send(JSON.stringify(frame));
  }

  private async forward(request: Request, path: string, user: string, base: string): Promise<Response> {
    // MCP calls are small JSON-RPC bodies: read them, so a failure can be answered as a JSON-RPC
    // error for the same id, which every client shows to the model. File transfers stream, and a
    // session-start hook (/hook/...) is not JSON-RPC: a failure there is a plain 5xx.
    const mcp = !path.startsWith("/transfer/") && !path.startsWith("/hook/");
    const body = mcp && request.body ? new Uint8Array(await request.arrayBuffer()) : null;
    const rpc = requestIds(request.method, mcp ? body : null);
    const reply = errorReply(rpc);

    const hook = path.startsWith("/hook/");
    const since = this.agent() ? undefined : await this.ctx.storage.get<number>("offlineSince");
    const longGone = since !== undefined && Date.now() - since > LONG_OFFLINE_MS;
    const limit = hook ? HOOK_GRACE_MS : longGone ? 0 : undefined;
    const socket = path==="/scoped" ? this.agent() : await this.waitForAgent(limit);
    if (path==="/scoped" && (!socket || (socket.deserializeAttachment() as {scoped?:number}|null)?.scoped!==1))
      return new Response("目标离线或尚未支持多机授权，请检查目标电脑版本。",{status:503});
    if (!socket) return reply(await this.offlineMessage(limit === 0 ? 0 : Math.min(this.graceMs(), limit ?? Infinity), base), 503);
    const headTimeout = hook ? HOOK_HEAD_TIMEOUT_MS : HEAD_TIMEOUT_MS;

    const id = crypto.randomUUID();
    const headers = forwardableRequestHeaders(request.headers);
    headers.push(["x-winhand-user", user]);
    for (const name of ["x-winhand-grant", "x-winhand-client", "x-winhand-target", "x-winhand-access"]) {
      const value = request.headers.get(name);
      if (value) headers.push([name, value]);
    }
    const response = new Promise<Response>((resolve) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        resolve(
          reply(
            `winhand on the PC did not answer within ${headTimeout / 1000} s; the call may still be running there. ` +
              "Check history() before resending it.",
            504,
          ),
        );
      }, headTimeout);
      this.pending.set(id, {
        client:request.headers.get("x-winhand-grant")?.slice(-8),
        socket,
        started: false,
        frames: 0,
        ids: rpc.ids,
        head: (r) => {
          clearTimeout(timer);
          resolve(r);
        },
        fail: (message, status = 502) => {
          clearTimeout(timer);
          resolve(reply(message, status));
        },
      });
    });

    try {
      this.send(socket, { type: "req", id, method: request.method, path, headers });
      if (body) {
        for (let at = 0; at < body.length; at += CHUNK_BYTES) {
          this.send(socket, { type: "req_body", id, data: toBase64(body.subarray(at, at + CHUNK_BYTES)) });
        }
      } else if (request.body) {
        const reader = request.body.getReader();
        let buffered: Uint8Array = new Uint8Array(0);
        for (;;) {
          const { done, value } = await reader.read();
          if (value) buffered = concat(buffered, value);
          while (buffered.length >= CHUNK_BYTES || (done && buffered.length > 0)) {
            const part = buffered.subarray(0, CHUNK_BYTES);
            buffered = buffered.subarray(part.length);
            this.send(socket, { type: "req_body", id, data: toBase64(part) });
          }
          if (done) break;
        }
      }
      this.send(socket, { type: "req_end", id });
      this.record(id,"request");
    } catch (error) {
      this.pending.get(id)?.fail(`could not reach winhand on the PC: ${String(error)}`);
      this.pending.delete(id);
    }

    request.signal?.addEventListener("abort", () => {
      const entry = this.pending.get(id);
      if (entry) {
        entry.writer?.close().catch(() => {});
        if (entry.orphaned !== undefined) clearTimeout(entry.orphaned);
        this.pending.delete(id);
        // the call may have moved to a newer connection; an orphaned one is cancelled on resume
        const current = entry.socket;
        if (current && current.readyState === WebSocket.OPEN) this.send(current, { type: "cancel", id });
      }
    });
    return response;
  }

  async webSocketMessage(ws: WebSocket, message: string | ArrayBuffer): Promise<void> {
    if (typeof message !== "string") return;
    let frame: AgentFrame;
    try {
      frame = JSON.parse(message) as AgentFrame;
    } catch {
      return;
    }
    if (frame.type==="control") {
      if (typeof frame.paused==="boolean")
        ws.serializeAttachment({...ws.deserializeAttachment() as object,paused:frame.paused});
      return;
    }
    if (frame.type === "hello") {
      const { pending, ...hello } = frame;
      ws.serializeAttachment({ ...hello, ...(ws.deserializeAttachment() as object | null) });
      this.resumeCalls(ws, this.resumes(ws) && Array.isArray(pending) ? pending.map(String) : []);
      this.wakeWaiters();
      return;
    }
    const entry = this.pending.get(frame.id);
    if (!entry || entry.socket !== ws) return;
    entry.frames += 1;
    switch (frame.type) {
      case "head": {
        const { readable, writable } = new TransformStream<Uint8Array, Uint8Array>();
        entry.writer = writable.getWriter();
        entry.started = true;
        entry.sse = frame.headers.some(([k, v]) => k.toLowerCase() === "content-type" && v.includes("text/event-stream"));
        entry.between = true;
        entry.head(new Response(readable, { status: frame.status, headers: forwardableResponseHeaders(frame.headers) }));
        break;
      }
      case "body": {
        const data = fromBase64(frame.data);
        if (data.length) entry.between = endsEvent(data);
        await entry.writer?.write(data).catch(() => this.pending.delete(frame.id));
        break;
      }
      case "end":
        this.record(frame.id,"response");
        await entry.writer?.close().catch(() => {});
        this.pending.delete(frame.id);
        if (this.resumes(ws)) this.send(ws, { type: "ack", id: frame.id });
        break;
      case "error":
        this.record(frame.id,"failed");
        if (entry.started) endStream(entry, frame.message);
        else entry.fail(frame.message);
        this.pending.delete(frame.id);
        if (this.resumes(ws)) this.send(ws, { type: "ack", id: frame.id });
        break;
    }
  }

  async webSocketClose(ws: WebSocket, code: number, reason: string): Promise<void> {
    // A socket closed because a newer agent connection replaced it: the PC is not offline.
    // Only the calls sent down this socket fail; calls on the new one carry on.
    if (!this.replaced(ws)) await this.markOffline();
    this.orphanOrFail(
      [ws],
      `winhand on the PC disconnected while this call was in flight (${code} ${reason}); ` +
        "check history() once it is back before resending",
    );
    try {
      ws.close(code, reason);
    } catch {
      // already closed
    }
  }

  async webSocketError(ws: WebSocket): Promise<void> {
    if (!this.replaced(ws)) await this.markOffline();
    this.orphanOrFail(
      [ws],
      "the connection to winhand on the PC failed while this call was in flight; check history() before resending",
    );
  }

  /** Whether another agent connection, not yet replaced itself, has taken over from this one. */
  private replaced(closed: WebSocket): boolean {
    return this.ctx.getWebSockets("agent").some(
      (s) => s !== closed && (s.deserializeAttachment() as { active?: boolean } | null)?.active !== false,
    );
  }

  private async markOffline() {
    if ((await this.ctx.storage.get<number>("offlineSince")) === undefined) {
      await this.ctx.storage.put("offlineSince", Date.now());
    }
  }

}

function concat(a: Uint8Array, b: Uint8Array): Uint8Array {
  if (a.length === 0) return b;
  const out = new Uint8Array(a.length + b.length);
  out.set(a);
  out.set(b, a.length);
  return out;
}

function describe(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  if (s < 172800) return `${Math.round(s / 3600)} h`;
  return `${Math.round(s / 86400)} days`;
}

/** The ids of a JSON-RPC request body (null when it is not one), and whether it is a batch. */
function requestIds(method: string, body: Uint8Array | null): { ids: unknown[] | null; batch: boolean } {
  if (method !== "POST" || !body || !body.length) return { ids: null, batch: false };
  try {
    const parsed = JSON.parse(new TextDecoder().decode(body)) as unknown;
    const batch = Array.isArray(parsed);
    const messages = (batch ? parsed : [parsed]) as Array<Record<string, unknown>>;
    const ids = messages
      .filter((m) => m && typeof m === "object" && "method" in m && "id" in m && m.id !== null)
      .map((m) => m.id);
    return { ids, batch };
  } catch {
    return { ids: null, batch: false };
  }
}

function rpcError(id: unknown, message: string) {
  return { jsonrpc: "2.0", id, error: { code: -32000, message } };
}

/**
 * How to answer a request the agent could not serve. For a JSON-RPC request the answer is a
 * JSON-RPC error with the request's own id over HTTP 200: MCP clients hand that message to the
 * model, while a bare 5xx often reaches it only as "Service Unavailable".
 */
function errorReply({ ids, batch }: { ids: unknown[] | null; batch: boolean }): (message: string, status: number) => Response {
  return (message, status) => {
    if (ids === null) return Response.json(rpcError(null, message), { status });
    if (ids.length === 0) return new Response(null, { status: 202 }); // only notifications
    return Response.json(batch ? ids.map((id) => rpcError(id, message)) : rpcError(ids[0], message), { status: 200 });
  };
}

/**
 * Finish a response that was already streaming when its call failed. An event stream for a
 * JSON-RPC request ends with a JSON-RPC error event for each id, then closes normally: the
 * client answers the call with that message at once, where a cut-off stream leaves it waiting
 * until its own timeout. Anything else can only be cut off.
 */
function endStream(entry: Pending, message: string) {
  const writer = entry.writer;
  if (!writer) return;
  if (!entry.sse || !entry.ids?.length) {
    writer.abort(message).catch(() => {});
    return;
  }
  // a stream cut inside an event first ends that event, so ours is parsed on its own
  const events = (entry.between ? "" : "\n\n") +
    entry.ids.map((id) => `event: message\ndata: ${JSON.stringify(rpcError(id, message))}\n\n`).join("");
  writer
    .write(new TextEncoder().encode(events))
    .then(() => writer.close())
    .catch(() => writer.abort(message).catch(() => {}));
}

/** Whether these streamed bytes end at the blank line that closes a server-sent event. */
function endsEvent(data: Uint8Array): boolean {
  const n = data.length;
  return (n >= 2 && data[n - 1] === 10 && data[n - 2] === 10) || (n >= 4 && data[n - 1] === 10 && data[n - 2] === 13 && data[n - 3] === 10);
}
