"""winhand configuration (~/.winhand/config.toml).

```toml
[mcp_servers.pyocd]                # served on its own at https://<relay>/mcp/pyocd
command = "uv"
args = ["--directory", 'D:\\Dev\\PYOCD调试MCP', "run", "pyocd-debug-mcp"]
env = {}
cwd = ""
enabled = true

[mcp_servers.docs]                 # an MCP server that already speaks HTTP on this machine
url = "http://127.0.0.1:8000/mcp"
headers = { Authorization = "Bearer ..." }

[relay]
url = "wss://mcp.example.com/agent"
device_token = "..."
# proxy = "http://127.0.0.1:7890"  # optional: http(s)/socks5 proxy, or ssh://<host-alias>

[redact]                           # masked in every tool result (see redact.py)
values = ["my-secret-domain.example"]
patterns = ['sk-[A-Za-z0-9]{20,}']
ssh_hosts = true                   # every HostName in ~/.ssh/config (and its Include files)
files = ['%LOCALAPPDATA%\\vps-fleet\\secrets\\*.env']   # values of KEY=VALUE lines
ipv4 = false                       # every IPv4 address except loopback

[tools]
mode = 'compact'                   # optional: high-use tools, help(tool) and call; default 'full'

[gateway]
enabled = false                    # new install; configs already containing services stay enabled

[context]                          # what context() reads (see workspace.py); all optional
formats = ['codex', 'claude-code'] # whose way of reading rules to follow
rules = ['D:\\notes\\agents.md']    # replaces the formats' global rule files ([] = none)
skills = ['~/.agents/skills', '~/.claude/skills', '~/.codex/skills']
repo_roots = ['D:\\code']           # where context(repo="owner/name") also looks for checkouts
external_imports = false           # follow a project's @imports out of the project without
                                   # Claude Code's approval for it
stdio_hint = false                 # also point stdio clients at context() in the instructions

[hooks]                            # Codex / Claude Code PreToolUse hooks run before winhand acts
sources = ['codex', 'claude-code'] # [] = run none; only hooks those tools trust ever run
timeout_s = 30                     # longest a hook may take
```

Guard rules live in their own file, ~/.winhand/guards.toml (see guard.py).
"""

from __future__ import annotations

import contextlib
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("WINHAND_HOME") or Path.home() / ".winhand")


def config_path() -> Path:
    return home() / "config.toml"


_PC_SPACE = re.compile(r"^(/pc/[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?)(?:/.*)?$")


def relay_base(url: str) -> str:
    """The public address space this computer has on its relay, from the agent's URL or any URL on
    the relay: wss://host/pc/home/agent -> https://host/pc/home (a relay with several computers);
    wss://host/agent -> https://host (the single-computer addresses). One-time links, hooks and the
    computer's MCP endpoints hang below it."""
    from urllib.parse import urlsplit

    parts = urlsplit(url.strip())
    if parts.scheme not in ("wss", "https", "ws", "http") or not parts.hostname:
        raise ValueError(f"not a relay URL: {url!r}")
    scheme = "https" if parts.scheme in ("wss", "https") else "http"
    space = _PC_SPACE.match(parts.path)
    return f"{scheme}://{parts.netloc}{space.group(1) if space else ''}"


SCRATCH_ENV = "WINHAND_SCRATCH"


def scratch_dir(raw: dict | None = None) -> Path:
    """winhand's own folder for files an AI keeps between calls (downloads, unpacked archives,
    build output to look at). The owner clears %TEMP% by hand, and twice files kept there were
    lost (2026-11-01 review). `[scratch] folder = "D:/..."` in config.toml puts it elsewhere.
    Nothing in it is deleted automatically."""
    if raw is None:
        with contextlib.suppress(Exception):
            raw = load().raw
    wanted = (
        ((raw or {}).get("scratch") or {}).get("folder")
        if isinstance((raw or {}).get("scratch"), dict)
        else None
    )
    folder = Path(os.path.expandvars(os.path.expanduser(str(wanted)))) if wanted else home() / "scratch"
    with contextlib.suppress(OSError):
        folder.mkdir(parents=True, exist_ok=True)
    return folder


@dataclass
class ServerEntry:
    """A local MCP server: a command speaking stdio, or a local HTTP endpoint (`url`)."""

    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    startup_timeout_s: float = 60.0
    idle_stop_minutes: float = 0.0  # 0 = keep it running once started
    description: str = ""
    call_timeout_s: float = 0.0  # 0 = no limit; otherwise a tool call is cancelled after this long
    # `uv run` servers: rebuild a project environment whose Python was removed (see venv_repair.py)
    repair_env: bool = True

    @property
    def kind(self) -> str:
        return "http" if self.url else "stdio"


NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def valid_name(name: str) -> bool:
    """Service names become URL paths (/mcp/<name>)."""
    return bool(NAME_RE.match(name))


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-_")[:64]
    return cleaned or "server"


