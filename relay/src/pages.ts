import { icon } from "./brand";
import { style } from "./web-style";
import type { Review } from "./pairing";
import { FLEET, type Policy } from "./access";

const escape = (value: string) =>
  value.replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);

export type PcView = {
  name:string; label:string; online:boolean|null; version:string|null; offlineForMs:number|null; legacy:boolean;
};
type Client = {pc:string|null; id:string; client:string; label:string; created:number;policy:Policy|null};
export type HomeView = {
  origin:string; pcs:PcView[]; clients:Client[]|null;
  command?:{name:string;line:string}; notice?:{text:string;error?:boolean}; openSetup?:boolean; replace?:string;
};

const paths = {
  pc:"M3 4h18v13H3zM8 21h8m-4-4v4", key:"M5 5l7-3 7 3v6q0 6-7 11-7-5-7-11zM9 11l2 2 4-5",
  cloud:"M7 19a5 5 0 0 1-1-10 6 6 0 0 1 12 1 4.5 4.5 0 0 1 0 9z",
  terminal:"M3 4h18v16H3zM7 9l3 3-3 3m6 0h4",add:"M12 4v16M4 12h16",
  client:"M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  link:"M10 14a4 4 0 0 0 6 0l4-4a4 4 0 0 0-6-6l-2 2M14 10a4 4 0 0 0-6 0l-4 4a4 4 0 0 0 6 6l2-2",
};
const glyph=(key:keyof typeof paths)=>`<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[key]}"/></svg>`;
const badge=(key:keyof typeof paths)=>`<i>${glyph(key)}</i>`;
const pass=`<label>主人口令<input type="password" autocomplete="current-password" name="passphrase" required></label>`;
const hidden=(key:string,value:string)=>`<input type="hidden" name="${key}" value="${escape(value)}">`;
const alert=(s?:string)=>s?`<p class="error" role="alert">${escape(s)}</p>`:"";
const logo=`<img src="${icon}" width="30" height="30" alt="">`;

