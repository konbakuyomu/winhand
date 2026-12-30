# WinHand

> **读者：** 第一次接手 WinHand 的开发者：它现在是什么、一次典型使用怎样发生、各块能力在哪、边界在哪。
> 部署和接入在 `README.md`，参数和用法的完整说明在 `docs/guide.md` 等几篇，给 AI 的完整指南是 `help()`。这里写的是“为什么这样、改的时候要守住什么”。目标全景在 `vision/`（还是骨架）。

---

## 这个项目是什么

WinHand 让 AI 通过一个 MCP 服务操作一台 Windows 电脑：跑命令和长任务，驱动调试器、串口这类交互程序，读写并在沙箱和电脑之间传文件，操作桌面程序；同时把电脑主人写给 AI 的规矩、技能和守卫规则交给每个连上来的客户端，主人在电脑前时 AI 给主人让路。

连上来的客户端有两类：

- **本机客户端**：这台电脑上的 Codex、Claude Desktop、Claude Code，用 stdio 或本机 HTTP 直连。
- **经中转的客户端**：claude.ai 连接器和云端 Claude Code 会话，经中转到达电脑。中转是 Cloudflare Worker，或者跑在自己服务器上的同一份代码。电脑主动用 WebSocket 连出去，不开任何入站端口。一个中转可以连多台电脑，每台电脑一个连接器地址 `https://<域名>/pc/<名称>/mcp`。

两类客户端用的是同一套工具，只在等待上限这类地方有区别。

## 一次典型使用

云端会话里的 AI 要在电脑上改一个固件项目：

1. 先调 `context(path)`，拿到这个目录适用的规矩、技能和守卫规则。
2. 用 `run` 编译。编译超过 40 秒时，`run` 先回一个编号，AI 用 `job_status` 一段段地等（见 [长任务与等待](waiting.md)）。
3. 编译产物用一次性链接下载到自己的沙箱里分析，改好的补丁再用链接传回去（见 [文件进出电脑](files.md)）。
4. 烧录工具只有图形界面时，用 `ui` 按名字点按钮。第一次操作这个程序前，电脑上弹窗问主人（见 [桌面](desktop.md)）。
5. 主人这时正在用鼠标，AI 的点击先等主人停手。主人觉得不对就按 Ctrl+Alt+Shift+Backspace，AI 的桌面操作停一分钟。

## 能力地图

| 想做的事 | 用什么 | 深入读 |
|---|---|---|
| 跑命令、等长任务、知道任务卡没卡住 | `run`、`job_start`、`job_status` | [waiting.md](waiting.md) |
| 驱动交互程序：gdb、串口、REPL、menuconfig、要登录的安装程序 | 会话 `session_*`、profile | `docs/guide.md`「会话：驱动交互程序」「Profile」 |
| 读写文件，在沙箱和电脑之间传文件，操作别的服务器 | `fs_*`、一次性链接、`remote_run`、`remote_copy` | [files.md](files.md) |
| 操作桌面程序 | `ui`、`ocr`、`input`、`screenshot`、`window` | [desktop.md](desktop.md) |
| 拿到主人写的规矩和技能，动作前按规则裁决 | `context`、`skill`、守卫、本机 hooks | `docs/rules-and-guards.md` |
| 用密钥但看不到它，结果里不泄露秘密 | `secrets=[…]`、`secret_prompt`、脱敏 | `docs/guide.md`「工具一览」的秘密一行、「输出脱敏」 |
| 用电脑上已有的其他 MCP 服务 | `mcp_tools`、`mcp_call`、`/mcp/<名称>` | `docs/local-mcp.md` |

上面三块有单独的页，其余几块在这里说清要点：

- **交互程序（会话）。** 调试器、串口控制台、REPL 要来回对话，还常常停在一个等待点不出声。WinHand 把它们都当作会话：
  - 用真终端（ConPTY）启动，程序以为有人在屏幕前；也能接 COM 口和 TCP 端口。
  - 每次调用都给出状态（`running`、`awaiting_input`、`needs_user`、`idle`、`blocked`、`exited`）和下一步建议。`needs_user` 是要密码、验证码或浏览器登录，必须交给人，AI 不能编。
  - 输出按绝对位置编号，读过的不重复，也不漏。
  - 接一个新工具只要写一份 TOML profile。
