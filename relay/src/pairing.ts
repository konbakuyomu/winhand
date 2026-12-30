import { authorizationServer, grantPc, listGrants, revokeGrants } from "./auth";
import { attach, detach, policies } from "./access";
import { claimPairCode, listPcs, newPairCode, pairPc, secretEquals, sha256Hex, validName } from "./pcs";

// All transitions run in one reserved DO. Never use eventually consistent KV to
// decide which of two simultaneous claims wins. Keep only the poll secret hash.
const duration = 10 * 60 * 1000;
type PairState = "waiting" | "approved" | "denied" | "cancelled" | "claiming" | "claimed" | "uncertain";
export type Review = { id:string; name:string; system:string; code:string; state:PairState; expires:number; future?:{key:string;label:string;client:string}[] };
type Record = Review & { digest:string };
type Input = {
  op:"start"|"poll"|"cancel"|"claim"|"approve"|"deny"|"review"|"legacy"|"issue";
  origin:string; ip?:string; name?:string; system?:string; code?:string; id?:string; proof?:string; replace?:boolean; reviewed?:string;
};
export function pairing(env: Env, input: Input) {
  return env.BRIDGE.get(env.BRIDGE.idFromName("control:pairing")).fetch("https://bridge/pairing", {
    method: "POST", body: JSON.stringify(input),
  });
}
function result(value:unknown, status=200) {
  return Response.json(value,{status,headers:{"cache-control":"private, no-store"}});
}
const fail=(error:string,status=400)=>result({error},status);
const conflict=()=>fail("名称已在使用。请在新电脑上换一个名称，原电脑保持不变。",409);
const expired=()=>fail("请求不存在或已过期。请在新电脑重新生成短码。",410);
const key=(code:string)=>"pending:"+code;
const uuid=/^[a-f0-9-]{36}$/;

