"""One detached worker per protected command. Job metadata never contains its input or values.

The worker is the only process that asks Harmonia. It pipes both output streams through
SecretFilter *before* a byte becomes visible to job_status, a file tool, or a download.
"""

from __future__ import annotations

import codecs
import contextlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import harmonia, jobs, power, proc, winenv
from .session.text import SecretFilter

# A requested vault must not implicitly include credentials inherited from the tray,
# shell integrations or the Windows user environment.
_BASE = frozenset(
    """
    SYSTEMROOT WINDIR COMSPEC SYSTEMDRIVE OS PATHEXT PATH TEMP TMP HOME HOMEDRIVE HOMEPATH
    USERPROFILE USERNAME APPDATA LOCALAPPDATA PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86)
    COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) PROGRAMW6432 PUBLIC ALLUSERSPROFILE
    PROCESSOR_ARCHITECTURE NUMBER_OF_PROCESSORS COMPUTERNAME PSModulePath
    LANG LC_ALL PYTHONIOENCODING PYTHONUTF8 PYTHONUNBUFFERED NO_COLOR
""".upper().split()
)


def _environment(values: dict[str, str]) -> dict[str, str]:
    occupied = {k.upper() for k in values}
    env = {k: v for k, v in winenv.build_env().items() if k.upper() in _BASE - occupied}
    return {**env, **values}


def _stream(pipe, path: Path, mask: SecretFilter, failed: threading.Event) -> None:
    """No raw file, including on errors. Drop incomplete prefixes and undecodable streams."""
    try:
        decode = codecs.getincrementaldecoder("utf-8-sig")()
        with pipe, path.open("wb", buffering=0) as log:
            for chunk in iter(lambda: pipe.read1(65536), b""):
                log.write(mask.feed(decode.decode(chunk)).encode())
            log.write((mask.feed(decode.decode(b"", final=True)) + mask.finish()).encode())
    except Exception:
        failed.set()


def _execute(folder: Path, request: dict) -> dict:
    from . import secret_store

    if request.get("after"):
        while any(not (jobs._root() / dep / "exit.json").is_file() for dep in request["after"]):
            time.sleep(0.5)
    exe, args, cwd = request["command"], request["args"], request["cwd"]
    if args is not None:
        program = winenv.resolve_executable(exe, winenv.build_env(), cwd)
        if not os.path.isabs(program) or not os.path.isfile(program):
            return {"error": "protected program not found", "exit_code": 127}
        argv = [program, *args]
    elif request.get("shell"):
        argv = [jobs._runner(request["shell"]), "-NoProfile", "-NonInteractive", "-Command", exe]
    else:
        argv = winenv.shell_command(exe)
    values = (
        harmonia.acquire(request["harmonia"])
        if request["harmonia"]
        else secret_store.load(request["secrets"])
    )
    if not values:
        raise harmonia.HarmoniaError("no protected variables were acquired")
    filters = [SecretFilter(), SecretFilter()]
    for mask in filters:
        for value in values.values():
            if not value or len(value) > 4096 or any(ord(c) < 32 for c in value):
                raise harmonia.HarmoniaError("cannot mask this value safely")
            mask.add(value)
    env = _environment(values) if request["harmonia"] else winenv.build_env(values)
    stdin = request.get("stdin")
    if request.get("stdin_file"):
        stdin = Path(request["stdin_file"]).expanduser().read_text(encoding="utf-8-sig")
    failed = threading.Event()
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    ) as target:
        try:
            pipes = [(target.stdout, "output.log"), (target.stderr, "stderr.log")]
            threads = [
                threading.Thread(target=_stream, args=(pipe, folder / name, mask, failed), daemon=True)
                for (pipe, name), mask in zip(pipes, filters, strict=True)
            ]
            for thread in threads:
                thread.start()
            if stdin is not None:
                threading.Thread(target=proc._feed, args=(target, stdin), daemon=True).start()
            deadline = time.monotonic() + request["timeout_s"] if request["timeout_s"] else None
            while target.poll() is None:
                if failed.is_set():
                    raise ValueError("output protection failed")
                if deadline and time.monotonic() >= deadline:
                    proc._kill_tree(target.pid)
                    return {"exit_code": -1, "timed_out": True}
                time.sleep(0.05)
            for thread in threads:
                thread.join(5)
            if failed.is_set() or any(t.is_alive() for t in threads):
                raise ValueError("output protection failed")
            return {"exit_code": target.returncode}
        finally:
            if target.poll() is None:
                proc._kill_tree(target.pid)