def entry_from_dict(name: str, entry: dict) -> ServerEntry:
    return ServerEntry(
        name=name,
        command=str(entry.get("command") or ""),
        args=[str(a) for a in entry.get("args", [])],
        env={str(k): str(v) for k, v in (entry.get("env") or {}).items()},
        cwd=entry.get("cwd") or None,
        url=entry.get("url") or None,
        headers={str(k): str(v) for k, v in (entry.get("headers") or {}).items()},
        enabled=bool(entry.get("enabled", True)),
        startup_timeout_s=float(entry.get("startup_timeout_s") or entry.get("startup_timeout_sec") or 60),
        idle_stop_minutes=float(entry.get("idle_stop_minutes") or 0),
        description=str(entry.get("description") or ""),
        call_timeout_s=float(entry.get("call_timeout_s") or 0),
        repair_env=entry.get("repair_env", True) is not False,
    )


_RELAY_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h", "ssh")


def valid_relay_proxy(value: str | None) -> str | None:
    """Normalize an optional `[relay] proxy` value (`http(s)://`, `socks5(h)://`, or `ssh://alias`)."""
    from urllib.parse import urlsplit

    raw = (value or "").strip()
    if not raw:
        return None
    if any(ch.isspace() for ch in raw):
        raise ValueError("连接通道不能包含空格")
    parts = urlsplit(raw)
    if parts.scheme.lower() not in _RELAY_PROXY_SCHEMES or not parts.hostname:
        raise ValueError("连接通道应以 http://、https://、socks5:// 或 ssh:// 开头")
    if parts.hostname.startswith("-"):
        raise ValueError("主机名不能以 - 开头")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError("连接通道端口格式不正确") from exc
    if parts.scheme.lower() == "ssh" and (parts.path not in ("", "/") or parts.query or parts.fragment):
        raise ValueError("SSH 跳板应形如 ssh://host-alias 或 ssh://user@host-alias:443")
    return raw


@dataclass
class Config:
    servers: list[ServerEntry] = field(default_factory=list)
    relay_url: str | None = None
    device_token: str | None = None
    relay_proxy: str | None = None
    raw: dict = field(default_factory=dict)
    # [redact]: values masked in everything handed back to the model (see redact.py)
    redact: dict = field(default_factory=dict)
    # [context]: how context() reads rules, skills and checkouts, and the stdio hint (see workspace.py)
    context: dict = field(default_factory=dict)
    # [hooks]: which Codex / Claude Code hooks run before winhand acts, and how long they may take
    hooks: dict = field(default_factory=dict)
    tool_mode: str = "full"
    gateway_enabled: bool | None = None  # no explicit choice in an old file

    @property
    def gateway_on(self) -> bool:
        return bool(self.servers) if self.gateway_enabled is None else self.gateway_enabled

    @property
    def offered_servers(self) -> list[ServerEntry]:
        """The runtime sees no services when off. Keep their settings for editing and masking."""
        return self.servers if self.gateway_on else []


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        return Config(gateway_enabled=False)
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    servers = [
        entry_from_dict(n, e) for n, e in (raw.get("mcp_servers") or {}).items() if isinstance(e, dict)
    ]
    known = {s.name for s in servers}
    # before 0.3 local servers lived under [gateway.servers]; they are moved on the next save
    for name, entry in (raw.get("gateway", {}).get("servers", {}) or {}).items():
        if isinstance(entry, dict) and name not in known:
            servers.append(entry_from_dict(name, entry))
    relay = raw.get("relay", {})
    redact = raw.get("redact") if isinstance(raw.get("redact"), dict) else {}
    context = raw.get("context") if isinstance(raw.get("context"), dict) else {}
    hooks = raw.get("hooks") if isinstance(raw.get("hooks"), dict) else {}
    mode = raw.get("tools", {}).get("mode", "full")
    enabled = raw.get("gateway", {}).get("enabled", bool(servers))
    if mode not in ("full", "compact"):
        raise ValueError("[tools] mode must be 'full' or 'compact'")
    if not isinstance(enabled, bool):
        raise ValueError("[gateway] enabled must be true or false")
    return Config(
        servers=servers,
        tool_mode=mode,
        gateway_enabled=enabled,
        relay_url=relay.get("url"),
        device_token=relay.get("device_token"),
        relay_proxy=str(relay.get("proxy") or "").strip() or None,
        raw=raw,
        redact=dict(redact),
        context=dict(context),
        hooks=dict(hooks),
    )


def _toml_str(value: str) -> str:
    if "'" not in value and "\n" not in value:
        return f"'{value}'"  # literal string: Windows backslashes stay as-is
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_toml_value(v)}" for k, v in value.items()) + " }"
    raise TypeError(f"cannot write {type(value).__name__} to TOML")


def _key(name: str) -> str:
    return name if name.replace("-", "").replace("_", "").isalnum() and name.isascii() else _toml_str(name)