export async function purgeExpired(storage:DurableObjectStorage) {
  let next=Infinity;
  for (const [k,v] of await storage.list<{expires:number}>()) {
    if (k.startsWith("policy:")) continue;
    if (v.expires<=Date.now()) await storage.delete(k);
    else next=Math.min(next,v.expires);
  }
  if (Number.isFinite(next)) await storage.setAlarm(next);
}
async function remember(storage:DurableObjectStorage,k:string,v:{expires:number}) {
  const next=await storage.getAlarm();
  if (!next || next>v.expires) await storage.setAlarm(v.expires);
  await storage.put(k,v);
}
async function limited(storage:DurableObjectStorage,ip:string,action:string) {
  const k=action+":"+await sha256Hex(ip);
  const old=await storage.get<{count:number;expires:number}>(k);
  const budget=old && old.expires>Date.now()?old:{count:0,expires:Date.now()+60000};
  if (++budget.count>12) return true;
  await remember(storage,k,budget);
  return false;
}
async function register(env:Env,origin:string,name:string,replace:boolean,store:DurableObjectStorage,allowed:string[]=[]) {
  const pcs=await listPcs(env);
  if (pcs.includes(name) && (!replace || (name==="default" && env.AGENT_TOKEN))) return conflict();
  // Old grants can survive a failed removal. Never silently give them a new machine.
  const server=authorizationServer(env,{pcs:[...new Set([...pcs,name])],legacy:Boolean(env.AGENT_TOKEN),origin});
  const oauth=server!.getOAuthApi(env);
  const old=(await listGrants(oauth)).filter(g=>grantPc(origin,g)===name);
  if ((await revokeGrants(oauth,old)).failed) return fail("旧授权未能全部撤销，请在管理中心核对。",503);
  await detach(store,name);
  if (replace) {
    const closed=await env.BRIDGE.get(env.BRIDGE.idFromName("pc:"+name)).fetch("https://bridge/disconnect",{method:"POST"});
    if (!closed.ok) return fail("未能确认原连接已断开。请复查设备。",503);
    await env.OAUTH_KV.delete("winhand:label:"+name);
  }
  const token=await pairPc(env,name);
  await attach(store,name,allowed);
  const base=origin+"/pc/"+name;
  return result({state:"claimed",name,token,agent_url:base.replace(/^http/,"ws")+"/agent",
    mcp_url:base+"/mcp",status_url:base+"/status.json"});
}
export async function pairingStorage(input:Input,storage:DurableObjectStorage,env:Env):Promise<Response> {
  const {op,origin,name="",system="",code="",proof="",ip=""}=input;
  const expires=Date.now()+duration;
  if (op==="issue") {
    const value=await newPairCode(env,name);
    const entry={expires,replace:input.replace===true};
    await remember(storage,"legacy:"+await sha256Hex(value),entry);
    return result({code:value});
  }
  if (op==="legacy") {
    const k="legacy:"+await sha256Hex(code);
    const info=await storage.get<{replace:boolean;expires:number;used?:boolean}>(k);
    if (info?.used || (info && info.expires<=Date.now())) return expired();
    const pc=await claimPairCode(env,code);
    if (!pc) return expired();
    const used={expires,used:true};
    await remember(storage,k,used);
    return register(env,origin,pc,info?.replace===true,storage);
  }
  if ((op==="start"||op==="review") && await limited(storage,ip,op)) return fail("尝试次数过多，一分钟后重试。",429);
  if (op==="start") {
    if (!validName(name)|| !system || system.length>100 || /[\u0000-\u001f\u202a-\u202e\u2066-\u2069]/.test(system))
      return fail("请检查系统信息和电脑名称。名称仅限小写字母、数字与中间的连字符，最长 32 个字符。");
    // Check for collisions only after owner authentication. The public endpoint
    // must give the same answer whether a target already exists or not.
    const proof=crypto.randomUUID()+crypto.randomUUID();
    for (let i=0;i<10;i++) {
      const n=crypto.getRandomValues(new Uint32Array(1))[0];
      if (n>=4294000000) continue;
      const code=String(n%1000000).padStart(6,"0");
      if (await storage.get(key(code))) continue;
      const item:Record={id:crypto.randomUUID(),name,system,code,expires,state:"waiting",digest:await sha256Hex(proof)};
      await remember(storage,key(code),item);
      return result({id:item.id,code,expires,proof,verify_url:origin+"/confirm?code="+code,state:item.state});
    }
    return fail("暂时无法生成短码，请重试。",503);
  }
  if (!/^\d{6}$/.test(code)) return expired();
  const item=await storage.get<Record>(key(code));
  if (!item || item.expires<=Date.now()) return expired();
  const {digest,...view}=item;
  if (op==="review" || op==="approve") {
    const future=(await policies(storage)).filter(p=>p.future && !p.excluded.includes(item.name))
      .map(({key,label,client})=>({key,label,client}));
    if (op==="review") return result({...view,future,occupied:(await listPcs(env)).includes(item.name)});
    if ((input.reviewed??"")!==future.map(p=>p.key).join(",")) return fail("未来授权范围有变化，请重新输入短码核对。",409);
    item.future=future;
  }
  if (item.id!==input.id || !uuid.test(item.id)) return expired();
  if (op==="approve" || op==="deny") {
    if (item.state!=="waiting") return fail("该请求已处理。请核对最新状态。",409);
    if (op==="approve" && (await listPcs(env)).includes(item.name)) return conflict();
    item.state=op==="approve"?"approved":"denied";
  } else {
    if (!proof || !(await secretEquals(await sha256Hex(proof),digest))) return expired();
    if (op==="poll") return result({state:item.state,expires:item.expires});
    if (op==="cancel" && ["waiting","approved"].includes(item.state)) item.state="cancelled";
    else if (op==="claim" && item.state==="approved") {
      if ((await listPcs(env)).includes(item.name)) return conflict();
      item.state="claiming";
      await storage.put(key(code),item);
      const registered=await register(env,origin,item.name,false,storage,item.future?.map(p=>p.key))
        .catch(()=>fail("登记结果未知，请先核对管理中心。",503));
      item.state=registered.ok?"claimed":"uncertain";
      await storage.put(key(code),item);
      return registered;
    } else return result({state:item.state,error:"当前状态无法领取或取消。"},409);
  }
  await storage.put(key(code),item);
  return result({...view,state:item.state,future:item.future});
}
