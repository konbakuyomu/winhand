"""Harmonia metadata is local. Only an explicit, named request can ask for a value."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from . import winenv

IS_WINDOWS = sys.platform == "win32"
APPROVAL_TIMEOUT_S = 180.0
SET_TIMEOUT_S = 60.0


class HarmoniaError(RuntimeError):
    """Only fixed, public diagnostics. CLI stdout and stderr may both contain secrets."""


def data_dir() -> Path:
    return Path(os.environ.get("HARMONIA_HOME") or Path.home() / ".harmonia")


def executable() -> str | None:
    found = shutil.which("harmonia")
    if found:
        return found
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA")
        candidate = Path(local) / "Programs" / "Harmonia" / "harmonia.exe" if local else None
    else:
        candidate = Path.home() / ".local" / "bin" / "harmonia"
    return str(candidate) if candidate is not None and candidate.is_file() else None


def present() -> bool:
    return executable() is not None or data_dir().is_dir()


def _metadata(name: str) -> dict:
    try:
        raw = json.loads((data_dir() / name).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise HarmoniaError("cannot parse Harmonia " + name) from None
    if not isinstance(raw, dict):
        raise HarmoniaError("invalid Harmonia " + name)
    return raw


def paired() -> bool:
    return bool(_metadata("config.json").get("deviceId"))


def _catalog() -> tuple[str, list[dict]]:
    cache = _metadata("cache.json")
    key = "vaults" if "vaults" in cache else "environments"
    rows = cache.get(key)
    if not isinstance(rows, list) or any(
        not isinstance(row, dict)
        or not isinstance(row.get("id"), str)
        or not row["id"]
        or not isinstance(row.get("name", ""), str)
        for row in rows
    ):
        raise HarmoniaError("missing or unrecognized Harmonia cache.json")
    return key, [{"id": row["id"], "name": row.get("name") or row["id"]} for row in rows]


def diagnostic() -> dict:
    """Reading this never starts the CLI, syncs a vault or asks for phone approval."""
    info = {
        "installed": executable() is not None,
        "connected": False,
        "environments": [],
        "status": "not_installed",
        "protection": "unavailable",
    }
    if not info["installed"]:
        return info
    try:
        if not paired():
            info["status"] = "not_paired"
            return info
        info["connected"] = True
        kind, rows = _catalog()
    except HarmoniaError as exc:
        info.update(status="invalid_cache", masking_problem=str(exc))
        return info
    names = [r["name"] for r in rows]
    info.update(environments=names, interface=kind)
    if kind == "vaults":
        info["vaults"] = names
    if not names:
        info["status"] = "empty"
    elif kind == "environments":
        info.update(
            status="legacy",
            masking_problem="Legacy --env has no verified per-variable selector. "
            "Upgrade Harmonia to the --vault interface before requesting values.",
        )
    else:
        from . import config, redact

        if not redact.harmonia_on(config.load().redact):
            info.update(status="disabled", masking_problem="Harmonia masking is disabled in [redact]")
        else:
            info.update(
                status="available",
                protection="on_request",
                use="run or job_start with harmonia=['Vault/NAME'] (CLI --vault Vault:NAME). "
                "Only requested values are masked for that program. No vault-wide masking. "
                "Use secret_prompt(message, harmonia='Vault/NAME') to store one.",
            )
    return info


def summary() -> dict | None:
    return diagnostic() if present() else None


def _cli(
    args: list[str], stdin: str | None = None, timeout: float = APPROVAL_TIMEOUT_S
) -> tuple[int, str, str]:
    exe = executable()
    if exe is None:
        raise HarmoniaError("Harmonia is not installed")
    kwargs: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WINDOWS else {}
    try:
        done = subprocess.run(
            [exe, *args],
            input=(stdin or "").encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            env=winenv.build_env(),
            **kwargs,
        )
        return done.returncode, done.stdout.decode("utf-8-sig"), done.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        raise HarmoniaError("Harmonia approval timed out") from None
    except (OSError, UnicodeError):
        raise HarmoniaError("Harmonia CLI unavailable or invalid output") from None


def selectors(request: list[str]) -> dict[str, str]:
    """Only one exact vault and variable per item. No whole-vault or wildcard syntax."""
    result = {}
    if not request or len(request) > 64:
        raise HarmoniaError("request 1 to 64 Harmonia Vault/NAME entries")
    for item in request:
        vault, _, name = item.rpartition("/")
        if (
            not re.fullmatch(r"[^,/:\\\x00-\x1f]+", vault)
            or vault.startswith("-")
            or vault != vault.strip()
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name)
        ):
            raise HarmoniaError("Harmonia requires Vault/NAME for each variable")
        if name.upper() in {n.upper() for n in result}:
            raise HarmoniaError("duplicate Harmonia variable name")
        result[name] = vault
    return result


def _failure(reason: str) -> HarmoniaError:
    if re.search(r"超时|过期|timed?\s*out|timeout", reason, re.I):
        return HarmoniaError("Harmonia approval timed out")
    if re.search(r"拒绝|驳回|取消|拒批|denied|rejected|declined|cancel", reason, re.I):
        return HarmoniaError("Harmonia approval denied")
    if re.search(r"变量(?!库)|variable|missing key", reason, re.I):
        return HarmoniaError("Harmonia variable missing or inaccessible")
    return HarmoniaError("Harmonia vault unavailable")


def acquire(request: list[str]) -> dict[str, str]:
    """Used in the isolated job worker. Fail closed on unknown CLI, scope or payload."""
    wanted = selectors(request)
    info = diagnostic()
    if info["status"] != "available":
        raise HarmoniaError("Harmonia protection unavailable: " + info["status"])
    _, rows = _catalog()
    parts = []
    for name, vault in wanted.items():
        matches = [r for r in rows if r["id"] == vault] or [
            r for r in rows if r["name"].casefold() == vault.casefold()
        ]
        if len(matches) != 1 or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", matches[0]["id"]):
            raise HarmoniaError("Harmonia vault unavailable or ambiguous")
        parts.append(matches[0]["id"] + ":" + name)
    code, usage, err = _cli(["export", "--help"], timeout=5)
    if code or "--vault" not in usage + err or ":" not in usage + err:
        raise HarmoniaError("Harmonia CLI lacks verified --vault variable selection")
    code, out, err = _cli(["export", "--vault", ",".join(parts), "--format", "json"])
    if code:
        raise _failure(err)
    try:
        data = json.loads(out)
    except ValueError:
        raise HarmoniaError("invalid Harmonia JSON, output withheld") from None
    if not isinstance(data, dict) or set(data) - set(wanted):
        raise HarmoniaError("unexpected Harmonia export scope, output withheld")
    if set(wanted) != set(data) or not all(
        isinstance(v, str) and v and "\x00" not in v and "\ufffd" not in v for v in data.values()
    ):
        raise HarmoniaError("Harmonia variable missing or invalid")
    return data


class _Known:
    """Only manually entered values, held locally for subsequent redaction."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.values: dict[str, set[str]] = {}
        self.version = 0


_known = _Known()


def version() -> int:
    return _known.version


def masks(min_length: int = 6) -> dict[str, list[str]]:
    with _known.lock:
        return {f"harmonia:{k}": [v for v in vs if len(v) >= min_length] for k, vs in _known.values.items()}


def store(env: str, name: str, value: str) -> dict:
    """secret_prompt writes via stdin. Never forward the CLI response or export the vault."""
    if not executable() or not paired():
        raise HarmoniaError("Harmonia is not installed and paired on this machine")
    if "\n" in value or "\r" in value or env.startswith("-") or not name:
        raise HarmoniaError("Harmonia needs one variable and a single-line value")
    with _known.lock:
        _known.values.setdefault(name, set()).add(value)
        _known.version += 1
    code, out, err = _cli(["var", "set", env, name], stdin=value + "\n", timeout=SET_TIMEOUT_S)
    if code:
        raise _failure(err)
    result: dict = {"saved": True, "harmonia": f"{env}/{name}", "chars": len(value)}
    if "没有启用" in out + err:
        result["notes"] = ["该变量库在这台电脑上没有启用。"]
    return result
