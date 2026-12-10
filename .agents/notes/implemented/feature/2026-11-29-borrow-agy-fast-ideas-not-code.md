# Agent Note: 文件工具只借 agy-fast 的三处做法，不引入它的代码

Status: implemented

## Problem

2026-11-29，用户问：要不要把 INK-Q/agy-fast（v0.3.3，MIT，TypeScript，Node ≥20）里搜索和改文件的逻辑整合进 winhand。

agy-fast 是 Google Antigravity 的 MCP 插件，有 5 个工具：batch_search（一次最多 20 个文本、正则、文件名、模糊路径和只读 git 查询）、apply_edits（多文件多处修改，可部分写入，可按行号定位，可改完跑验证命令）、quick_outline 和 read_slices（15 种格式的提纲加行段）、run_checks（并发跑命令）。它的收益建立在 Antigravity 的两个前提上：

- 每次 MCP、edit_file、run_command 调用都要串行过一次约 1.5–2 秒的安全检查，所以把 N 次操作打成一包，等待就降到 1/N；
- 工具回复超过约 8.8 KB 会落盘成 output.txt，模型要多一轮去读，所以它把每次回复压在 8.8 KB 以内。

winhand 的处境不同：

- 客户端是云端 Claude Code 和 Codex，经中转调用 Windows 上的 Python 服务端；
- `fs_read`、`fs_search` 等标了只读，Claude Code 会把同一轮里的只读调用并行执行（`agent/src/winhand/tool_hints.py`）；
- 单个回复的预算约 4 万字节。

要回答的是：在这些条件下，agy-fast 的哪些机制 winhand 确实缺、而且值得做，用什么方式拿过来。

## Decision

- **不引入 agy-fast 的代码，也不把它作为本机 MCP 挂到 `mcp_call` 后面。** 只借三处思路，在 `agent/src/winhand/fs.py` 里用 Python 给现有工具加参数，不加新工具：
  1. `fs_read(path, ranges=[[起, 止], …])` 一次读同一文件的几段，文件只读一次（`fs_read_ranges`）。
  2. `fs_read(path 或 paths, outline=true)` 给带起止行的提纲，只做 Markdown 和 Python（标准库 `ast`）（`fs_outline`）。
  3. `fs_edit` 改不上时一次报全：多处修改里一处失败，后面几处照样检查，一次列出；原文出现多处时列出行号（`_plan`、`_apply_edit`）。
- **`fs_edit` 顺序应用的语义不变。** 后一处可以匹配前一处改出来的文字。agy-fast 让每一处都对原文定位、重叠就拒绝，没有照搬。
- **维持 0.8.0 的取舍，不做 `fs_search` 一次多个查询。** 取舍记在 `codestable/epics/001-x-使用复盘四轮强化/issues/003-x-第3轮文件和服务器.md`「与方案的偏差」。
- 实现安排、质量承诺和验证在 `codestable/issues/011-o-文件工具多段读提纲与一次报全.md`。

## 依据

讨论在 parley 讨论间 t48 进行。astra（gpt-6.2-astra）和 agy-neon（gemini-4-neon-high）各自读了 winhand（2fa924f）、agy-fast（ad06f32）和 25 天的调用日志，互相看过答案后跟进两轮，结论一致。

调用日志：`~/.winhand/activity`，11-02 至 11-29，99,881 次调用。

- 同一文件、不同起始行、1.5 秒内相邻的 `fs_read` 有 595 组，其中 583 组段与段之间有没读的行。现在的 `paths=[…]` 每个文件都从第 1 行读，覆盖不了这种需求。
- 「提纲式」搜索 1,240 次（`^#+ `、`^def|^class` 等），975 次是 Markdown 标题，代码符号只有 265 次。所以提纲先做 Markdown 和 Python，不搬 agy-fast 那套 3,300 多行、15 种格式的扫描器。
- `fs_edit` 7,493 次，失败 175 次（2.3%）：
  - 找不到原文 161 次，出现多处 10 次；
  - 91 次多处修改失败里，52 次卡在中间某处，后面几处没检查；
  - 16 次失败后，10 分钟内同一文件又失败。
- 相邻的多次 `fs_search`：
  - 570 组里只有 213 组在服务端真的同时执行；
  - 去掉跨项目的以后，每组平均 2.2 次；
  - 能合成「一个模式 + 多个路径」的只有 24 组、50 次。

日志每个字段只留前 240 字，也没有会话编号，所以上面的数只证明有这类需求，收益要上线后再量。

**相关笔记的审计（2026-11-29）：**

- [context-per-file-delta](../../implemented/feature/2026-11-17-context-per-file-delta.md)：部分重叠。那里给超长规则文件出的是 `#` 标题目录，不跳过代码块；这次的提纲是 `fs_read` 的能力，两处暂不合并。
- [stay-on-winhand-not-pi-bridge](../../implemented/architecture/2026-11-17-stay-on-winhand-not-pi-bridge.md)：无关，那篇讲的是传输和平台。做法相同：拿外部项目对照，只借思路。
- [files-through-one-link](../../implemented/feature/2026-11-01-files-through-one-link.md)：无关。这次复用它留下的逐文件读守卫，不改它。

## Alternatives considered

- **直接引入 agy-fast 的 TypeScript 代码。** 最强的理由：现成，有测试，一次拿到 5 个工具；中转本来就用 TS。否掉的原因：
  - Windows 上的 Python agent 要多带 Node ≥20 和语言间调用，违反 11-17 复盘「不加新语言」（`docs/reviews/2026-11-17-usage-review.md` 第五节）；
  - 它的 apply_edits 遇到非 UTF-8 文件直接拒改（agy-fast 的 src/tools/apply-edits.ts 约 2055 行），而 winhand 要改 GBK 的嵌入式源码；
  - 它自己读盘，绕过 winhand 的逐文件读守卫。