def worker() -> int:
    request = json.loads(sys.stdin.buffer.read())
    job_id = request["id"]
    folder = jobs._root() / job_id
    if request["keep_awake"]:
        power.keeper.hold(job_id)
    try:
        result = _execute(folder, request)
    except harmonia.HarmoniaError as exc:
        result = {"error": str(exc), "exit_code": 125}
    except Exception:
        result = {"exit_code": -1, "error": "protected command or UTF-8 output protection failed"}
    finally:
        power.keeper.release(job_id)
    result["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = folder / "exit.tmp"
    tmp.write_text(json.dumps(result), encoding="utf-8")
    tmp.replace(folder / "exit.json")
    return 0


def start(
    command: str,
    args: list[str] | None,
    cwd: str | None,
    request: list[str] | None,
    *,
    timeout_s: float | None = None,
    stdin: str | None = None,
    shell: str | None = None,
    name: str | None = None,
    keep_awake: bool = True,
    local: list[str] | None = None,
    stdin_file: str | None = None,
    after: list[str] | None = None,
    keep: bool = False,
    quiet_ok_s: float | None = None,
) -> dict:
    """Register before approval. Retrying job_status can never issue another approval."""
    import psutil

    from .history import note_current
    from .redact import refuse_placeholders

    try:
        refuse_placeholders(command, stdin, *(args or []))
    except ValueError as exc:
        return {"error": str(exc)}
    if request is not None:
        try:
            harmonia.selectors(request)
        except harmonia.HarmoniaError as exc:
            return {"error": str(exc)}
        if keep or local:
            return {"error": "Harmonia needs a new authorization per launch, without keep or secrets"}
    if not command or (cwd and not Path(cwd).is_dir()):
        return {"error": "supply a command and an existing working directory"}
    if shell and ((request and args is not None) or shell not in ("pwsh", "powershell")):
        return {"error": "shell is only for PowerShell command lines"}
    if any(
        dep in {"", ".", ".."} or Path(dep).name != dep or not (jobs._root() / dep / "job.json").is_file()
        for dep in after or []
    ):
        return {"error": "unknown prerequisite job"}
    job_id = "protected-" + secrets.token_hex(8)
    folder = jobs._root() / job_id
    folder.mkdir()
    payload = dict(
        id=job_id,
        command=command,
        args=args,
        cwd=cwd,
        harmonia=request,
        secrets=local,
        stdin=stdin,
        stdin_file=stdin_file,
        timeout_s=timeout_s,
        keep_awake=keep_awake,
        shell=shell,
        after=after,
    )
    argv = [sys.executable]
    if not getattr(sys, "frozen", False):
        argv += ["-m", "winhand.cli"]
    argv.append("_protected-worker")
    flags = 0x08000200 if sys.platform == "win32" else 0
    for extra in [0x01000000, 0] if flags else [0]:
        try:
            child = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags | extra,
                close_fds=True,
            )
            break
        except OSError:
            if not extra:
                return {"error": "cannot start the protected job worker"}
    meta = dict(
        id=job_id,
        pid=child.pid,
        name=name or job_id,
        command="protected command",
        program=True,
        elevated=False,
        started=time.strftime("%Y-%m-%dT%H:%M:%S"),
        timeout_s=timeout_s,
        quiet_ok_s=quiet_ok_s,
        directory=str(folder),
        keep=keep,
        harmonia=request,
    )
    with contextlib.suppress(psutil.Error):
        meta["pid_created"] = psutil.Process(child.pid).create_time()
    if keep:  # only the local store can be used without a new phone approval
        meta.update(
            start_command=command, cwd=cwd, args=args, shell=shell, keep_awake=keep_awake, secrets=local
        )
    try:
        with child.stdin:
            jobs._write_meta(folder, meta)
            note_current(run_id=job_id)
            child.stdin.write(json.dumps(payload).encode())
    except OSError:
        return {"error": "could not submit the protected job", "id": job_id}
    threading.Thread(target=child.wait, daemon=True).start()
    result = jobs.status(job_id)
    if request:
        result.update(
            harmonia=request, next="Check phone approval and use job_status with this id. Do not resubmit."
        )
    return result


def run(command, args, cwd, request, timeout_s, stdin, shell) -> dict:
    start_time = time.monotonic()
    status = start(command, args, cwd, request, timeout_s=timeout_s, stdin=stdin, shell=shell)
    while status.get("state") == "running" and time.monotonic() - start_time < 3:
        time.sleep(0.10)
        status = jobs.status(status["id"])
    if status.get("state") == "running":
        status.update(still_running=True, next="Approval or program pending. Use job_status(id, wait_s=40).")
    if status.get("state") == "vanished":
        status["error"] = "protected worker exited before recording a result"
    status["stdout"] = status.pop("output", "")
    status.setdefault("stderr", "")
    return status
