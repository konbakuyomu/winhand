---
kind: issue
title: "Obsidian 走官方命令行"
type: feature
status: open
created: 2026-12-12
---

# Obsidian 走官方命令行

## 做成以后是什么样

AI 要在 Obsidian 里验收插件界面时，不再把窗口切到前台去按键、点鼠标，而是调 Obsidian 自带的命令行：执行命令、查快捷键绑定、读界面、截图，都不动主人的前台。winhand 不替它调，只在三个地方指路：

- **GUIDE 里一句**，点名 Obsidian 有命令行。
- **主人电脑上一个 `obsidian-cli` 技能**，只写在测试库上跑通过的做法。
- **回执里一行提示。** 真键鼠打到 Obsidian 时加；因为主人在用而被拒（`owner_active`）时也加，那正是该换路的时候。

**范围：**

- 包含：上面三处；命令行在主人电脑上的实测；用上以后重新统计 Obsidian 上的真键鼠次数。
- 不包含：winhand 自己包一层 Obsidian 工具；别的 Electron 程序；winhand 自己开调试口（决定笔记里否掉的那条）。

## 为什么现在做

[第二轮的决定笔记](../../../../.agents/notes/proposed/feature/2026-12-11-desktop-less-conflict-with-owner.md) 的第 2 件，主人 2026-12-12 确认。依据是日志（11-26 至 12-11）：227 次真键鼠里约 161 次打在 Obsidian 上，做的是设置页、命令面板、插件快捷键的界面验收。这些正好是命令行能做的事。

## 现状怎么工作

- GUIDE 写了「先用程序自己的命令行或接口」，没有点名哪个程序有。那半个月里没有一次经 `run` 调过 `obsidian`。
- 主人电脑（2026-12-12 02:20 查）：Obsidian 1.15.1，安装目录里有 `Obsidian.com`，`obsidian` 在 PATH 上（scoop 的转接程序）。登记的库有三个：主人的笔记库，和两个临时库 `vgb-sandbox-vault`、`notes-lab-vault`。
- 命令行开关开没开，从 `obsidian.json` 读不出来（里面只有 `vaults` 一个键）。主人说由他去开，开好了告诉 AI。

## 方案与实现安排

**先验证再写字。** 提示和技能里的每一条命令，都要先在测试库上跑通过才写进去。开关打开之前不写代码。

官方文档里核对过的语法（<https://obsidian.md/help/cli>，2026-12-12 读）：

- `vault=<名字或 id>` 必须是第一个参数，写在命令前面：`obsidian vault=Notes command id=…`。不给时，当前目录在某个库里就用那个库，否则用当前活动的库。
- Obsidian 必须在运行。没在运行时，第一条命令会把它启动起来；文档没说启动后会不会到前台。
- 和界面验收有关的命令：
  - `commands filter=<前缀>`、`command id=<命令 id>`；
  - `hotkeys`、`hotkey id=<命令 id>`；
  - `eval code=<js>`；
  - `plugin:reload id=<插件 id>`；
  - `dev:dom selector=<css>`（可加 `text`、`attr=`、`css=`、`total`、`all`）、`dev:screenshot path=<文件>`、`dev:console`、`dev:errors`；
  - `dev:cdp method=<CDP 方法> params=<json>`。
- 文档没有写退出码和报错格式，也没有安全说明。

落到 winhand 里的安排：

- **提示加在真键鼠的回执上**：`input`，`ui` 的 `click`，`steps` 里的 `click`、`keys`、`type`，`ocr` 的点击。后台 `ui` 动作不加，它们本来就不冲突。
- **目标怎么认**：调用给了窗口就看那个窗口的程序；没给就看动作之后的前台窗口。因为主人在用而被拒时，按同样的办法认。
- **提示写一行**：命令行能做什么，两条注意（Obsidian 已经在运行才调；`vault=` 写在最前面），技能叫什么。
- **程序表先只有 Obsidian 一项。** 写成表，是为了以后加第二个程序时不用改三处。
- **技能装在主人电脑的用户技能目录。** 这是仓库以外的改动，装之前问主人。

## 验证

主人打开开关以后做，在测试库上，Obsidian 已经开着测试库；全程经 winhand 的 `run(command='obsidian', args=[…])` 调：

1. `version`、`commands filter=` 能跑，中文输出不乱码。
2. `command id=` 执行一个命令，用 `eval` 或 `dev:dom` 读回效果。
3. `hotkey id=` 读到一个插件快捷键的绑定。
4. `dev:cdp` 发一个快捷键，读回界面确认生效。窗口在后面、被完全挡住、最小化，三种状态各做一次。
5. 窗口被完全挡住时，`dev:screenshot` 截到的是不是当前画面。
6. 上面每一步进行时：前台不变（每 5 毫秒看一次），低层钩子里没有注入的键鼠事件。
7. Obsidian 没在运行时调一条命令，看它启动后会不会到前台。只在主人同意时测一次。
8. 用上两周后，重新统计 Obsidian 上的真键鼠次数（原来 227 次里 161 次）。

第 4、5 条过不了，就回到决定笔记里「winhand 自己做 CDP 适配」那个备选，先和主人说。

## 执行记录

**2026-12-12：建票**，资料核对完，等主人打开开关。