def save(cfg: Config, path: Path | None = None) -> Path:
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# winhand configuration", ""]
    if cfg.relay_url or cfg.device_token or cfg.relay_proxy:
        lines.append("[relay]")
        if cfg.relay_url:
            lines.append(f"url = {_toml_value(cfg.relay_url)}")
        if cfg.device_token:
            lines.append(f"device_token = {_toml_value(cfg.device_token)}")
        if cfg.relay_proxy:
            lines.append(f"proxy = {_toml_value(cfg.relay_proxy)}")
        lines.append("")
    lines.extend(["[tools]", f"mode = {_toml_value(cfg.tool_mode)}", ""])
    lines.extend(["[gateway]", f"enabled = {_toml_value(cfg.gateway_on)}", ""])
    if cfg.redact:
        lines.append("[redact]")
        for key, value in cfg.redact.items():
            lines.append(f"{_key(key)} = {_toml_value(value)}")
        lines.append("")
    for name, section in (("context", cfg.context), ("hooks", cfg.hooks)):
        if section:
            lines.append(f"[{name}]")
            for key, value in section.items():
                lines.append(f"{_key(key)} = {_toml_value(value)}")
            lines.append("")
    for s in cfg.servers:
        lines.append(f"[mcp_servers.{_key(s.name)}]")
        if s.description:
            lines.append(f"description = {_toml_value(s.description)}")
        if s.url:
            lines.append(f"url = {_toml_value(s.url)}")
            if s.headers:
                lines.append(f"headers = {_toml_value(s.headers)}")
        else:
            lines.append(f"command = {_toml_value(s.command)}")
            lines.append(f"args = {_toml_value(s.args)}")
            if s.env:
                lines.append(f"env = {_toml_value(s.env)}")
            if s.cwd:
                lines.append(f"cwd = {_toml_value(s.cwd)}")
        lines.append(f"enabled = {_toml_value(s.enabled)}")
        if s.startup_timeout_s != 60:
            lines.append(f"startup_timeout_s = {_toml_value(s.startup_timeout_s)}")
        if s.idle_stop_minutes:
            lines.append(f"idle_stop_minutes = {_toml_value(s.idle_stop_minutes)}")
        if s.call_timeout_s:
            lines.append(f"call_timeout_s = {_toml_value(s.call_timeout_s)}")
        if not s.repair_env:
            lines.append("repair_env = false")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _client_internal(entry: dict) -> bool:
    """A client's own helper (Codex ships node_repl for its browser tooling): useless to anyone else."""
    command = str(entry.get("command") or "").replace("/", "\\").lower()
    env = entry.get("env") or {}
    return "\\openai\\codex\\" in command or any(str(k).startswith("CODEX_") for k in env)


def import_candidates() -> list[dict]:
    """MCP servers configured for other clients on this machine (Codex, Claude Desktop,
    Claude Code), offered for import. Nothing is read from them after importing."""
    import json

    found: list[dict] = []

    def add(source: str, name: str, entry: dict) -> None:
        if not isinstance(entry, dict) or not (entry.get("command") or entry.get("url")):
            return
        kind = str(entry.get("type") or entry.get("transport") or "")
        if entry.get("url") and kind in ("sse",):
            return  # the legacy SSE transport is not bridged
        found.append({"source": source, "name": name, "entry": entry, "internal": _client_internal(entry)})

    codex = Path.home() / ".codex" / "config.toml"
    if codex.exists():
        with contextlib.suppress(OSError, tomllib.TOMLDecodeError):
            with open(codex, "rb") as fh:
                for name, entry in (tomllib.load(fh).get("mcp_servers") or {}).items():
                    add("Codex", name, entry)
    appdata = os.environ.get("APPDATA")
    json_sources = [
        ("Claude Desktop", Path(appdata) / "Claude" / "claude_desktop_config.json" if appdata else None),
        ("Claude Code", Path.home() / ".claude.json"),
    ]
    for source, path in json_sources:
        if path is None or not path.exists():
            continue
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(path.read_text(encoding="utf-8"))
            for name, entry in (data.get("mcpServers") or {}).items():
                add(source, name, entry)
    return [c for c in found if c["name"] != "winhand"]


def import_servers(names: list[str] | None = None, cfg: Config | None = None) -> tuple[Config, list[str]]:
    """Copy the chosen candidates into winhand's own configuration (`names` None: all of them
    except other clients' internal helpers)."""
    cfg = cfg or load()
    existing = {s.name for s in cfg.servers}
    added = []
    for candidate in import_candidates():
        if names is not None and candidate["name"] not in names:
            continue
        if names is None and candidate["internal"]:
            continue  # only when asked for by name
        name = safe_name(candidate["name"])
        if name in existing:
            continue
        entry = entry_from_dict(name, candidate["entry"])
        entry.description = f"从 {candidate['source']} 导入"
        cfg.servers.append(entry)
        existing.add(name)
        added.append(name)
    return cfg, added
