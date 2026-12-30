// One mutable policy per multi-PC sign-in. Owner edits and new registrations
// serialize in the same DO. No permission comes from the browser's selected row.
export const FLEET = "@fleet";
export type Access = "read"|"full";
export type Policy = {
  key:string; client:string; label:string; revision:string; devices:Record<string,Access>;
  future:boolean; excluded:string[];
};
type Operation =
  | {op:"get";key:string}
  | {op:"put";policy:Policy;previous?:string}
  | {op:"delete";key:string}
  | {op:"detach";name:string};

export async function policyRequest(env:Env,op:Operation) {
  return env.BRIDGE.get(env.BRIDGE.idFromName("control:pairing")).fetch("https://bridge/policy", {
    method:"POST",body:JSON.stringify(op),
  });
}
export async function lookup(env: Env, key:string): Promise<Policy|null> {
  const r=await policyRequest(env,{op:"get",key});
  if (r.status===404) return null;
  if (!r.ok) throw Error("permission check failed");
  return r.json<Policy>();
}

const path=(id:string)=>"policy:"+id;
export async function policies(store:DurableObjectStorage) {
  return Array.from((await store.list<Policy>({prefix:"policy:"})).values());
}
export async function detach(store:DurableObjectStorage,name:string) {
  for (const p of await policies(store)) {
    if (!Object.hasOwn(p.devices,name)) continue;
    delete p.devices[name];
    if (!p.excluded.includes(name)) p.excluded.push(name);
    p.revision=crypto.randomUUID();
    await store.put(path(p.key),p);
  }
}
export async function attach(store:DurableObjectStorage,name:string,approved:string[]) {
  for (const p of await policies(store)) {
    if (!approved.includes(p.key) || !p.future || p.excluded.includes(name)) continue;
    p.devices[name]="read";
    p.revision=crypto.randomUUID();
    await store.put(path(p.key),p);
  }
}
export async function policyStorage(input:Operation,store:DurableObjectStorage) {
  if (input.op==="get") {
    const policy=await store.get<Policy>(path(input.key));
    return policy?Response.json(policy):new Response(null,{status:404});
  }
  if (input.op==="delete") await store.delete(path(input.key));
  if (input.op==="detach") await detach(store,input.name);
  if (input.op==="put") {
    const policy=input.policy;
    const old=await store.get<Policy>(path(policy.key));
    if (old?.revision!==input.previous) return new Response(null,{status:409});
    await store.put(path(policy.key),policy);
  }
  return new Response(null,{status:204});
}

export function fromForm(data:FormData,names:string[],client:string,label:string,old?:Policy):Policy {
  const devices:Policy["devices"]={};
  const excluded=new Set(old?.excluded);
  for (const name of names) {
    const level=data.get("access:"+name);
    if (level==="read" || level==="full") {
      devices[name]=level;
      excluded.delete(name);
    } else if (old && Object.hasOwn(old.devices,name)) excluded.add(name);
  }
  return {key:old?.key??crypto.randomUUID(),client,label,revision:crypto.randomUUID(),devices,
    future:data.get("future")==="read",excluded:[...excluded]};
}