- **规矩、技能与守卫。**
  - `context(path)` 按 Codex 和 Claude Code 各自的读法，返回这台电脑上的规矩、技能，以及对这个目录生效的守卫规则。云端会话还可以靠 SessionStart hook 在开场就带上这些内容。
  - 规矩按文件给增量。再调 `context(since=上次的 digest)` 时：
    - 整份没变，只回 `unchanged`；
    - 变了的话，没变的文件只给路径、行数和指纹（`unchanged: true`）；只在末尾追加了内容的文件，给 `appended_after_line` 和新加的行；
    - digest 按没截断的全文算。电脑上记最近 64 份，winhand 重启后对不上，就给全文。
  - 超过预算的文件给 `#` 标题目录（最多 60 条）加文件的最后一段；`truncated` 写明给了哪几行，剩下的用哪条 `fs_read` 读。以前截掉的是后面，正好是主人最新追加的授权。取舍见 `.agents/notes/implemented/feature/2026-11-17-context-per-file-delta.md`。
  - 技能分三步：找全、摆少、要用时搜（`agent/src/winhand/skills.py`）。
    - 找全：一张来源表，按各家自己的读法读项目链、用户目录，以及已启用的 Claude Code 和 Codex 插件。每个技能有一个说明它在哪里的 id。读目录有预算，按调用自己的 CPU 时间算，同时发出几个调用也不互相挤占；读不完时 context() 和 skill(query=…) 的回答里会写「可能不全」。
    - 摆少：开场、context() 和 instructions 只给一张能力地图，包括钉住的技能、8 个领域、带专属技能的项目，以及「先搜」的约定。context(path) 另外列出这个项目自己的技能。
    - 要用时搜：skill(query=…) 用中英文词在全机检索。没受信的项目不能顶替同名的用户技能。
    - 细节见 `docs/rules-and-guards.md`，取舍见 `.agents/notes/implemented/feature/2026-11-23-skill-sources-map-and-search.md`。
  - 会读写电脑的调用，执行前先被描述成一个动作（`command`、`input`、`write`、`edit`、`delete`、`move`、`read`、`mcp`），按 `~/.winhand/guards.toml`（以及项目目录里的 .winhand/guards.toml）裁决：拒绝、问人或附注。
  - `fs_op` 整个删文件夹时，同时按命令判断，看成 `Remove-Item -Recurse`，所以写给命令的“禁止批量删除”规则也管得到它。
  - 认命令时，引号里的搜索模式不算数：`Select-String -Pattern '…'`，以及 `rg`、`grep`、`findstr` 的模式参数和 `-e` 后面的引号内容，判断前换成 `x`。这样 `-Pattern '…|rm'` 这类搜索不会被当成删除命令。以下照旧看：
    - 双引号里带 `$(` 或反引号的，因为会执行；
    - `rg --pre` 之后的参数，因为 `rg` 会对每个文件跑那个程序。

    这只减少误伤，规则本身一条不改。
  - 内置第 7 条规则（`winhand (built in)`）：登录信息不交给模型，读、写、改、删、移都拒。
    - 覆盖：colab-cli 的 token.json 和 sessions.json、gcloud 配置目录、application_default_credentials.json、.git-credentials、.netrc、.docker/config.json、gh 的 hosts.yml、~/.ssh 下的 id_rsa、id_ed25519、id_ecdsa、Chrome、Edge、Firefox 的用户资料目录、1Password 的本地目录。
    - 规矩文件里 `@` 引用或链接到这些文件，主人批准了外部引用也不读。
  - 拒绝的第一行写明是哪个文件的第几条规则，以及原因的前 60 字，调用日志里看得到出处。
  - 本机 Codex、Claude Code 的 hooks，经 WinHand 的调用也照样运行。
- **密钥与脱敏。**
  - 密钥存在电脑上：`secret_prompt` 让人在掩码框里输入，程序用 `run(secrets=[名字])` 拿到值，AI 只知道名字。
  - 所有结果离开电脑前按 `[redact]` 和内置的令牌格式遮挡；写文件的工具拒绝写回遮挡占位符。
- **本机的其他 MCP 服务。** 电脑上已有的 MCP 服务，可以经主连接用 `mcp_call` 调用，也可以各自成为中转上的一个独立地址 `/mcp/<名称>`。

## 三个部分怎样连起来（当前）

```text
claude.ai 连接器 / 云端会话 ──HTTPS + OAuth──▶ 中转（Cloudflare Worker，或自己服务器上的 workerd + Caddy）
                         （每台电脑一个连接器）    │ 每台电脑一个 Durable Object；只透明转发 HTTP（含 SSE），不解析 MCP
                                                 ▼ WebSocket（各台电脑主动连出）
本机客户端 ──stdio / 本机 HTTP──▶ agent（Python，跑在电脑上）──▶ 终端、文件、进程、桌面、本机 MCP 服务
                                    ▲ 启动、更新
                                 桌面端（WinUI 托盘程序）：连接状态、调用时间线、会话
```

