import type { OAuthAuthorizationServer } from "@cloudflare/workers-oauth-provider";
import { FLEET, lookup, type Access } from "./access";
import { OWNER, resourceServer, type Props } from "./auth";
import { listPcs, validName } from "./pcs";

type Identity = {client:string;grant:string;pc:string;access:Access};
type Dispatch=(pc:string,identity:Identity,request:Request)=>Promise<Response>;
const target={type:"string",description:"Exact stable name from list_computers. Never guess or use a display name."};
const tools=[
  {name:"list_computers",description:"List computers this sign-in can access and their current permission.",
    inputSchema:{type:"object",properties:{},additionalProperties:false}},
  {name:"list_tools",description:"Discover tools on one authorized computer.",
    inputSchema:{type:"object",properties:{target},required:["target"],additionalProperties:false}},
  {name:"call_tool",description:"Call one tool on the named computer. Always use the original target for jobs and follow-up requests.",
    inputSchema:{type:"object",properties:{target,tool:{type:"string"},arguments:{type:"object"}},required:["target","tool","arguments"],additionalProperties:false}},
];
const stringResult=(value:unknown)=>({content:[{type:"text",text:JSON.stringify(value)}]});

/** A stateless front door. A call never changes the target of another request. */
export function fleet(server:OAuthAuthorizationServer<Env>,origin:string,dispatch:Dispatch) {
  return resourceServer(server,origin,FLEET,false,{
    async fetch(request,env) {
      if (request.method!=="POST") return new Response(null,{status:405,headers:{allow:"POST"}});
      const token=request.headers.get("authorization")?.match(/^Bearer (\S+)$/i)?.[1];
      const record=token && await server.getOAuthApi(env).unwrapToken<Props>(token);
      const key=record && record.grant.props.policy;
      if (!record || record.userId!==OWNER || !key || record.grant.props.pc!==FLEET)
        return new Response("缺少授权，请重新登录。",{status:401});
      const rpc=await request.json<{method:string;id?:string|number;params?:any;jsonrpc:string}>().catch(()=>null);
      const id=rpc?.id??null;
      const send=(response:object)=>Response.json({jsonrpc:"2.0",id,...response},{headers:{"cache-control":"no-store"}});
      const error=(message:string,code=-32602)=>send({error:{code,message}});
      if (!rpc || rpc.jsonrpc!=="2.0" || typeof rpc.method!=="string") return error("Invalid request",-32600);
      const policy=await lookup(env,key);
      if (!policy || policy.client!==record.grant.clientId) return new Response("授权失效。",{status:401});
      if (rpc.method.startsWith("notifications/")) return new Response(null,{status:202});
      if (typeof id!=="string" && typeof id!=="number") return error("Request ID required",-32600);
      if (rpc.method==="initialize") {
        const offered=rpc.params?.protocolVersion;
        const protocolVersion=["2025-03-26","2025-06-18","2025-11-25"].includes(offered)?offered:"2025-11-25";
        return send({result:{protocolVersion,capabilities:{tools:{}},serverInfo:{name:"WinHand",version:"1.0"},
          instructions:"List computers, then list tools on the intended target. Use the same target for a task and its results."}});
      }
      if (rpc.method==="ping") return send({result:{}});
      if (rpc.method==="tools/list") return send({result:{tools}});
      if (rpc.method!=="tools/call") return error("Unknown method",-32601);
      const {name,arguments:args={}}=rpc.params??{};
      const pcs=await listPcs(env);
      if (name==="list_computers") {
        const allowed=pcs.filter(pc=>Object.hasOwn(policy.devices,pc));
        return send({result:stringResult(allowed.map(pc=>({target:pc,access:policy.devices[pc]})))});
      }
      if (name!=="list_tools" && name!=="call_tool") return error("Unknown tool");
      const pc=args?.target;
      if (typeof pc!=="string" || !validName(pc)) return error("Explicit target required.");
      if (!Object.hasOwn(policy.devices,pc) || !pcs.includes(pc)) return error("Computer not authorized.",-32003);
      const access=policy.devices[pc];
      const tool=name==="list_tools"?"list_tools":args.tool;
      const params=name==="list_tools"?{}:args.arguments;
      if (!tool || typeof tool!=="string" || !params || Array.isArray(params) || typeof params!=="object")
        return error("Provide a tool name and argument object.");
      if (access==="read" && !["list_tools","device_status","read_shared"].includes(tool))
        return error("Read-only access on this computer.",-32003);
      const body=JSON.stringify({jsonrpc:"2.0",method:"tools/call",id,params:{name:tool,arguments:params}});
      const scoped=new Request(request.url,{method:"POST",headers:{"content-type":"application/json"},body,signal:request.signal});
      const response=await dispatch(pc,{grant:record.grantId,client:record.grant.clientId,pc,access},scoped);
      if (!response.ok) return error(response.status===403?"Remote control paused.":"Computer offline or incompatible.",-32000);
      const result=await response.json<{content?:unknown[]}>().catch(()=>null);
      if (!result || !Array.isArray(result.content)) return error("Result unavailable. Verify the target before retrying.",-32000);
      return send({result:{...result,_meta:{"winhand/target":pc}}});
    },
  });
}
