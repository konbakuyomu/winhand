import fs from 'node:fs/promises';
import path from 'node:path';
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';

export async function verifyFleet({call,ORIGIN,settings,dir,device,owner,signIn,formPost,rpc,register,pairOne}) {
  const resource=ORIGIN+'/fleet/mcp',procs=[];
  const meta=await call('/.well-known/oauth-protected-resource/fleet/mcp');
  assert.equal(meta.status,200);
  assert.equal((await meta.json()).resource,resource);
  const headers=token=>({authorization:'Bearer '+token,'content-type':'application/json',accept:'application/json, text/event-stream'});
  const query=(token,name,args={})=>call('/fleet/mcp',{method:'POST',headers:headers(token),
    body:JSON.stringify({jsonrpc:'2.0',id:9,method:'tools/call',params:{name,arguments:args}})});
  const invoke=async (token,target,tool,args={})=>(await query(token,'call_tool',{target,tool,arguments:args})).json();
  const available=async token=>JSON.parse((await (await query(token,'list_computers')).json()).result.content[0].text);
  const remove=name=>formPost('/remove',{name,passphrase:settings.OWNER_PASSPHRASE});
  const state=async name=>(await (await call('/status.json',{headers:owner})).json()).pcs.find(p=>p.name===name);
  async function waitFor(name,online) {
    for(let i=0;i<80;i++){
      if((await state(name))?.online===online)return;
      await delay(75);
    }
    assert.fail('agent state did not change');
  }
  async function connect(name, pair) {
    pair??=await pairOne(name);
    const child=spawn(process.env.WINHAND_TEST_AGENT_PYTHON,[fileURLToPath(new URL('fleet-agent.py',import.meta.url))],
      {env:{...process.env,WINHAND_HOME:path.join(dir,name)},windowsHide:true,stdio:['pipe','pipe','pipe']});
    procs.push(child);
    child.stdin.end(JSON.stringify({token:pair.token,proxy:settings.PROXY_TOKEN})+'\n');
    await new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>reject(Error('agent readiness timeout')),25000);
      child.stdout.on('data',data=>{if(data.toString().includes('ready')){clearTimeout(timer);resolve()}});
      child.stderr.on('data',()=>{});
      child.on('exit',()=>{clearTimeout(timer);reject(Error('agent stopped before ready'))});
    });
    await waitFor(name,true);
    return {pair,child};
  }
  const writes=async name=>fs.readFile(path.join(dir,name,'writes.txt'),'utf8').catch(e=>{if(e.code==='ENOENT')return '';throw e});
  try {
    await connect('pcx');
    const second=await connect('pcy');
    const x=await register(), y=await register();
    const tx=(await signIn(x,resource,owner,{'access:pcx':'full'})).tokens;
    const ty=(await signIn(y,resource,owner,{'access:pcy':'full'})).tokens;
    const X=tx.access_token,Y=ty.access_token;
    const refresh=refresh_token=>formPost('/oauth/token',{grant_type:'refresh_token',client_id:x.client_id,refresh_token,resource});
    assert.deepEqual(await available(X),[{target:'pcx',access:'full'}]);
    assert.deepEqual(await available(Y),[{target:'pcy',access:'full'}]);
    assert.equal((await rpc('/pc/pcx/mcp',X)).status,401);
    assert.equal((await invoke(X,'pcy','mark')).error.code,-32003);
    assert.equal((await invoke(X,undefined,'mark')).error.code,-32602);
    const fields=async()=>{
      const html=await (await call('/manage',{headers:owner})).text();
      const part=html.split('<details>').find(d=>d.includes(x.client_id)&&d.includes('action="/access"'));
      assert.ok(part,'owner sees X policy');
      return Object.fromEntries(['grant','name','revision'].map(k=>[k,part.match(new RegExp('name="'+k+'" value="([^"]+)"'))[1]]));
    };
    const edit=async values=>{
      const posted={...await fields(),...values};
      assert.equal((await formPost('/access',posted,owner)).status,303);
      assert.equal((await formPost('/access',posted,owner)).status,409,'reject stale edit');
    };
    await edit({'access:pcx':'full','access:pcy':'read'});
    const read=async target=>(await invoke(X,target,'read_shared',{name:'marker.txt'})).result.content[0].text;
    const results=await Promise.all(['pcx','pcy','pcy','pcx'].map(read));
    assert.deepEqual(results.map(r=>JSON.parse(r).text),['pcx','pcy','pcy','pcx']);
    const suffix=(await fields()).grant.slice(-8);
    const ids=new Set();
    for(const name of ['pcx','pcy']){
      const {events}=await state(name);
      assert.equal(events.length,4);
      for(const event of events){
        assert.deepEqual(Object.keys(event).sort(),['at','client','id','phase']);
        assert.equal(event.client,suffix);
        if(event.phase!=='request')continue;
        assert.ok(!ids.has(event.id));
        ids.add(event.id);
        assert.deepEqual(events.filter(e=>e.id===event.id).map(e=>e.phase),['request','response']);
      }
    }
    assert.equal(ids.size,4);
    assert.equal((await invoke(X,'pcy','mark')).error.code,-32003);
    assert.equal((await state('pcy')).events.length,4,'no request forwarded on denied write');
    assert.equal(await writes('pcy'),'');
    assert.equal((await invoke(Y,'pcy','mark')).result.isError,false);
    assert.equal(await writes('pcy'),'x');
    assert.equal(await writes('pcx'),'');
    const renewed=await (await refresh(tx.refresh_token)).json();
    assert.deepEqual(await available(renewed.access_token),await available(X));
    await edit({'access:pcx':'read','access:pcy':'full',future:'read'});
    assert.equal((await invoke(X,'pcx','mark')).error.code,-32003);
    assert.equal((await invoke(X,'pcy','mark')).result.isError,false);
    assert.equal(await writes('pcy'),'xx');
    assert.equal(await writes('pcx'),'');
    console.log('PASS two Python tunnels: independent selection, concurrent reads, downgrade, controlled writes and refresh');
    const stopped=once(second.child,'exit');
    second.child.kill();
    await stopped;
    await waitFor('pcy',false);
    assert.equal((await invoke(X,'pcy','mark')).error.code,-32000);
    assert.equal(JSON.parse(await read('pcx')).text,'pcx');
    await connect('pcy',second.pair);
    assert.equal(JSON.parse(await read('pcy')).text,'pcy');
    assert.equal(await writes('pcy'),'xx');
    assert.equal(await writes('pcx'),'');
    console.log('PASS four correlated request/response pairs, no fallback or replay across B disconnect and reconnect');
    for(const action of ['deny','approve']){
      const pending=await (await device('start',{name:'future',system:'Windows test'})).json();
      const page=await (await call('/confirm?code='+pending.code,{headers:owner})).text();
      assert.ok(page.includes(x.client_id) && !page.includes(y.client_id));
      const reviewed=page.match(/name="reviewed" value="([^"]+)"/)[1];
      const {code,id}=pending;
      if(action==='approve') assert.equal((await formPost('/confirm',{action,code,id},owner)).status,409);
      assert.equal((await formPost('/confirm',{action,code,id,reviewed},owner)).status,200);
      assert.equal((await device('claim',pending)).status,action==='deny'?409:200);
      const future=(await available(X)).find(e=>e.target==='future');
      assert.equal(future?.access,action==='deny'?undefined:'read');
      assert.equal((await available(Y)).length,1);
    }
    await edit({'access:pcx':'read'});
    assert.deepEqual(await available(X),[{target:'pcx',access:'read'}]);
    assert.equal((await invoke(renewed.access_token,'pcy','mark')).error.code,-32003);
    assert.equal((await formPost('/revoke',await fields(),owner)).status,303);
    assert.equal((await query(X,'list_computers')).status,401);
    assert.equal((await refresh(renewed.refresh_token)).status,400);
    assert.equal((await invoke(Y,'pcy','mark')).result.isError,false);
    assert.equal(await writes('pcy'),'xxx');
    assert.equal(await writes('pcx'),'');
    await remove('future'); await remove('pcx'); await remove('pcy');
    console.log('PASS owner preview, reject then approve future read, stop expansion, revoke X, preserve Y');
  } finally {for(const p of procs) if(p.exitCode===null) p.kill()}
}