export function page(title:string, body:string, manage=false) {
  return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${escape(title)} · WinHand</title><link rel="icon" href="${icon}"><style>${style}</style><script defer src="/winhand.js"></script></head>
<body><header><div class="wrap"><a href="${manage?"/manage":"/"}" class="brand">${logo}WinHand</a>
${manage?`<nav><a href="#computers">${glyph("pc")}电脑</a><a href="#clients">${glyph("client")}客户端</a><a href="#safety">${glyph("key")}安全</a></nav>
<form method="post" action="/logout"><button>退出网页</button></form>`:`<span>${escape(title)}</span>`}</div></header>
<main class="wrap" ${manage?'data-private="true"':""}>${body}</main></body></html>`;
}

export function landingPage(error?:string,next="/manage") {
  return page("Windows 远程协作",`<div class="welcome"><section><div class="mini">${badge("terminal")}<b></b>${logo}<b></b>${badge("pc")}</div>
<h1>让 AI 访问指定的电脑</h1><p>用 WinHand 管理你的 Windows 电脑，选择哪些客户端可以操作桌面、运行命令和读写文件。</p>
<a class="primary action" href="https://github.com/konbakuyomu/winhand/releases/latest" rel="noreferrer">下载 Windows 安装包 ↗</a>
<p>安装后填写此网站的地址，打开浏览器或扫描屏幕上的二维码。</p>
<div class="row"><a href="/confirm">确认新电脑 →</a><a href="/manage?tab=clients#clients">连接 AI 客户端 →</a></div></section>
<form action="/login" method="post" class="panel padded"><h2>${next.startsWith("/confirm")?"登录后核对新电脑":"进入管理中心"}</h2>
<p>验证主人身份后，查看电脑与客户端授权。</p>${alert(error)}${hidden("next",next)}${pass}<button class="primary full">登录管理中心</button></form></div>`);
}

export function confirmation(origin:string,item?:Review & {occupied?:boolean},error?:string) {
  const states={waiting:"核对新电脑",approved:"已批准，请回到电脑等待连接",denied:"已拒绝添加",cancelled:"安装者已取消",claimed:"安装程序已领取，请核对上线状态",claiming:"正在登记设备",uncertain:"登记未确认，请到管理中心复查"};
  const body=item?`<h1>${states[item.state]}</h1><p>中转服务 · ${escape(origin)}</p>
<div class="mini">${badge("pc")}<strong>${escape(item.name)}</strong></div><p>设备报告的系统 · ${escape(item.system)}</p>
<small>请与新电脑上显示的数字逐位核对</small><strong class="digits">${escape(item.code.slice(0,3))} ${escape(item.code.slice(3))}</strong>
${item.state==="waiting"?`<p>没有发起这次安装，请拒绝。</p>
${item.future?.length?`<p class="warning">批准后，下列客户端将获得本机只读权限</p>${item.future.map(p=>`<p>${escape(p.label)} · ${escape(p.client)} · ${escape(p.key.slice(-8))}</p>`).join("")}`:"<p>只登记这台电脑。AI 客户端需另行授权。</p>"}
${item.occupied?alert("已有同名电脑。请拒绝本次请求，在新电脑上换一个名称。"):""}
<form method="post" action="/confirm">${hidden("code",item.code)}${hidden("id",item.id)}${hidden("reviewed",item.future?.map(p=>p.key).join(",")??"")}
<div class="row end"><button name="action" value="deny">拒绝</button>
${item.occupied?"":'<button class="primary" name="action" value="approve">确认添加</button>'}</div></form>`:""}`:
    `<h1>确认新电脑</h1><p>输入 WinHand 安装窗口中的六位短码。下一步会显示电脑名称和系统信息。</p>
    ${alert(error)}<form method="post" action="/confirm"><label>配对码<input name="code" autocomplete="one-time-code" inputmode="numeric" maxlength="7" required placeholder="000 000"></label>
    <button class="primary full">核对电脑</button></form>`;
  return page("添加电脑",`<section class="focus panel padded" data-sensitive>${body}<p><a href="/manage">返回管理中心</a></p></section>`);
}

function levels(names:string[],old?:Policy) {
  return `<p>只读可查看设备状态和 shared-readonly 目录中的共享文本。完整权限可运行命令、读写文件和操作桌面，仍须遵守本机规则。</p>
  ${names.map(name=>`<label class="scope">${escape(name)}<select name="access:${escape(name)}">
  ${[["none","未授权"],["read","只读"],["full","完整权限"]].map(([k,v])=>
    `<option value="${k}"${(old?.devices[name]??"none")===k?" selected":""}>${v}</option>`).join("")}</select></label>`).join("")}
  <label class="future"><input type="checkbox" name="future" value="read" ${old?.future?"checked":""}>也允许以后通过向导添加的电脑 · 仅只读</label>
  <small>取消后不再扩展，已授权的电脑仍以上方选择为准。被单独移除的电脑不会自动重新加入。</small>`;
}
export function consentPage(opts:{handle:string;client:string;clientId:string;redirect:string;pc:string;error?:string;names?:string[]}) {
  return page("客户端授权",`<section class="focus panel padded" data-sensitive><h1>${opts.names?"选择允许访问的电脑":"允许访问这台电脑吗？"}</h1>
<div class="mini">${badge("terminal")}<strong>${escape(opts.client)}</strong><b></b>电脑 <strong>${opts.names?"按下方选择":escape(opts.pc||"default")}</strong></div>
<small>客户端标识 · ${escape(opts.clientId)}</small>
${opts.names?"":'<p class="warning">允许后可运行命令、读写文件、操作桌面和使用已启用的本机服务。请核对客户端和电脑。</p>'}
<p>授权后返回</p><code>${escape(opts.redirect)}</code>${alert(opts.error)}
<form method="post" action="/authorize">${hidden("handle",opts.handle)}${opts.names?levels(opts.names):""}${pass}
<div class="row end"><button name="action" value="deny" formnovalidate>拒绝</button>
<button class="primary" name="action" value="approve">授权访问</button></div></form></section>`);
}

function copy(text:string){
  return `<div class="copy"><code>${escape(text)}</code><button type="button" data-copy>复制</button></div>`;
}

function computer(pc:PcView,v:HomeView){
  const access=v.clients?.filter(c=>c.pc===pc.name || (c.policy && Object.hasOwn(c.policy.devices,pc.name)));
  const count=access?.length;
  const state=pc.online===null?"状态未知":pc.online?"在线":"离线";
  return `<article data-pc="${pc.name}" data-online="${pc.online}"><div class="device">
<button type="button" data-select aria-pressed="false">${badge("pc")}<span><strong>${escape(pc.label)}</strong>
<small>${pc.name===pc.label?"Windows":pc.name}<span data-version>${pc.version?" · "+escape(pc.version):""}</span></small></span></button>
<span class="status">${state}</span><small>${count===undefined?"权限暂不可用":count?count+" 项授权":"尚未授权"}</small>
<div class="row"><button type="button" data-toggle="address">${glyph("link")}连接地址</button><button type="button" data-toggle="edit">管理</button></div></div>
<div data-detail="address" hidden><small>单机连接器 · 仅限 ${pc.name}</small>${copy(v.origin+"/pc/"+pc.name+"/mcp")}
${pc.legacy?"旧默认地址也指向这台电脑。":""}</div>
<form data-detail="edit" method="post" action="/rename" hidden>${hidden("name",pc.name)}
<label>显示名 · 连接地址中的 ${pc.name} 保持不变<input name="label" value="${escape(pc.label)}" maxlength="48" required></label>
<button class="primary">保存显示名</button> <a href="#clients">查看客户端授权</a>
${access?.map(c=>`<small>${escape(c.label)} · ${escape(c.id.slice(-8))} · ${c.policy?.devices[pc.name]==="read"?"只读":"完整权限"}</small>`).join("")??""}</form></article>`;
}

function grant(c:Client,names:string[]) {
  return `<details><summary><strong>${escape(c.label)}</strong> · ${c.pc===FLEET?"统一连接器":escape(c.pc??"待核实")} · ${escape(c.id.slice(-8))}</summary>
<p>客户端标识 <code>${escape(c.client)}</code></p>
${c.policy?`<form method="post" action="/access">${hidden("name",FLEET)}${hidden("grant",c.id)}${hidden("revision",c.policy.revision)}
${levels(names,c.policy)}<p data-changes role="status"></p><button class="primary">确认保存范围</button> <button type="reset">取消修改</button></form>`:""}
<p>撤销这次登录覆盖的全部权限。其他登录保留，已开始的操作不会回滚。</p>
<form action="/revoke" method="post">${hidden("grant",c.id)}${hidden("name",c.pc??"")}<button class="danger">确认撤销本次登录</button></form></details>`;
}

function setup(v:HomeView) {
  return `<details id="setup" class="panel" ${v.openSetup||v.command||v.replace||!v.pcs.length?"open":""}><summary>添加电脑</summary>
<p>打开新电脑的 WinHand，填写 <strong>${escape(v.origin)}</strong>，扫码或输入安装窗口里的短码。</p>
<a href="/confirm" class="action primary">输入六位短码</a>
<details ${v.command||v.replace||v.notice?.error?"open":""}><summary>高级方式 · PowerShell 安装命令</summary>
<p>在新电脑上打开 PowerShell，运行下方生成的一次性安装命令。命令只在 10 分钟内有效，请勿分享。</p>
<form action="/pair" method="post"><label>电脑名称<input name="name" placeholder="例如 office-pc" maxlength="32" required pattern="[a-z0-9]([a-z0-9\\-]{0,30}[a-z0-9])?" value="${escape(v.replace??"")}" ${v.replace?"readonly":""}></label>
${v.replace?hidden("replace",v.replace)+alert("该名称已在使用。建议取消并换名。领取命令将断开原设备、替换令牌并撤销原电脑的客户端授权。"):""}
${pass}<button class="primary">${v.replace?"确认替换并生成命令":"生成安装命令"}</button> <a href="/manage">取消</a></form>
${v.command?`<p>仅在 ${escape(v.command.name)} 上运行一次</p>${copy(v.command.line)}`:""}</details></details>`;
}

export function homePage(v:HomeView){
  return page("管理中心",`${v.notice?`<p role="alert" class="${v.notice.error?"error":"info"}">${escape(v.notice.text)}</p>`:""}
<p id="feedback" role="status"></p>
<section id="computers"><div class="row"><h1>我的电脑</h1><span id="total">${v.pcs.filter(pc=>pc.online).length} 台在线</span>
<button type="button" class="primary push" id="add">${glyph("add")}添加电脑</button></div>
${setup(v)}
${v.pcs.length?`<div class="panel">${v.pcs.map(pc=>computer(pc,v)).join("")}</div>
<div class="row"><h2>连接路径</h2><small id="selection" class="push"></small></div>
<div class="panel"><div class="path"><div>${badge("terminal")}<strong id="source">客户端</strong></div><b></b>
<div>${badge("cloud")}<strong>中转服务</strong></div><b></b><div>${badge("pc")}<strong id="dest"></strong></div></div>
<div id="signal" role="status">正在核对状态…</div></div>`:"<p>还没有电脑。请先添加第一台。</p>"}</section>
<section id="clients"><h1>客户端授权</h1><p>在客户端添加远程 MCP 服务。统一连接器可选择多台电脑，单机地址请在「电脑」中复制。</p>
${v.pcs.length?copy(v.origin+"/fleet/mcp"):'<a href="/confirm">请先添加一台电脑</a>'}
<div class="panel">${v.clients===null?'<p class="error">暂时读不到登录记录。<a href="/manage#clients">重试</a></p>':v.clients.length?v.clients.map(c=>grant(c,v.pcs.map(p=>p.name))).join(""):"<p>暂无客户端登录。</p>"}</div></section>
<section id="safety"><h1>安全</h1><h2>客户端登录</h2>
<details class="panel"><summary>退出全部客户端登录</summary><p>所有电脑的客户端都需要重新授权，设备仍保持连接。</p>
<form action="/signout" method="post">${pass}<button class="danger">确认全部退出</button></form></details>
${v.pcs.length?`<h2>移除电脑</h2><div class="panel">${v.pcs.map(pc=>`<details><summary>移除 ${escape(pc.label)} · ${pc.name}</summary>
<p>设备令牌、连接和登录会失效，重新使用需要配对。${pc.legacy?"旧默认令牌另需在部署端停用。":""}</p>
<form action="/remove" method="post">${hidden("name",pc.name)}${pass}<button class="danger">确认移除 ${pc.name}</button></form></details>`).join("")}</div>`:""}</section>`,true);
}