- **agent**（`agent/`）：所有工具都在这里。
- **中转**（`relay/`）：负责电脑清单与配对、OAuth、在线状态、一次性文件链接，以及断线时替正在执行的调用续传。转发的每个请求都加一个 `x-winhand-user` 头，agent 靠它认出经中转的调用。
  - 每台电脑的东西都在 `/pc/<名称>/` 下：`mcp`（和 `mcp/<服务>`）、`agent`、`t/<令牌>`、`hook/<事件>`、status.json。电脑看到的路径不带这个前缀，仍是 `/mcp` 等。
  - agent 不需要知道自己的名字：链接和 hook 的前缀取自它连接的地址去掉末尾的 `/agent`（`config.relay_base`）。`[relay] proxy` 可选填 `http(s)://`、`socks5://` 代理或 `ssh://<主机别名>` 跳板，由后端自己管理转发子进程，无需外部隧道脚本。
  - 公开首页提供安装、配对和登录入口。主人登录 `/manage` 后管理电脑、客户端与安全设置。显示名不改变单机地址、设备身份和既有登录。自托管升级探针仅供持有本地部署凭据的回环请求使用。
  - 部署：Cloudflare 用 Deploy 按钮，只要主人口令；自己的服务器用 `relay/selfhost/install.sh` 一条命令，再运行就是升级，先构建再换容器，检查不过自动回退。
- **桌面端**（`desktop/`）：日常就用它。
  - 侧栏保留概览、活动、安全和设置，有会话时显示会话与计数。连接工作台展示实际请求和返回。暂停保留连接并拒绝新的远程请求。程序审批在本机完成。设置保留诊断、启动、更新、本机数据和高级 MCP 服务。撤下密钥页，旧存储和调用兼容仍保留。
  - 改界面先读视觉规范 `desktop/DESIGN.md`。颜色只在 `desktop/windows/App.xaml` 里定义，坑点见 `codestable/notes/002-桌面端的主题画刷.md`。`desktop/scripts/Capture-Preview.ps1` 用假后端按页截图，深浅色都能截。
  - 安装包由 `vX.Y.Z` 标签触发 `.github/workflows/release.yml` 构建并签名。AI 碰不到 WinHand 自己的窗口，所以更新要主人在桌面端里点。发版和部署的步骤见 `codestable/notes/001-发版与部署.md`。

## 统一语言

- **主人**：电脑前的人，也是程序授权、守卫规则和密钥的所有者。
- **本机客户端 / 经中转的调用**：前者指这台电脑上的 stdio 或本机 HTTP，后者来自 claude.ai 连接器和云端会话。两者的等待上限不同。
- **会话**：一个交互程序的一次运行，带状态和游标。
- **后台任务**：`job_start` 起的任务，独立于 winhand 进程，winhand 重启也不丢。
- **游标**：输出的绝对位置。从同一个游标接着问时，只回新的内容。
- **一次性链接**：中转上的 `/pc/<电脑名称>/t/<令牌>`（单台电脑的旧部署是 `/t/<令牌>`），用一次就失效，文件内容不经过对话。
- **电脑名称**：一台电脑在中转上的名字，小写字母、数字和中间的连字符，最长 32 个字符。它出现在连接器地址里，所以不收中文。
- **配对**：新电脑发起，主人在浏览器核对六位短码和设备信息，明确批准后由持有独立凭据的安装实例领取一次。旧 PowerShell 命令仍可在管理中心生成，替换同名设备需另行确认。
- **设备令牌**：电脑连中转用的令牌，每台一个，由中转生成，中转只存哈希。
- **旧地址 / default**：中转设着 `AGENT_TOKEN` 时，单台电脑时代的 `/mcp`、`/agent`、`/t/…`、`/hook/…` 照常可用，指向一台叫 `default` 的电脑，也就是 `/pc/default/`。
- **暂存目录**：`~/.winhand/scratch`，AI 跨调用存文件的地方。不自动删：每周问主人一次，主人同意才把 14 天没动的文件夹移进回收站，见 [files.md](files.md)。
- **守卫**：`~/.winhand/guards.toml` 和项目目录里 .winhand/guards.toml 的规则，在动作执行前裁决。
- **程序授权**：AI 第一次操作某个程序前，先问主人。
- **让路、急停、边框**：主人在电脑前时，桌面操作的三层保护，见 [desktop.md](desktop.md)。

## 边界与考量

