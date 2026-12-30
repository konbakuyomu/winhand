export const script = `
const $ = (s,root=document)=>root.querySelector(s);
const $$ = s=>Array.from(document.querySelectorAll(s));
// Navigating to /manage#clients from the same document only changes the
// fragment. Fetch the new grant revisions and membership before editing again.
function reviewManagement(destination){
 const target=new URL(destination,location.href);
 if(target.pathname!==location.pathname||target.search!==location.search){
  location.replace(target);
  return;
 }
 history.replaceState(null,'',target);
 location.reload();
}
// Keep safe input and focus in place on a known refusal. A lost response
// does not tell us whether a write ran. Always re-read before another try.
document.addEventListener('submit',async event=>{
 const form=event.target, path=form.getAttribute('action');
 if(form.getAttribute('aria-busy')==='true'){event.preventDefault();return}
 form.setAttribute('aria-busy','true');
 const submit=event.submitter||$('button',form);
 const label=submit.textContent;
 submit.textContent='正在提交…';
 if(!['/rename','/access','/revoke','/remove','/signout'].includes(path))return;
 event.preventDefault();
 const body=new URLSearchParams(new FormData(form));
 submit.disabled=true;
 const tab=path==='/rename'?'':path==='/access'||path==='/revoke'?'#clients':'#safety';
 const destination=path==='/rename'?'/manage?pc='+encodeURIComponent(body.get('name')):'/manage'+tab;
 const message=$('[data-result]',form)||document.createElement('p');
 message.dataset.result='';message.setAttribute('role','alert');message.className='error';message.tabIndex=-1;
 message.hidden=true;form.append(message);
 const password=$('input[type=password]',form);
 if(password)password.value='';
 let reason='没有收到操作结果。';
 try{
  const response=await fetch(path,{method:'POST',body,redirect:'manual',cache:'no-store',signal:AbortSignal.timeout(15000)});
  if(response.ok||response.type==='opaqueredirect'){
   reviewManagement(destination);
   return;
  }
  const html=response.headers.get('content-type')?.includes('text/html');
  const raw=await response.text();
  reason=(html?new DOMParser().parseFromString(raw,'text/html').querySelector('[role=alert]')?.textContent:raw)||reason;
  if([400,401,429].includes(response.status)&&!(response.status===401&&!password)){
   form.removeAttribute('aria-busy');submit.textContent=label;submit.disabled=false;
   message.textContent=reason;message.hidden=false;
   (password||$('input:not([type=hidden])',form)||message).focus();
   return;
  }
 }catch{}
 submit.textContent='请先复查';
 const link=document.createElement('a');link.href=destination;link.textContent='重新核对实际状态';
 link.onclick=event=>{
  if(event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
  event.preventDefault();
  reviewManagement(destination);
 };
 message.textContent=reason+' ';message.append(link);message.hidden=false;link.focus();
});
for(const form of $$('form[action="/access"]')){
 form.onchange=()=>{
  const changes=[];
  for(const sel of form.querySelectorAll('select')){
   const before=Array.from(sel.options).find(o=>o.defaultSelected);
   if(before!==sel.selectedOptions[0])changes.push(sel.name.slice(7)+' · '+before.text+' → '+sel.selectedOptions[0].text);
  }
  const future=form.elements.future;
  if(future.checked!==future.defaultChecked)changes.push(future.checked?'未来新增电脑将授予只读权限':'停止授权未来设备');
  $('[data-changes]',form).textContent=changes.join(' / ');
 };
 form.onreset=()=>$('[data-changes]',form).textContent='';
}
document.addEventListener('click',async event=>{
 const button=event.target.closest('[data-copy]');
 if(!button)return;
 const field=$('code',button.parentElement);
 try{await navigator.clipboard.writeText(field.textContent);button.textContent='已复制'}
 catch{window.getSelection()?.selectAllChildren(field);button.textContent='请手动复制'}
 setTimeout(()=>button.textContent='复制',3200);
});
function manage(){
 const rows=$$('[data-pc]');
 const latest=new Map();
 let motion=[];
 let chosen=rows.find(r=>r.dataset.pc===new URLSearchParams(location.search).get('pc'))||rows[0];
 function select(row){
  if(chosen!==row){motion.forEach(a=>a.cancel());motion=[]}
  chosen=row;
  rows.forEach(r=>$('[data-select]',r).setAttribute('aria-pressed',String(r===row)));
  $('#selection').textContent=row.dataset.pc;
  $('#dest').textContent=$('strong',row).textContent;
  const offline=row.dataset.online==='false', unknown=row.dataset.online==='null';
  $('.path b').className='idle';
  $('.path b:last-of-type').className=offline?'broken':unknown?'idle':'';
  const {event,paused}=latest.get(row.dataset.pc)||{};
  $('#source').textContent=event&&!offline&&!unknown?'登录 '+event.client:'客户端';
  $('#signal').textContent=offline?'中转服务与这台电脑已断开，请检查托盘中的连接状态。':unknown?'暂时无法确认设备状态，正在重试。':
    paused?'本机已暂停控制。请在 Windows 托盘恢复。':event?({request:'请求 → 已转发至电脑',response:'返回 ← 中转已收到结果',failed:'请求未完成，请核对电脑活动'}[event.phase]):'设备已连接 · 客户端登录情况见「客户端」';
 }
 function routeEvent(row,pc) {
  const previous=latest.get(pc.name);
  const event=pc.events?.at(-1);
  latest.set(pc.name,{event,paused:pc.paused});
  if(!previous||row!==chosen||!event||!pc.online||pc.paused||event.phase==='failed'||document.hidden||
    $('#computers').hidden||matchMedia('(prefers-reduced-motion: reduce)').matches)return;
  const fresh=pc.events.filter(e=>!previous.event || e.at>previous.event.at ||
    (e.at===previous.event.at && e.id===previous.event.id && e.phase==='response' && previous.event.phase==='request'));
  if(!fresh.length)return;
  motion.forEach(a=>a.cancel());motion=[];
  let delay=0;
  for(const step of fresh.filter(e=>e.id===event.id)){
   const back=step.phase==='response';
   for(const line of back?$$('.path b').reverse():$$('.path b')){
    const point=document.createElement('em');line.append(point);
    const move=point.animate([{left:back?'100%':'0%',background:back?'#538fff':'#11bd81'},
     {left:back?'0%':'100%',background:back?'#538fff':'#11bd81'}],{duration:350,delay});
    move.onfinish=move.oncancel=()=>point.remove();motion.push(move);delay+=320;
   }
  }
 }
 function tab(){
  const id=['clients','safety'].includes(location.hash.slice(1))?location.hash.slice(1):'computers';
  for(const a of $$('nav a')){
   const active=a.hash==='#'+id;
   $(a.hash).hidden=!active;
   if(active)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');
  }
 }
 addEventListener('hashchange',tab);tab();
 for(const row of rows){
  $('[data-select]',row).onclick=()=>select(row);
  for(const b of row.querySelectorAll('[data-toggle]'))b.onclick=()=>{
   select(row);
   for(const field of $$('[data-detail]'))field.hidden=!(field.parentElement===row&&field.dataset.detail===b.dataset.toggle&&field.hidden);
  };
 }
 if(chosen)select(chosen);
 $('#add').onclick=()=>{$('#setup').open=true;$('#setup a').focus()};
 async function update(){
  try{
   if(document.hidden)return;
   const response=await fetch('/status.json',{cache:'no-store',signal:AbortSignal.timeout(7000)});
   if(response.status===401){location.replace('/');return}
   if(!response.ok)throw Error();
   const data=await response.json();
   const current=new Map(data.pcs.map(pc=>[pc.name,pc]));
   if(rows.length!==current.size||rows.some(r=>!current.has(r.dataset.pc))){
    for(const r of rows){r.dataset.online='null';$('.status',r).textContent='待核对'}
    $('#total').textContent='清单已变化';
    $('#feedback').textContent='设备清单已更新，请刷新页面。';return;
   }
   for(const r of rows){
    const pc=current.get(r.dataset.pc);
    routeEvent(r,pc);
    r.dataset.online=String(pc.online);
    $('.status',r).textContent=pc.online===null?'状态未知':pc.online?'在线':'离线';
    $('[data-version]',r).textContent=pc.version?' · '+pc.version:'';
   }
   $('#total').textContent=data.pcs.filter(p=>p.online).length+' 台在线';
   $('#feedback').textContent='';
  }catch{
   for(const r of rows){r.dataset.online='null';$('.status',r).textContent='状态未知'}
   $('#total').textContent='状态未知';$('#feedback').textContent='暂时无法更新，正在重试。';
  }finally{if(chosen)select(chosen);setTimeout(update,3500)}
 }
 setTimeout(update,4000);
}
if($('[data-private]'))manage();
if($('[data-private],[data-sensitive]')){
 addEventListener('pagehide',()=>document.body.hidden=true);
 addEventListener('pageshow',e=>{if(e.persisted)location.replace('/manage')});
}
`;
