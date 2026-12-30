"""`winhand desktop-backend`: the tray app's engine, spoken to over stdio in JSON lines.

The app starts this process (the packaged winhand.exe) and owns its lifetime: when the
app's end of stdin closes, the backend stops the relay tunnel and all sessions and exits.
It runs the same MCP server and relay tunnel as `winhand connect`, and reports live state:
connection status, every tool call and the open sessions. See desktop/PROTOCOL.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
import uuid
from concurrent.futures import Future
from typing import Any
from urllib.parse import urlparse

from . import __version__, approvals, config, desktop, local_mcp, secret_store, transfer
from .activity import ActivityHub, ToolActivity
from .mcp_bridge import Services, probe
from .relay_client import AlreadyRunning, RemoteControl, Replaced, run_tunnel, single_instance
from .server import build_server
from .session import SessionManager

PROTOCOL_VERSION = 1
log = logging.getLogger("winhand.desktop")

MASK = "••••••••"
_SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "AUTH", "COOKIE", "CREDENTIAL", "PRIVATE")


def _secret(name: str) -> bool:
    upper = name.upper()
    return any(hint in upper for hint in _SECRET_HINTS)


def _masked(values: dict[str, str]) -> dict[str, str]:
    return {k: (MASK if v and _secret(k) else v) for k, v in values.items()}


def _unmasked(new: dict, old: dict[str, str]) -> dict[str, str]:
    """Values the app sends back unchanged arrive as the mask: keep what was stored."""
    out = {}
    for key, value in (new or {}).items():
        key, value = str(key).strip(), str(value)
        if not key:
            continue
        out[key] = old.get(key, "") if value == MASK else value
    return out


class RpcError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


UPKEEP_EVERY_S = 60.0  # a kept job that vanished starts again within about a minute
SCRATCH_FIRST_S = 600.0  # the weekly scratch question waits this long after the app starts


class Backend:
    def __init__(self, write_line) -> None:
        self.write_line = write_line
        self.generation = str(uuid.uuid4())
        self.include_secrets = True
        self.control = RemoteControl(lambda data: self.emit("route", data))
        self._prompt_lock = threading.Lock()
        self._prompts: dict[str, Future] = {}
        self.home = config.home()
        self.hub = ActivityHub(self.home / "activity")
        self.hub.load_today()
        self.hub.listeners.append(lambda entry: self.emit("activity", entry))
        self.sessions = SessionManager()
        self.cfg = config.load()
        self._cfg_stamp = local_mcp._config_stamp()
        local_mcp.reload_hook = self._reload_from_disk
        self.mcp = build_server(self.cfg, self.sessions)
        # outermost, so the timeline and audit log see results after redaction
        self.mcp.middleware.insert(0, ToolActivity(self.hub))
        self.services = Services(self.cfg.offered_servers, self.hub)
        self.services.listeners.append(lambda _snapshot: self.emit("mcp", self.mcp_state()))
        approvals.subscribe(self._apps_changed)  # an answered approval dialog shows up at once
        secret_store.listeners.append(self._secrets_changed)  # secret_prompt adds a name: listed at once
        transfer.listeners.append(self._on_transfer)
        self.status: dict[str, Any] = {}
        self.tunnel: asyncio.Task | None = None
        self.tunnel_stop: asyncio.Event | None = None
        self._tunnel_lock = asyncio.Lock()
        self._tunnel_generation = 0
        self.lock: contextlib.ExitStack | None = None
        self.last_sessions: list | None = None
        self.done = asyncio.Event()

    # ----------------------------------------------------------------- output

    def emit(self, event: str, data: dict) -> None:
        self.write_line({"event": event, "data": {**data, "generation": self.generation}})

    def set_status(self, state: str, **detail: Any) -> None:
        previous = self.status.get("state")
        relay = urlparse(self.cfg.relay_url).hostname if self.cfg.relay_url else None
        since = self.status.get("since") if previous == state else time.time()
        self.status = {
            "state": state,
            "since": since,
            "relay": relay,
            **detail,
            "control_paused": self.control.paused,
        }
        self.emit("status", self.status)
        if state == previous:
            return
        titles = {
            "online": "已连接到中转",
            "offline": "连接中断，稍后重试",
            "refused": "中转拒绝连接（检查设备令牌）",
            "replaced": "另一个 winhand 接管了中转",
            "conflict": "终端里的 winhand connect 仍在运行",
            "unconfigured": "尚未配置中转地址和设备令牌",
            "paused": "已手动断开",
        }
        if state in titles:
            self.hub.record("connection", titles[state], status=state, summary=detail.get("reason") or "")

    def _on_transfer(self, entry: dict) -> None:
        verb = "上传了" if entry["kind"] == "upload" else "下载了"
        self.hub.record(
            "transfer", f"经一次性链接{verb} {entry['path']}", status="ok", summary=f"{entry['bytes']} 字节"
        )

    # ----------------------------------------------------------------- tunnel

    async def start_tunnel(self) -> None:
        async with self._tunnel_lock:
            await self._stop_tunnel()
            if not self.done.is_set():
                self._start_tunnel()

    def _start_tunnel(self) -> None:
        if not self.cfg.relay_url or not self.cfg.device_token:
            self.set_status("unconfigured")
            return
        lock = contextlib.ExitStack()
        try:
            lock.enter_context(single_instance(self.home / "connect.lock"))
        except AlreadyRunning as exc:
            self.set_status("conflict", reason=str(exc))
            return
        self.lock = lock
        self.tunnel_stop = asyncio.Event()
        generation = self._tunnel_generation

        def on_status(state: str, **detail: Any) -> None:
            if generation == self._tunnel_generation:
                self._on_tunnel_status(state, **detail)

        self.tunnel = asyncio.create_task(
            run_tunnel(
                self.cfg.relay_url,
                self.cfg.device_token,
                proxy=self.cfg.relay_proxy,
                mcp=self.mcp,
                services=self.services,
                stop=self.tunnel_stop,
                on_status=on_status,
                control=self.control,
            )
        )
        self.tunnel.add_done_callback(self._on_tunnel_done)

    def _on_tunnel_status(self, state: str, **detail: Any) -> None:
        if state == "stopped" or state == "replaced":
            return  # reported by _on_tunnel_done / stop_tunnel with the final reason
        current = self.status.get("state")
        if state == "connecting" and current in ("offline", "refused"):
            # keep showing why we are offline while the retry runs
            kept = {k: v for k, v in self.status.items() if k not in ("state", "since", "relay")}
            self.set_status(current, **{**kept, **detail, "connecting": True})
            return
        self.set_status(state, **detail)

    def _on_tunnel_done(self, task: asyncio.Task) -> None:
        if self.tunnel is not task:
            if not task.cancelled():
                task.exception()  # retrieve an old task's error without changing the new connection
            return
        self.tunnel = None
        self._release_lock()
        if task.cancelled():
            return
        exc = task.exception()
        if isinstance(exc, Replaced):
            self.set_status("replaced", reason=str(exc))
        elif exc is not None:
            log.error("relay tunnel crashed", exc_info=exc)
            self.set_status("offline", reason=f"tunnel crashed: {exc}", retry_in_s=None)

    async def stop_tunnel(self, *, quiet: bool = False) -> None:
        async with self._tunnel_lock:
            await self._stop_tunnel()
            if not quiet:
                self.set_status("paused")

    async def _stop_tunnel(self) -> None:
        self._tunnel_generation += 1
        task, self.tunnel = self.tunnel, None
        stop, self.tunnel_stop = self.tunnel_stop, None
        try:
            if task is not None:
                if stop is not None:
                    stop.set()
                try:
                    await asyncio.wait_for(asyncio.shield(task), 10)
                except TimeoutError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                except asyncio.CancelledError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    if asyncio.current_task().cancelling():
                        raise
                except Exception as exc:
                    log.warning("relay ended while stopping: %s", exc)
        finally:
            self._release_lock()

    def _release_lock(self) -> None:
        lock, self.lock = self.lock, None
        if lock is not None:
            lock.close()

    # --------------------------------------------------------------- sessions

    def session_list(self) -> list[dict]:
        return [s.summary() for s in self.sessions.list()]

    async def watch_sessions(self) -> None:
        while not self.done.is_set():
            with contextlib.suppress(Exception):
                current = self.session_list()
                key = [(s["id"], s["state"], s["reason"], s["unread_chars"] > 0) for s in current]
                if key != self.last_sessions:
                    self.last_sessions = key
                    self.emit("sessions", {"sessions": current})
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.done.wait(), 1.0)

    async def upkeep(self) -> None:
        """Once a minute: start again the kept jobs that vanished (jobs.revive_kept); from ten minutes
        after start, the weekly question about old scratch folders (scratch_cleanup decides whether a
        week has passed and whether anyone can see the dialog). Only the tray app does this, so one
        process does it."""
        from . import jobs, scratch_cleanup

        scratch_at = time.monotonic() + SCRATCH_FIRST_S
        while not self.done.is_set():
            try:
                for row in await asyncio.to_thread(jobs.revive_kept):
                    if "error" in row:
                        title, status, summary = "没能重新启动", "error", row["error"]
                    else:
                        title, status, summary = "已重新启动", "ok", f"{row['from']} -> {row['id']}"
                    self.hub.record("job", f"常驻任务 {row['name']} {title}", status=status, summary=summary)
            except Exception:
                log.exception("could not revive kept jobs")
            if time.monotonic() >= scratch_at:
                try:
                    result = await asyncio.to_thread(scratch_cleanup.ask_and_clean)
                except Exception:
                    log.exception("could not ask about the scratch folders")
                    scratch_at = time.monotonic() + 3600  # a dialog that cannot open: not every minute
                else:
                    if result.get("approved"):
                        moved, failed = result["moved"], result["failed"]
                        title = f"暂存目录：{len(moved)} 个文件夹移到了回收站"
                        if failed:
                            title += f"，{len(failed)} 个没移成"
                        names = [os.path.basename(p) for p in moved] + [f["error"] for f in failed]
                        summary = "; ".join(names)[:500]
                        self.hub.record("cleanup", title, status="error" if failed else "ok", summary=summary)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.done.wait(), UPKEEP_EVERY_S)

    # ---------------------------------------------------------------- methods

    def snapshot(self) -> dict:
        return {
            "version": __version__,
            "generation": self.generation,
            "paths": {
                "home": str(self.home),
                "config": str(config.config_path()),
                "activity": str(self.home / "activity"),
                "logs": str(self.home / "logs"),
            },
            "relay": {
                "url": self.cfg.relay_url,
                "has_token": bool(self.cfg.device_token),
                "proxy": self.cfg.relay_proxy or "",
            },
            "mcp": self.mcp_state(),
            "status": self.status,
            "counts": dict(self.hub.counts),
            "activity": self.hub.snapshot(),
            "sessions": self.session_list(),
            "apps": self.apps_state(),
            **({"secrets": secret_store.summary()} if self.include_secrets else {}),
        }

    async def m_initialize(self, params: dict) -> dict:
        if params.get("protocol_version") != PROTOCOL_VERSION:
            raise RpcError("protocol_mismatch", f"backend speaks protocol {PROTOCOL_VERSION}")
        self.include_secrets = params.get("include_secrets", True) is True
        if not self.status:
            if params.get("connect", True):
                await self.start_tunnel()
            else:
                self.set_status("paused")
        return {"protocol_version": PROTOCOL_VERSION, **self.snapshot()}

    async def m_get_state(self, params: dict) -> dict:
        return self.snapshot()

    async def m_set_relay(self, params: dict) -> dict:
        if params.get("only_if_unpaired") and (
            self.cfg.relay_url or self.cfg.device_token or self._cfg_stamp != local_mcp._config_stamp()
        ):
            raise RpcError("already_configured", "本机已有连接或配置刚刚变更，未覆盖。请先检查设置。")
        url = (params.get("url") or "").strip()
        token = (params.get("token") or "").strip() or self.cfg.device_token
        if urlparse(url).scheme not in ("ws", "wss") or not urlparse(url).hostname:
            raise RpcError("invalid_url", "中转地址应形如 wss://your-domain/agent")
        if not token:
            raise RpcError("missing_token", "需要设备令牌")
        if "proxy" in params:
            try:
                proxy = config.valid_relay_proxy(str(params.get("proxy") or ""))
            except ValueError as exc:
                raise RpcError("invalid_proxy", str(exc)) from None
        else:
            proxy = self.cfg.relay_proxy
        self.cfg.relay_url, self.cfg.device_token, self.cfg.relay_proxy = url, token, proxy
        config.save(self.cfg)
        self._cfg_stamp = local_mcp._config_stamp()
        await self.start_tunnel()
        return self.snapshot()

    async def m_reconnect(self, params: dict) -> dict:
        await self.start_tunnel()
        return {"status": self.status}

    async def m_set_control_paused(self, params: dict) -> dict:
        if not isinstance(params.get("paused"), bool):
            raise RpcError("invalid_pause", "请明确选择暂停或恢复控制。")
        self.control.set_paused(params["paused"])
        if self.control.paused:
            self._dismiss_prompts()
        self.status["control_paused"] = self.control.paused
        self.emit("status", self.status)
        return {"status": self.status}

    def _approve_once(self, app: approvals.App, action: str, wait: float) -> bool:
        # Called in the desktop operation thread. Never share an answer by exe.
        from . import redact
        from .relay_client import request_source

        key = str(uuid.uuid4())
        answer = Future()
        info = {
            "id": key,
            "exe": app.exe,
            "pid": app.pid,
            "action": " ".join(action.split())[:160],
            "warning": approvals.caution(app.exe),
            "source": request_source.get(),
        }
        with self._prompt_lock:
            if self.control.paused or self.done.is_set() or approvals.inline_prompt != self._approve_once:
                return False
            self._prompts[key] = answer
        try:
            self.emit("approval", redact.mask(info))
            return answer.result(timeout=wait) and not self.control.paused
        except TimeoutError:
            return False
        finally:
            with self._prompt_lock:
                self._prompts.pop(key, None)
            self.emit("approval_end", {"id": key})

    def _dismiss_prompts(self):
        with self._prompt_lock:
            for answer in self._prompts.values():
                if not answer.done():
                    answer.set_result(False)

    async def m_show_workbench(self, params: dict) -> dict:
        if params.get("visible") is True:
            approvals.inline_prompt = self._approve_once
        else:
            approvals.inline_prompt = None
            self._dismiss_prompts()
        return {"ok": True}

    async def m_answer_once(self, params: dict) -> dict:
        with self._prompt_lock:
            answer = self._prompts.get(str(params.get("id")))
            if answer is None or answer.done():
                raise RpcError("expired", "这次申请已结束，请核对当前请求。")
            answer.set_result(params.get("allow") is True and not self.control.paused)
        return {"ok": True}

    async def m_disconnect(self, params: dict) -> dict:
        await self.stop_tunnel()
        return {"status": self.status}

    async def m_stop_session(self, params: dict) -> dict:
        try:
            session = self.sessions.get(str(params.get("id")))
        except KeyError as exc:
            raise RpcError("not_found", str(exc)) from None
        result = await asyncio.to_thread(session.stop, bool(params.get("force")))
        self.sessions.remove(session.id)
        self.hub.record("session", f"在应用中停止了会话 {session.id}", status="ok", summary="")
        return result

    # ------------------------------------------------------ local MCP servers

    def public_base(self) -> str | None:
        """https://<relay host>[/pc/<name>]/mcp: where remote clients reach the local servers."""
        if not self.cfg.relay_url:
            return None
        try:
            return f"{config.relay_base(self.cfg.relay_url)}/mcp"
        except ValueError:
            return None

    def mcp_state(self) -> dict:
        base = self.public_base()
        status = {s["name"]: s for s in self.services.snapshot()}
        servers = []
        for entry in self.cfg.servers:
            servers.append(
                {
                    "name": entry.name,
                    "description": entry.description,
                    "kind": entry.kind,
                    "command": entry.command,
                    "args": entry.args,
                    "env": _masked(entry.env),
                    "cwd": entry.cwd or "",
                    "url": entry.url or "",
                    "headers": _masked(entry.headers),
                    "enabled": entry.enabled,
                    "startup_timeout_s": entry.startup_timeout_s,
                    "idle_stop_minutes": entry.idle_stop_minutes,
                    "call_timeout_s": entry.call_timeout_s,
                    "repair_env": entry.repair_env,
                    "public_url": f"{base}/{entry.name}" if base and self.cfg.gateway_on else None,
                    "status": status.get(entry.name, {}),
                }
            )
        return {"base_url": base, "servers": servers, "gateway_enabled": self.cfg.gateway_on}

    def _entry(self, name: str) -> config.ServerEntry:
        for entry in self.cfg.servers:
            if entry.name == name:
                return entry
        raise RpcError("not_found", f"没有名为 {name} 的 MCP 服务")

    def _fresh(self) -> bool:
        """Re-read config.toml when someone else changed it since (by hand, or an AI with the file
        tools): every change made here rewrites the whole file from self.cfg, which would otherwise
        put back what the file said when the app started."""
        stamp = local_mcp._config_stamp()
        if stamp != self._cfg_stamp:
            try:
                fresh = config.load()
            except Exception as exc:  # half-edited: keep the copy we have, say why
                log.warning("config.toml could not be read again: %s", exc)
                return False
            # The running tools retain this object. Keep context and discovery in sync with the app.
            for field in dataclasses.fields(fresh):
                setattr(self.cfg, field.name, getattr(fresh, field.name))
            self._cfg_stamp = stamp
            return True
        return False

    async def _reload_from_disk(self) -> None:
        if self._fresh():
            await self._configure_gateway()

    async def _apply_servers(self) -> None:
        config.save(self.cfg)
        self._cfg_stamp = local_mcp._config_stamp()
        await self._configure_gateway()

    async def _configure_gateway(self) -> None:
        stale = self.services.configure(self.cfg.offered_servers)
        await asyncio.gather(*(s.close() for s in stale), return_exceptions=True)
        self.emit("mcp", self.mcp_state())

    async def m_mcp_set_gateway(self, params: dict) -> dict:
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise RpcError("invalid_request", "enabled 必须是布尔值")
        self.cfg.gateway_enabled = enabled
        await self._apply_servers()
        self.hub.record("mcp", ("启用" if enabled else "停用") + "了第三方 MCP 网关", status="ok", summary="")
        return self.mcp_state()

    async def m_mcp_list(self, params: dict) -> dict:
        known = {e.name for e in self.cfg.servers}
        candidates = [
            {
                "name": c["name"],
                "source": c["source"],
                "already": config.safe_name(c["name"]) in known,
                "internal": c["internal"],
                "summary": c["entry"].get("url")
                or " ".join([str(c["entry"].get("command", "")), *map(str, c["entry"].get("args", []))]),
            }
            for c in await asyncio.to_thread(config.import_candidates)
        ]
        return {**self.mcp_state(), "candidates": candidates}

    async def m_mcp_save(self, params: dict) -> dict:
        data = params.get("entry") or {}
        original = params.get("original_name")
        name = str(data.get("name") or "").strip()
        if not config.valid_name(name):
            raise RpcError("invalid_name", "名称只能用字母、数字、- 和 _（会成为网址的一部分）")
        if name != original and any(e.name == name for e in self.cfg.servers):
            raise RpcError("duplicate", f"已经有名为 {name} 的服务")
        old = self._entry(original) if original else config.ServerEntry(name=name)
        url = str(data.get("url") or "").strip()
        command = str(data.get("command") or "").strip()
        if not url and not command:
            raise RpcError("incomplete", "需要启动命令，或者本机 HTTP 地址")
        if url and urlparse(url).scheme not in ("http", "https"):
            raise RpcError("invalid_url", "地址应形如 http://127.0.0.1:8000/mcp")
        entry = config.ServerEntry(
            name=name,
            command="" if url else command,
            args=[] if url else [str(a) for a in data.get("args") or []],
            env={} if url else _unmasked(data.get("env") or {}, old.env),
            cwd=None if url else (str(data.get("cwd") or "").strip() or None),
            url=url or None,
            headers=_unmasked(data.get("headers") or {}, old.headers) if url else {},
            enabled=bool(data.get("enabled", True)),
            startup_timeout_s=float(data.get("startup_timeout_s") or 60),
            idle_stop_minutes=float(data.get("idle_stop_minutes") or 0),
            description=str(data.get("description") or ""),
            # the app does not edit this yet: keep what config.toml says
            call_timeout_s=float(data.get("call_timeout_s", old.call_timeout_s) or 0),
            repair_env=data.get("repair_env", old.repair_env) is not False,  # not edited by the app either
        )
        if original:
            self.cfg.servers = [entry if e.name == original else e for e in self.cfg.servers]
        else:
            self.cfg.servers.append(entry)
        await self._apply_servers()
        verb = "修改" if original else "添加"
        self.hub.record("mcp", f"{verb}了 MCP 服务 {name}", status="ok", summary=entry.url or entry.command)
        return self.mcp_state()

    async def m_mcp_delete(self, params: dict) -> dict:
        entry = self._entry(str(params.get("name")))
        self.cfg.servers = [e for e in self.cfg.servers if e.name != entry.name]
        await self._apply_servers()
        self.hub.record("mcp", f"删除了 MCP 服务 {entry.name}", status="ok", summary="")
        return self.mcp_state()

    async def m_mcp_set_enabled(self, params: dict) -> dict:
        entry = self._entry(str(params.get("name")))
        self.cfg.servers = [
            dataclasses.replace(e, enabled=bool(params.get("enabled"))) if e is entry else e
            for e in self.cfg.servers
        ]
        await self._apply_servers()
        return self.mcp_state()

    async def m_mcp_import(self, params: dict) -> dict:
        names = params.get("names")
        self.cfg, added = await asyncio.to_thread(config.import_servers, names, self.cfg)
        await self._apply_servers()
        if added:
            self.hub.record("mcp", f"导入了 {len(added)} 个 MCP 服务", status="ok", summary=", ".join(added))
        return {**self.mcp_state(), "added": added}

    async def m_mcp_test(self, params: dict) -> dict:
        entry = self._entry(str(params.get("name")))
        if not self.cfg.gateway_on:
            raise RpcError("gateway_disabled", "第三方 MCP 网关已关闭")
        result = await probe(entry)
        self.hub.record(
            "mcp",
            f"测试 MCP 服务 {entry.name}",
            status="ok" if result["ok"] else "error",
            summary=f"{len(result.get('tools', []))} 个工具" if result["ok"] else str(result.get("error")),
        )
        return result

    async def m_mcp_start(self, params: dict) -> dict:
        service = self.services.get(str(params.get("name")))
        if service is None:
            raise RpcError("not_found", "服务不存在或已停用")
        if service.entry.kind == "stdio":
            try:
                await service.ensure_started()
            except Exception as exc:
                raise RpcError("start_failed", str(exc)) from None
        return self.mcp_state()

    async def m_mcp_stop(self, params: dict) -> dict:
        service = self.services.get(str(params.get("name")))
        if service is not None:
            await service.stop()
        return self.mcp_state()

    # ------------------------------------------------------ program approval

    def _apps_changed(self) -> None:
        # called on whichever thread changed them (an approval dialog's, a tool call's): listing
        # the open programs takes a moment, so not there
        threading.Thread(
            target=lambda: self.emit("apps", self.apps_state()), name="desktop-apps", daemon=True
        ).start()

    def apps_state(self) -> dict:
        """Which programs the AI may operate on the desktop, and the open programs one could add."""
        state = approvals.snapshot()
        running: list[dict] = []
        if desktop.IS_WINDOWS:
            seen: set[str] = set()
            try:
                for w in desktop.windows():
                    exe = (w.get("process") or "").lower()
                    if exe and exe not in seen and w.get("approval") != "winhand":
                        seen.add(exe)
                        running.append({"exe": exe, "title": w.get("title") or ""})
            except Exception:  # noqa: BLE001 - the list of open programs is only a convenience
                log.exception("listing open programs failed")
        state["running"] = sorted(running, key=lambda r: r["exe"])
        return state

    async def m_apps_get(self, params: dict) -> dict:
        return await asyncio.to_thread(self.apps_state)

    async def m_apps_set_enabled(self, params: dict) -> dict:
        on = bool(params.get("enabled", True))
        try:
            approvals.set_enabled(on)
        except approvals.FileBroken as exc:
            raise RpcError("approvals_file", str(exc)) from None
        self.hub.record("settings", "程序授权：" + ("已开启" if on else "已关闭"), status="ok", summary="")
        return await asyncio.to_thread(self.apps_state)

    async def m_apps_allow(self, params: dict) -> dict:
        try:
            exe = approvals.allow_always(str(params.get("exe") or ""))
        except approvals.FileBroken as exc:
            raise RpcError("approvals_file", str(exc)) from None
        except ValueError as exc:
            raise RpcError("invalid_exe", str(exc)) from None
        self.hub.record("settings", f"在应用中允许 AI 一直操作 {exe}", status="ok", summary="")
        state = await asyncio.to_thread(self.apps_state)
        caution = approvals.caution(exe)
        if caution is None and approvals.is_terminal(exe):
            caution = "这是终端：AI 能在它的窗口里输入并执行命令，不经过守卫规则。"
        return {**state, "added": exe, **({"caution": caution} if caution else {})}

    async def m_apps_revoke(self, params: dict) -> dict:
        try:
            exe = approvals.revoke(str(params.get("exe") or ""))
        except approvals.FileBroken as exc:
            raise RpcError("approvals_file", str(exc)) from None
        except ValueError as exc:
            raise RpcError("invalid_exe", str(exc)) from None
        self.hub.record("settings", f"在应用中撤销了 {exe} 的授权", status="ok", summary="")
        return await asyncio.to_thread(self.apps_state)

    # ------------------------------------------------------------ secret store

    def _secrets_changed(self) -> None:
        if self.include_secrets:
            self.emit("secrets", secret_store.summary())

    async def m_secrets_list(self, params: dict) -> dict:
        return secret_store.summary()

    async def m_secrets_save(self, params: dict) -> dict:
        name, original = str(params.get("name") or "").strip(), str(params.get("original_name") or "").strip()
        try:
            saved = await asyncio.to_thread(
                secret_store.put, name, str(params.get("value") or ""), original or None
            )
        except secret_store.SecretError as exc:
            raise RpcError("secrets", str(exc)) from None
        if not original:
            title = f"在应用中添加了密钥 {saved}"
        elif original != saved:
            title = f"在应用中把密钥 {original} 改名为 {saved}"
        else:
            title = f"在应用中修改了密钥 {saved}"
        self.hub.record("settings", title, status="ok", summary="")
        return {**secret_store.summary(), "saved": saved}

    async def m_secrets_delete(self, params: dict) -> dict:
        name = str(params.get("name") or "").strip()
        try:
            await asyncio.to_thread(secret_store.remove, name)
        except secret_store.SecretError as exc:
            raise RpcError("secrets", str(exc)) from None
        self.hub.record("settings", f"在应用中删除了密钥 {name}", status="ok", summary="")
        return secret_store.summary()

    async def m_secrets_reveal(self, params: dict) -> dict:
        name, copy = str(params.get("name") or "").strip(), bool(params.get("copy"))
        try:
            value = await asyncio.to_thread(secret_store.reveal, name, not copy)
        except secret_store.SecretError as exc:
            raise RpcError("secrets", str(exc)) from None
        self.hub.record(
            "settings", f"在应用中{'复制' if copy else '查看'}了密钥 {name}", status="ok", summary=""
        )
        return {"name": name, "value": value}

    async def m_secrets_hide(self, params: dict) -> dict:
        secret_store.hide()
        return {"ok": True}

    async def m_shutdown(self, params: dict) -> dict:
        self.done.set()
        return {"ok": True}

    async def handle(self, raw: bytes) -> None:
        try:
            message = json.loads(raw)
            rid, method = message.get("id"), message.get("method")
        except (ValueError, AttributeError):
            return
        handler = getattr(self, f"m_{method}", None) if isinstance(method, str) else None
        try:
            if handler is None:
                raise RpcError("unknown_method", f"unknown method {method!r}")
            await self._reload_from_disk()  # the app's change is made to what the file says now
            result = await handler(message.get("params") or {})
            self.write_line({"id": rid, "result": result})
        except RpcError as exc:
            self.write_line({"id": rid, "error": {"code": exc.code, "message": str(exc)}})
        except Exception as exc:
            log.exception("method %s failed", method)
            self.write_line({"id": rid, "error": {"code": "internal", "message": str(exc)}})

    async def close(self) -> None:
        if approvals.inline_prompt == self._approve_once:
            approvals.inline_prompt = None
        self._dismiss_prompts()
        if local_mcp.reload_hook == self._reload_from_disk:
            local_mcp.reload_hook = None
        approvals.unsubscribe(self._apps_changed)
        with contextlib.suppress(ValueError):
            secret_store.listeners.remove(self._secrets_changed)
        secret_store.hide()
        self.done.set()
        await self.stop_tunnel(quiet=True)
        await self.services.close()
        await asyncio.to_thread(self.sessions.stop_all)


