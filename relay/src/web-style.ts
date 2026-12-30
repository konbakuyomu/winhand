export const style = `
:root{color-scheme:light dark;--bg:light-dark(#f4f6fa,#1d2430);--card:light-dark(white,#272f3c);--ink:light-dark(#202939,#f1f5ff);--muted:light-dark(#586478,#bac6d8);--line:light-dark(#dce2ed,#414b5d);--blue:light-dark(#3058c5,#acc6ff);--on:light-dark(white,#13264e);--wash:light-dark(#eaf0ff,#2b4165);--ok:light-dark(#09734b,#69dfae);--error:light-dark(#b13238,#ffaba9)}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 "Segoe UI Variable","Segoe UI","Microsoft YaHei UI",sans-serif;overflow-wrap:anywhere}
[hidden],#feedback:empty,#setup:not([open]){display:none!important}
.wrap{width:min(100% - 48px,1024px);margin:auto}
header{background:#1c2b44;color:#f7faff}header .wrap,nav,.brand,nav a,.row,.mini,.device,.path,.copy{display:flex;align-items:center;gap:14px}
header .wrap{min-height:66px;gap:28px}header a,header button{color:inherit}header form,.push{margin-left:auto}
.brand{font:bold 20px "Segoe UI",sans-serif;gap:9px}nav a{min-height:66px;border-bottom:3px solid transparent;padding:3px 10px 0;gap:7px}
nav a[aria-current]{border-color:#abc4ff;font-weight:600}
nav a:hover,header button:hover{background:#304569}header button{border-color:#526079}
main.wrap{padding:32px 0 48px}h1,h2,p{margin:0}h1{font-size:26px;letter-spacing:-.4px}h2{font-size:18px;margin:24px 0 10px}
p,small{color:var(--muted)}p{margin:12px 0}small{font-size:13px;display:block}a{color:var(--blue);text-decoration:none}
button,.action,input{font:inherit;border:1px solid var(--line);border-radius:7px;background:transparent;color:inherit;padding:8px 14px;max-width:100%}
button,.action{display:inline-flex;gap:6px;align-items:center;justify-content:center;font-size:14px;font-weight:500;cursor:pointer}
button:hover,.action:hover,summary:hover{background:var(--wash)}button:disabled{opacity:.55}.primary{background:var(--blue);color:var(--on);border-color:transparent}.primary:hover{background:var(--blue);filter:brightness(.93)}
input{background:var(--card);width:100%;display:block;margin:6px 0 16px;font-size:16px}label{display:block;margin:18px 0 5px;font-size:14px}
.digits{font:600 34px/1.7 Consolas,monospace;letter-spacing:.08em}
.scope{display:flex;justify-content:space-between;gap:12px;align-items:center}.scope select{font:inherit;padding:8px;border-radius:6px;flex:none}
.future input{width:18px;height:18px;display:inline;vertical-align:middle;margin:0 8px 0 0}
.full{width:100%}.end{justify-content:flex-end}.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;margin:16px 0 24px}
.padded{padding:clamp(18px,4vw,34px)}.padded h2{margin-top:0}.panel>p:only-child{padding:10px 18px}
.welcome{display:grid;align-items:center;gap:9%;grid-template-columns:1fr .93fr;max-width:920px;margin:clamp(30px,10vh,128px) auto}
.welcome h1{font-size:clamp(26px,3vw,34px);margin-top:20px}.welcome .action{margin:12px 0}.welcome p:last-child{font-size:13px}
.focus{max-width:540px;margin:5vh auto}.mini{margin:22px 0}.mini b,.path b{flex:1;position:relative;border-top:1px solid var(--blue)}.mini b{max-width:64px}.path b{color:var(--ok);border-color:currentColor}
.mini b:after,.path b:after{content:"";width:6px;height:6px;position:absolute;right:0;top:-4px;transform:rotate(45deg);border:solid;border-width:1px 1px 0 0}
svg{display:block;width:18px;height:18px;fill:none;stroke:currentColor;stroke-linejoin:round;stroke-linecap:round;stroke-width:1.7;flex:none}
i{background:var(--wash);color:var(--blue);display:inline-grid;place-items:center;width:42px;height:42px;border-radius:10px;flex:none}i svg{width:23px;height:23px}
details,[data-detail]{padding:15px 20px}summary{cursor:pointer;font-weight:500}details+details,article+article,[data-detail],#signal{border-top:1px solid var(--line)}
article:first-child{border-radius:12px 12px 0 0}article:last-child{border-radius:0 0 12px 12px}article:only-child{border-radius:12px}
article:has([aria-pressed=true]){background:color-mix(in srgb,var(--wash) 52%,var(--card));box-shadow:inset 3px 0 var(--blue)}
.device{padding:16px 20px;gap:22px}.device>[data-select]{flex:1;gap:12px;text-align:left;justify-content:flex-start;border:none;padding:0;font-size:16px}
.status{color:var(--muted);font-size:14px}.status:before,#total:before{content:"";display:inline-block;border-radius:100%;background:currentColor;width:7px;height:7px;margin-right:6px}
[data-online=true] .status,#total{color:var(--ok)}.device>small{width:110px}.row{flex-wrap:wrap}.row h2{margin:3px 0}
[data-toggle=address]{border-color:transparent;color:var(--blue)}.path{padding:26px;gap:22px}.path div{display:flex;align-items:center;gap:10px;max-width:26%}
.path .broken{color:var(--error);border-top-style:dashed}.path .idle{color:var(--muted);border-top-style:dashed}
.path b em{position:absolute;width:9px;height:9px;top:-5px;border-radius:50%;margin-left:-4px}
#signal{padding:12px 20px;font-size:14px;color:var(--muted)}.error,.danger{color:var(--error)}.info,#feedback{color:var(--blue)}
.warning,.error,.info{padding:12px;border-radius:8px;background:color-mix(in srgb,currentColor 8%,var(--card))}
.warning{color:light-dark(#905305,#ffcd88)}.copy{justify-content:space-between;flex-wrap:wrap;margin:8px 0}code{font:14px/1.6 Consolas,monospace;user-select:all}
@media(max-width:780px){.device>small{display:none}.device{gap:14px}.path div{flex-direction:column;text-align:center}.wrap{width:calc(100% - 28px)}.welcome{gap:30px}header .wrap{gap:12px}}
@media(max-width:640px){header .wrap{flex-wrap:wrap;padding:12px 0;gap:10px}header .wrap:has(nav){padding-bottom:0}nav{order:3;width:100%;justify-content:space-between;gap:0}nav a{padding-inline:6px;min-height:46px}
.welcome{display:block;margin:0}.welcome h1{margin-top:0}main.wrap{padding-top:20px}.device{flex-wrap:wrap;padding:12px 14px}.device>.row{width:100%;justify-content:flex-end}
h1{font-size:21px}.row{gap:6px}button,.action,summary{min-height:44px}summary{padding-top:8px}.path{padding:18px 9px;gap:6px;font-size:13px}.path b{min-width:15px}
.path i{width:36px;height:36px}details,[data-detail]{padding:10px 14px}.mini{gap:7px}.mini b{min-width:12px}.focus .mini{flex-wrap:wrap}
#total{font-size:12px}.primary{padding-inline:11px}.brand{font-size:18px}}
`;