- **作为本机 MCP 挂到 `mcp_call` 后面。** 最强的理由：接入最快，顶层工具数不变。否掉的原因：
  - `mcp_call` 只按「服务名 + 工具名 + 参数」判规则（`agent/src/winhand/actions.py`），不逐个文件判读，`.env`、密钥目录这类读保护会失效；
  - `mcp_call` 没有只读标记，Claude Code 不会并行；
  - 8.8 KB 落盘在这里只会白多一轮。
- **`fs_search(queries=[{path, pattern, …}])`。** 最强的理由：AI 在 `run` 脚本里组合搜索 650 次；这样做还能把这些搜索拉回逐文件读守卫底下。否掉的原因：
  - 同一轮的只读调用已经并行，打包省下的只是几次往返，0.8.0 就为此没做；
  - 这次的数据没推翻它：每组平均 2.2 次，真正同时执行的不到四成；
  - 要做就得把守卫里搜索结果的过滤（`agent/src/winhand/guard.py` 的 `_filter_search`）改成按每个子查询分别过滤。

  重新考虑的触发条件：客户端不再并行执行只读调用，或者复盘量出组合搜索确实多花了往返时间。
- **`fs_edit(partial=true)`，先写能改的文件。** 最强的理由：30 次多文件修改失败里，27 次其他文件本可以先写，共 55 个文件，重发时要再传一遍它们的参数。否掉的原因：
  - 25 天才 55 个文件；
  - 全成或全不改是有意的取舍；
  - 已有统一补丁的调用方可以用 `fs_apply_patch(partial=true)`。

  重新考虑的触发条件：下次复盘里这类失败超过每天 2 次。
- **按行号定位，加 50 行内的偏移恢复。** 最强的理由：原文重复时不用贴大段上下文。否掉的原因：出现多处 25 天只有 10 次，列出行号就够 AI 加上下文重试。
- **其余几项。** 改完当场跑验证命令、430 行的只读 git 白名单、8.8 KB 上限、glob 里 `a|b` 的自动纠错，都不做：
  - `run` 加守卫已经覆盖验证命令和 git 查询；
  - 4 万字节预算是按 Claude Code 的结果上限定的；
  - 1,603 次 glob 参数里一次 `|` 都没有，倒有 575 次已经用了花括号。
- **完全不做。** 最强的理由：文件层报错率只有 0.5%–2.3%，真正的大头在叫醒和规矩瘦身。否掉的原因：多段读和提纲有每天几十次的需求，改动只在 `fs.py` 和 `server.py`，不碰中转和守卫，成本低。

## Consequences

- **收益**：
  - 读长 Markdown、Python 文件时，AI 先拿一两千字节的提纲，再只读要的几段，不用整页往下翻，也不用在 `run` 里写 `Select-String '^#+ '`；
  - 同一文件的几段一次读完，少几次经中转的来回；
  - 多处修改改不上时一次知道所有对不上的地方，少重试一两轮。
- **代价与已知上限**：
  - 提纲只认 Markdown 的 ATX 标题和 Python。C、TypeScript、Rust 等给空提纲，下次复盘里对其他扩展名的提纲式搜索超过每天 5 次时，在 `fs_outline` 里按扩展名加按行匹配的规则；
  - Markdown 不认 `===`、`---` 下划线式标题；
  - Python 语法错误时退回按行匹配，只给起始行；
  - 提纲超出字数时整层丢掉最深的层级，不做按比例分配。真实文档里最大的 510 KB、133 条，用不到这一步；用真实文档拼成的 5 MB 文件只剩一级标题，提示 AI 用 `ranges` 读某一节，不提示调大 `max_chars`（会撞上客户端单个结果的上限）；
  - 常驻工具 `fs_read` 多了两个参数，说明各一行；
  - 报错变长：只有前 3 处失败带最接近的原文，其余只给第一句；
  - 两个新参数默认关闭，不带它们的调用和以前逐字段一样。
- **兼容**：`ranges` 也认 `"10-20,40-60"`、`["10-20"]`、一对平铺的 `[10, 20]` 和 JSON 文本（`agent/src/winhand/aliases.py` 的 `_ranges`），以免客户端把嵌套数组传成字符串。
- **收益怎么量**：`docs/reviews/tools/activity_stats.py` 的「File tools (issue 011)」一段给出提纲式搜索、同文件相邻读和改错后又改错的次数，上线两周后和 11-02 至 11-29 的基线比。量不出变化就如实记下。

## Testing

- `agent/tests/test_fs_outline_ranges.py`：
  - 一次报全、单处失败的报错照旧、只有前 3 处带最接近的原文、出现多处时列行号（含 CRLF 文件和超过 10 处）、多文件时逐个文件列出；
  - 多段读的行号、合并与截断、只读一次文件、GBK、CRLF、BOM、字数上限和续读提示、非法输入、工具层的几种写法和参数冲突；
  - Markdown 提纲跳过代码块和 YAML 头、各种编码和换行下的行号、Python 提纲从装饰器起算、语法错误退回、其他文件给空提纲、先丢最深层级；
  - 工具层的单文件和多文件提纲、参数冲突，以及读规则保护的文件带 `outline`、`ranges` 照样被拒。
- 现有测试不改一行：整套 pytest 1054 个通过（Linux，88 个只在 Windows 上跑的跳过）。
