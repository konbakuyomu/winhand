---
kind: issue
title: "中转连接内建可选代理与 SSH 跳板：收拢外部隧道启动脚本"
type: ff
status: closed
created: 2026-11-29
---

# 中转连接内建可选代理与 SSH 跳板

原先在网络环境需要经代理或 SSH 跳板访问自托管中转时，只能在应用外另挂一套 PowerShell 启动脚本和 Node CONNECT 转发进程，既会在 Windows 11 开机时弹出终端窗口，又与桌面端自带的 `Run` 自启抢跑。现在把连接通道直接收进 `[relay] proxy` 与桌面端「中转」页，随 0.15.2 发出。

- 改动：
  - `agent/src/winhand/config.py`：`[relay]` 新增可选 `proxy` 字段及 `valid_relay_proxy` 校验（支持 `http(s)://`、`socks5(h)://` 与 `ssh://<主机别名>`，留空不写进 TOML）；
  - `agent/src/winhand/relay_client.py`、[`cli.py`](../../agent/src/winhand/cli.py)、[`desktop_backend.py`](../../agent/src/winhand/desktop_backend.py)：`_open_relay_socket` 支持直接传 HTTP/SOCKS 代理，或在 `ssh://` 模式下用 `CREATE_NO_WINDOW` 按需拉起 OpenSSH 本地随机端口转发并保持原中转域名的 `Host` / TLS SNI，断开或退出时自动回收子进程；
  - `desktop/windows/MainWindow.Settings.cs`、[`desktop/PROTOCOL.md`](../../desktop/PROTOCOL.md)：中转页增加「连接通道（可选）」输入框并接入 `set_relay`。
- 验证：
  - `uv --directory agent run pytest` 全量通过（新增 SSH 转发连接/保活回收/启动报错及 `set_relay` 代理保存与清空单测）；
  - `uv --directory agent run ruff check .` 与 `dotnet build desktop/windows/Winhand.Desktop.csproj -c Release` 通过。
- codestable：已同步 `codestable/spec/index.md`。