- **不改现有参数的含义。** 新能力用新参数或新取值打开，旧客户端的行为不变。例如等待上限的默认值没有提高，只对能长等的客户端放开。
- **开场说明不超过 4096 字符。** Claude Code 只保留 MCP instructions 的前 4096 个字符，所以开场只放要点，包括已存密钥的名字；完整指南在 `help()`。新功能写进 `help()`、工具说明和 `docs/` 下的文档，不往开场说明里塞；README 只放部署和接入。
- **开场就加载的工具按用量定。** 标 anthropic/alwaysLoad 的 12 个：`context`、`run`、`job_start`、`job_status`、`job_stop`、`history`、`fs_read`、`fs_write`、`fs_edit`、`fs_search`、`fs_find`、`fs_list`。其余的按需用 ToolSearch 取。2026-11-17 按 11-02 至 11-17 的用量调过：`remote_run` 13 天 0 次，拿掉；`job_stop` 215 次、`history` 67 次，加上。
- **单个结果约 4 万字节。** 按 UTF-8 字节算，一个中文字算 3 字节，接近它的 token 成本。读文件、搜索、命令输出到上限就停，并说明从哪里接着读。
- **单机入口透明转发。** 电脑离线时中转不能代答单机工具清单。统一连接器是单独的 MCP 资源。
- **各台电脑互不牵连。**
  - 每台电脑一块地址、一个设备令牌、一个 OAuth 资源（`/pc/<名称>/mcp`，RFC 8707、RFC 9728）。给一台签的令牌，别的电脑不认；授权页写明是哪台电脑。
  - 移除一台电脑，作废它的设备令牌、发给它的登录和它的连接，别的电脑不受影响。
  - `/fleet/mcp` 使用独立登录。只列获准电脑，工具发现和调用均要求明确的 `target`，每次查询这次登录的当前范围。只读在 agent 端单独分派，仅提供版本状态与专用目录的文本读取。未来设备默认关闭，明确启用后上限只读，审批时列出受益登录。见[统一连接器](../../docs/relay.md#统一连接器)。
  - OAuth 用同一个库的授权服务器加每台一个资源服务器。授权服务器的资源清单在构造时固定，所以按电脑清单构造，并在每个 isolate 里缓存。
- **CIMD 默认关。** 部署在受限地区机房的 Worker 去取 Claude 的元数据文档，会被转到「该地区不可用」的页面（2026-11-13）。关掉以后客户端走动态注册，中转不用访问 Claude。原来开着 CIMD 的部署（claude.ai 的登录是 CIMD 客户端，例如 LAX）必须保持 `CIMD=on`，否则那些登录刷新会失败。
- **设备信息需要验证。** 首页和 `/health` 不列电脑。网页会话、客户端登录和设备凭据分开管理。配对、移除、退出全部客户端和授权页共用口令错误计数。状态接口的范围见[离线等待](waiting.md#电脑不在线时)。
- **不是沙箱。** 守卫、程序授权、让路都只防误操作，挡不住刻意绕路：`run` 里的程序自己读写什么，守卫管不到。真正要隔离时，用系统权限或单独的账户。
- **长期质量约束：**
  - 可靠性：回复在路上丢了，也能核对和接上（`history()`、游标、任务编号跨重启连续），不让 AI 盲目重发。
  - 信息安全性：密钥的值不进对话；密钥库和程序授权文件，AI 的文件工具读不到也改不了。
  - 安全性：主人随时能叫停 AI 的桌面动作，急停键在 WinHand 一启动就生效。
  - 兼容性：规矩和 hooks 同时按 Codex、Claude Code 两种读法处理；不收进度的客户端仍是 40 秒的等待。

## 想深入时

- 想知道长任务怎么等，为什么经中转每次只能等 40 秒 → [waiting.md](waiting.md)
- 要在沙箱和电脑之间传很多文件或大文件，或者操作服务器 → [files.md](files.md)
- 要改桌面工具，或想弄清 AI 什么时候会停下来等人 → [desktop.md](desktop.md)
- 部署中转、接电脑、多台电脑的地址和安全设计 → `docs/relay.md`；自己的服务器 → `relay/selfhost/README.md`
- 为什么这样选、否掉了哪些做法 → `.agents/notes/`（多台电脑：`.agents/notes/implemented/architecture/2026-11-18-multi-pc-relay.md`）
- 这些能力是怎样一轮轮做出来、在电脑上怎样实测的 → `codestable/epics/001-x-使用复盘四轮强化/`、`codestable/epics/002-o-第二次复盘五轮强化/`、`codestable/epics/003-x-简单部署与多台电脑/`（003 已关闭，只作历史和证据）