def _setup_logging() -> None:
    logs = config.home() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        logs / "desktop-backend.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    root.addHandler(logging.StreamHandler(sys.stderr))


async def serve(stdin, stdout) -> int:
    """Run until shutdown or until the app closes stdin."""
    write_lock = threading.Lock()

    def write_line(obj: dict) -> None:
        data = (json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        with write_lock:
            stdout.write(data)
            stdout.flush()

    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[bytes | None] = asyncio.Queue()

    def read_stdin() -> None:  # a thread: pipe reads are not awaitable everywhere on Windows
        try:
            for line in stdin:
                loop.call_soon_threadsafe(lines.put_nowait, line)
        finally:
            loop.call_soon_threadsafe(lines.put_nowait, None)

    backend = Backend(write_line)
    threading.Thread(target=read_stdin, name="desktop-stdin", daemon=True).start()
    watcher = asyncio.create_task(backend.watch_sessions())
    upkeep = asyncio.create_task(backend.upkeep())
    pending: set[asyncio.Task] = set()
    try:
        while not backend.done.is_set():
            getter = asyncio.create_task(lines.get())
            finished, _ = await asyncio.wait(
                {getter, asyncio.create_task(backend.done.wait())}, return_when=asyncio.FIRST_COMPLETED
            )
            if getter not in finished:
                getter.cancel()
                break
            line = getter.result()
            if line is None:
                log.info("app closed the pipe; shutting down")
                break
            if line.strip():
                task = asyncio.create_task(backend.handle(line))
                pending.add(task)
                task.add_done_callback(pending.discard)
        # let a shutdown reply go out before tearing down
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        backend.done.set()
        watcher.cancel()
        upkeep.cancel()
        await backend.close()
    return 0


def main() -> int:
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr  # stdout belongs to the protocol; a stray print must not corrupt it
    _setup_logging()
    log.info("desktop backend %s starting", __version__)
    code = asyncio.run(serve(stdin, stdout))
    # The stdin reader thread may still be blocked in read(); a normal interpreter shutdown
    # would abort on its buffer lock. Everything is stopped and flushed by now, so leave directly.
    logging.shutdown()
    with contextlib.suppress(Exception):
        stdout.flush()
        sys.stderr.flush()
    os._exit(code)
