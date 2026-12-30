"""Process environment and command resolution that survive quirky Windows setups.

Every child process winhand starts goes through here, so fixes live in one place:
missing ComSpec/SystemRoot (seen when a parent launched us with a stripped
environment), non-UTF-8 code pages, pagers that block forever, `.cmd` shims such
as npm.cmd, and paths with spaces, CJK characters or brackets.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

_CREDENTIAL = re.compile(
    r"(?i)(?:^|_)(?:TOKEN|API_?KEY|PASSWORD|PASSWD|PASSPHRASE|SECRET(?:_ACCESS_KEY)?|"
    r"PRIVATE_KEY|AUTHORIZATION|CREDENTIALS?)$"
)

# Variables that make CLI tools behave well when nobody is watching the screen.
_QUIET_DEFAULTS = {
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "MANPAGER": "cat",
    "LESS": "-FRX",
    # output arrives as it is printed, so a command still running at the 40 s answer shows progress
    "PYTHONUNBUFFERED": "1",
}
# Only when no terminal renders the output: colour codes are noise in text handed to a model.
_PLAIN_DEFAULTS = {"NO_COLOR": "1"}
# Ask localised tools (dotnet, MSBuild, Visual Studio) for English messages.
ENGLISH = {"DOTNET_CLI_UI_LANGUAGE": "en", "VSLANG": "1033", "LANGUAGE": "en"}


def build_env(extra: dict[str, str] | None = None, *, terminal: bool = False) -> dict[str, str]:
    """Return a complete environment for a child process.

    Starts from the current environment, repairs the
    Windows variables that break cmd.exe and npm when missing, and applies
    non-interactive defaults unless the caller overrides them.
    """
    env = dict(os.environ)
    if IS_WINDOWS:
        # A parent that passed a thinned-out environment (seen with some remote-control tools)
        # leaves out ProgramFiles(x86), CommonProgramFiles, ProgramData ...; tools like signtool
        # lookups, MSBuild and installers then fail in confusing ways. Fill only what is missing.
        present = {key.upper() for key in env}
        for key, value in user_default_environment().items():
            if key.upper() not in present:
                env[key] = value
        system_root = env.get("SystemRoot") or env.get("SYSTEMROOT") or r"C:\Windows"
        env.setdefault("SystemRoot", system_root)
        if not env.get("ComSpec") and not env.get("COMSPEC"):
            env["ComSpec"] = str(Path(system_root) / "System32" / "cmd.exe")
        env.setdefault("PATHEXT", ".COM;.EXE;.BAT;.CMD;.VBS;.VBE;.JS;.JSE;.WSF;.WSH;.MSC;.PY;.PYW")
    elif terminal:
        env.setdefault("TERM", "xterm-256color")
    for key, value in _QUIET_DEFAULTS.items():
        env.setdefault(key, value)
    if not terminal:
        for key, value in _PLAIN_DEFAULTS.items():
            env.setdefault(key, value)
    # Never restore credentials from the user's registry behind a caller's back.
    # Explicit tool or server settings (including secrets=) are applied afterwards.
    env = {key: value for key, value in env.items() if not _CREDENTIAL.search(key)}
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def user_default_environment() -> dict[str, str]:
    """The environment Windows would give a fresh process of this user (CreateEnvironmentBlock):
    system and user variables from the registry plus the per-user profile ones."""
    if not IS_WINDOWS:
        return {}
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    userenv.CreateEnvironmentBlock.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.BOOL,
    ]
    userenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008 | 0x0002, ctypes.byref(token)):
        return {}
    block = ctypes.c_void_p()
    try:
        if not userenv.CreateEnvironmentBlock(ctypes.byref(block), token, False):
            return {}
        result: dict[str, str] = {}
        offset = 0
        while True:  # NUL-separated "name=value" wide strings, ending with an empty one
            entry = ctypes.wstring_at(block.value + offset)
            if not entry:
                break
            offset += (len(entry) + 1) * ctypes.sizeof(ctypes.c_wchar)
            name, sep, value = entry.partition("=")
            if sep and name:  # skip "=C:=C:\\" style drive entries
                result[name] = value
        return result
    except Exception:
        return {}
    finally:
        if block:
            userenv.DestroyEnvironmentBlock(block)
        kernel32.CloseHandle(token)


def redirection_guard_enforced() -> bool:
    """True when this process inherited RedirectionGuard (e.g. started by an installer): then it and
    everything it starts refuse junctions a normal user made, so scoop/mise shims fail with
    "could not create process". Restarting winhand from the Start menu clears it."""
    if not IS_WINDOWS:
        return False
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.GetProcessMitigationPolicy.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    flags = ctypes.c_uint32()
    try:
        ok = kernel32.GetProcessMitigationPolicy(kernel32.GetCurrentProcess(), 16, ctypes.byref(flags), 4)
    except (AttributeError, OSError):
        return False
    return bool(ok) and bool(flags.value & 1)


def resolve_executable(name: str, env: dict[str, str] | None = None, cwd: str | None = None) -> str:
    """Resolve a command name to a path, honouring PATHEXT (npm -> npm.cmd).

    A relative path (`.venv\\Scripts\\python.exe`) is taken relative to `cwd`, where the program
    will run: Windows itself would look for it in winhand's own folder.
    Returns the name unchanged when it cannot be resolved so the OS error
    surfaces with the original spelling.
    """
    if os.path.dirname(name):
        expanded = os.path.expanduser(name)
        if cwd and not os.path.isabs(expanded):
            beside = os.path.join(os.path.expanduser(cwd), expanded)
            found = shutil.which(os.path.basename(beside), path=os.path.dirname(beside))
            if found or os.path.isfile(beside):
                return os.path.abspath(found or beside)
        return name
    path = (env or os.environ).get("PATH")
    return shutil.which(name, path=path) or name


def default_shell(cwd: str | None = None) -> list[str]:
    """argv for an interactive shell that prints UTF-8."""
    if IS_WINDOWS:
        for candidate in ("pwsh", "powershell"):
            exe = shutil.which(candidate)
            if exe:
                return powershell_interactive(exe, cwd)
        comspec = os.environ.get("ComSpec") or r"C:\Windows\System32\cmd.exe"
        return [comspec, "/K", "chcp 65001>nul"]
    shell = os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"
    return [shell]


def powershell_interactive(exe: str, cwd: str | None = None, *, load_profile: bool = True) -> list[str]:
    """Interactive PowerShell tuned for being driven by a program.

    Runs after the user's profile, so its environment (PATH, mise, conda ...) is kept, then:
    - replaces fancy multi-line prompts (oh-my-posh, starship) with `PS <path>> `;
    - unloads PSReadLine, whose per-keystroke redraws and predictive "ghost text"
      turn every echoed command into noise;
    - re-enters `cwd` literally: Windows PowerShell 5.1 treats `[` `]` in the start
      directory as wildcards and silently starts in its own folder instead.
    """
    init = [_PWSH_UTF8, "Remove-Module PSReadLine -ErrorAction SilentlyContinue", _PWSH_PLAIN_PROMPT]
    if cwd:
        init.append("Set-Location -LiteralPath '" + os.path.abspath(cwd).replace("'", "''") + "'")
    argv = [exe, "-NoLogo"]
    if not load_profile:
        argv.append("-NoProfile")
    return [*argv, "-NoExit", "-Command", "; ".join(init)]


def shell_command(command: str) -> list[str]:
    """argv that runs one command line through the platform shell."""
    if IS_WINDOWS:
        for candidate in ("pwsh", "powershell"):
            exe = shutil.which(candidate)
            if exe:
                return [
                    exe,
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"{_PWSH_UTF8}; {command}",
                ]
        comspec = os.environ.get("ComSpec") or r"C:\Windows\System32\cmd.exe"
        return [comspec, "/d", "/s", "/c", f"chcp 65001>nul & {command}"]
    return [os.environ.get("SHELL") or "/bin/sh", "-c", command]


# UTF-8 *without* a BOM: [Text.Encoding]::UTF8 carries one, and PowerShell then starts whatever it
# pipes into a program with EF BB BF (Windows PowerShell 5.1 even twice, through the console input
# encoding): `... | python -c json.load` fails, `$script | ssh host bash -s` runs a garbled first line.
_PWSH_UTF8 = (
    "$__wh=New-Object System.Text.UTF8Encoding $false;"
    "[Console]::OutputEncoding=$__wh;"
    "[Console]::InputEncoding=$__wh;"
    "$OutputEncoding=$__wh;"
    "Remove-Variable __wh;"
    "$ProgressPreference='SilentlyContinue'"
)


_PWSH_PLAIN_PROMPT = "function global:prompt { 'PS ' + $executionContext.SessionState.Path.CurrentLocation.ProviderPath + '> ' }"


def command_line(argv: list[str]) -> str:
    """Join argv into one command line (what ConPTY needs) with correct quoting."""
    if IS_WINDOWS:
        return subprocess.list2cmdline(argv)
    import shlex

    return shlex.join(argv)


def long_path(path: str | os.PathLike[str]) -> str:
    """Absolute path, prefixed with \\\\?\\ on Windows when it exceeds MAX_PATH."""
    resolved = os.path.abspath(os.path.expanduser(os.fspath(path)))
    if IS_WINDOWS and len(resolved) >= 248 and not resolved.startswith("\\\\?\\"):
        if resolved.startswith("\\\\"):
            return "\\\\?\\UNC\\" + resolved[2:]
        return "\\\\?\\" + resolved
    return resolved


def display_path(path: str) -> str:
    """Strip the long-path prefix for messages shown to humans and models."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path
