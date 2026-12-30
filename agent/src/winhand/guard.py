"""The owner's rules for what an AI may do here: ~/.winhand/guards.toml and the
.winhand/guards.toml of a project folder.

    [[guard]]
    on = ["command", "input"]                 # action kinds (actions.KINDS)
    match = '(?i)\\brm\\s+-\\w*r\\w*f'          # regex searched in the command line / typed line
    path = ["**/.env"]                        # globs; a project file's are relative to its folder
    decision = "deny"                         # deny | ask | note
    reason = "no batch deletes"

A rule only ever restricts: deny refuses the call, ask lets the person at the machine decide in a
dialog (no answer = refused), note lets it run and adds the reason to the result. There is no
allow, so a project's file cannot loosen the global one. A file that cannot be read refuses
everything it governs until it is fixed: rules that silently stop applying are worse than none.

Rules judge a call's arguments, not what a program does once it runs: a guard is a seat belt for
an AI that means well, not a sandbox (`run cat .env` reads what a read rule on .env protects).
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath

from fastmcp.server.middleware import Middleware, MiddlewareContext
from mcp.types import TextContent

from .actions import KINDS, UNKNOWN_STATE, Action, LineState, describe, is_shell, session_input

FILE_NAME = "guards.toml"
PROJECT_DIR = ".winhand"
DECISIONS = ("deny", "ask", "note")
# a client gives up on a tool call after about 60 s: past that, a late "yes" would run an action
# the AI has already been told failed
ASK_TIMEOUT_S = 40.0
ASK_TIMEOUT_MAX_S = 50.0
_MISSING = (FileNotFoundError, NotADirectoryError, PermissionError)
_KEYS = {"on", "match", "path", "decision", "reason", "timeout_s", "command"}
_PurePath = PureWindowsPath if os.name == "nt" else PurePosixPath


def home() -> Path:
    return Path(os.environ.get("WINHAND_HOME") or Path.home() / ".winhand")


def global_path() -> Path:
    return home() / FILE_NAME


@dataclass
class Rule:
    file: str
    index: int
    on: tuple[str, ...]
    decision: str
    reason: str = ""
    match: re.Pattern[str] | None = None
    path: tuple[str, ...] = ()
    timeout_s: float = ASK_TIMEOUT_S
    base: str | None = None  # the project folder of a project file; None for the global file
    command: str | None = None  # decision "command": a program decides (hooks.py), global file only
    label: str | None = None  # where a finding came from, when it is not a rule file (a hook)
    # a `match` rule also refuses lines it cannot read (typed with editing keys...); winhand's own
    # rules about one program do not, or they would refuse every such line in every session
    blind: bool = True

    def summary(self) -> dict:
        out: dict = {"file": self.file, "rule": self.index, "on": list(self.on), "decision": self.decision}
        if self.match is not None:
            out["match"] = self.match.pattern
        if self.path:
            out["path"] = list(self.path)
        if self.reason:
            out["reason"] = self.reason
        if self.command:
            out["command"] = self.command
        return out


@dataclass
class RuleFile:
    path: str
    base: str | None
    rules: list[Rule] = field(default_factory=list)
    error: str | None = None


_cache: dict[str, tuple[bytes, RuleFile]] = {}
_cache_lock = threading.Lock()


def _as_list(value, what: str) -> list[str]:
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not items or not all(isinstance(v, str) and v for v in items):
        raise ValueError(f"{what} must be a string or a list of strings")
    return items


def _parse(path: str, base: str | None, raw: bytes) -> RuleFile:
    out = RuleFile(path, base)
    try:
        data = tomllib.loads(raw.decode("utf-8-sig"))
        extra = set(data) - {"guard"}
        if extra:
            raise ValueError(f"unknown top-level key(s) {sorted(extra)}; rules are [[guard]] tables")
        entries = data.get("guard", [])
        if not isinstance(entries, list):
            raise ValueError("guard must be an array of tables: write each rule as [[guard]]")
        for i, entry in enumerate(entries, 1):
            try:
                out.rules.append(_rule(path, i, entry, base))
            except (ValueError, re.error) as exc:
                raise ValueError(f"rule {i}: {exc}") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError) as exc:
        out.rules, out.error = [], f"{type(exc).__name__}: {exc}" if isinstance(exc, OSError) else str(exc)
    return out


def _rule(path: str, index: int, entry, base: str | None) -> Rule:
    if not isinstance(entry, dict):
        raise ValueError("must be a table")
    unknown = set(entry) - _KEYS
    if unknown:
        raise ValueError(f"unknown key(s) {sorted(unknown)}; allowed: {sorted(_KEYS)}")
    command = entry.get("command")
    if command is not None:
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a command line")
        if "decision" in entry:
            raise ValueError("a rule has `decision` or `command`, not both")
        if base is not None:
            raise ValueError(
                "command rules are allowed only in the global guards.toml: a repository's file must not make "
                "winhand run commands"
            )
    if "on" not in entry or ("decision" not in entry and command is None):
        raise ValueError("needs `on` and `decision` (or `command`)")
    on = _as_list(entry["on"], "on")
    bad = [k for k in on if k not in KINDS]
    if bad:
        raise ValueError(f"unknown action kind(s) {bad}; kinds: {list(KINDS)}")
    decision = "command" if command is not None else entry["decision"]
    if command is None and decision not in DECISIONS:
        raise ValueError(f"decision must be one of {list(DECISIONS)}, not {decision!r}")
    reason = entry.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    match = entry.get("match")
    if match is not None and not isinstance(match, str):
        raise ValueError("match must be a string (a regular expression)")
    timeout = entry.get("timeout_s", 0 if command is not None else ASK_TIMEOUT_S)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout < 0
        or (timeout == 0 and command is None)
    ):
        raise ValueError("timeout_s must be a positive number")
    return Rule(
        file=path,
        index=index,
        on=tuple(on),
        decision=decision,
        reason=reason,
        match=re.compile(match) if match is not None else None,
        path=tuple(_as_list(entry["path"], "path")) if "path" in entry else (),
        timeout_s=float(timeout) if command is not None else min(float(timeout), ASK_TIMEOUT_MAX_S),
        base=base,
        command=command,
    )


def load(path: str | os.PathLike, base: str | None = None) -> RuleFile | None:
    """The rules in one file, None if there is none. The file is read on every call (it is small)
    and parsed again whenever its bytes change, so an edit applies to the very next call."""
    path = str(path)
    try:
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        with open(path, "rb") as fh:
            raw = fh.read()
    except _MISSING as exc:
        # a folder winhand cannot look into has no rules it could apply either; a rule file
        # that exists but cannot be read is broken
        if isinstance(exc, PermissionError) and os.path.isfile(path):
            return RuleFile(path, base, error=f"{type(exc).__name__}: {exc}")
        with _cache_lock:
            _cache.pop(path, None)
        return None
    except OSError as exc:
        return RuleFile(path, base, error=f"{type(exc).__name__}: {exc}")
    with _cache_lock:
        hit = _cache.get(path)
    if hit and hit[0] == raw and hit[1].base == base:
        return hit[1]
    parsed = _parse(path, base, raw)
    with _cache_lock:
        _cache[path] = (raw, parsed)
    return parsed


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


_SEPARATORS = re.compile(r"([\\\\/]+)")


def trim_components(path: str) -> str:
    """The path Win32 really opens: without a \\\\?\\ prefix it drops trailing dots and spaces
    from every component, so `desktop-apps.toml.` and `.env ` name `desktop-apps.toml` and `.env`."""
    drive, rest = os.path.splitdrive(path)
    parts = []
    for part in _SEPARATORS.split(rest):
        if part and not _SEPARATORS.fullmatch(part) and part not in (".", ".."):
            part = part.rstrip(". ") or part
        parts.append(part)
    return drive + "".join(parts)


def variants(path: str) -> list[str]:
    """Spellings of one path a rule must see: as given (without a \\\\?\\ prefix or an NTFS
    stream suffix such as `::$DATA`), as Windows opens it (trailing dots and spaces dropped) and
    with links, junctions and short names resolved."""
    p = path
    if p.startswith(("\\\\?\\UNC\\", "\\\\.\\UNC\\")):
        p = "\\\\" + p[8:]
    elif p.startswith(("\\\\?\\", "\\\\.\\")):
        p = p[4:]
    if os.name == "nt":
        head, tail = os.path.split(p)
        if ":" in tail:
            p = os.path.join(head, tail.split(":", 1)[0])
    out = [p]
    if os.name == "nt":
        trimmed = trim_components(p)
        if _norm(trimmed) != _norm(p):
            out.append(trimmed)
    for spelling in list(out):
        try:
            real = os.path.realpath(spelling)
        except (OSError, ValueError):
            real = spelling
        if all(_norm(real) != _norm(o) for o in out):
            out.append(real)
    return out


def _under(path: str, folder: str) -> bool:
    try:
        return os.path.commonpath([_norm(path), _norm(folder)]) == _norm(folder)
    except ValueError:  # different drives
        return False


def _start_dir(path: str) -> str:
    """The folder a path lives in (the path itself if it is a folder); missing parts are skipped."""
    p = Path(path)
    if os.path.isdir(p):  # False, not an error, for a name too long for the file system
        return str(p)
    p = p.parent
    while not os.path.exists(p) and p != p.parent:
        p = p.parent
    return str(p)


def files_for(anchors: list[str], cache: dict | None = None) -> list[RuleFile]:
    """The global file, then every .winhand/guards.toml in the folders above each anchor.
    `cache` (one per batch of lookups) remembers what each folder holds."""
    out: list[RuleFile] = []
    seen: set[str] = set()
    glob_file = str(global_path())
    glob_key = _norm(glob_file)
    # the global file reached by another spelling (a linked home, a short name) is still the
    # global file, never a project file of the folder above it
    glob_real = _norm(os.path.realpath(glob_file))
    if cache is not None and glob_key in cache:
        first = cache[glob_key]
    else:
        first = load(glob_file)
        if cache is not None:
            cache[glob_key] = first
    seen.add(glob_key)
    if first is not None:
        out.append(first)
    for anchor in anchors:
        d = Path(_start_dir(anchor))
        while True:
            candidate = str(d / PROJECT_DIR / FILE_NAME)
            key = _norm(candidate)
            if key not in seen:
                seen.add(key)
                if cache is not None and key in cache:
                    found = cache[key]
                else:
                    if os.path.lexists(candidate) and _norm(os.path.realpath(candidate)) == glob_real:
                        found = None  # the global file, already in
                    else:
                        found = load(candidate, base=str(d))
                    if cache is not None:
                        cache[key] = found
                if found is not None:
                    out.append(found)
            if d == d.parent:
                break
            d = d.parent
    return out


def _anchors(action: Action) -> list[str]:
    return [v for p in (list(action.paths) or ([action.cwd] if action.cwd else [])) for v in variants(p)]


def _glob_match(path: str, pattern: str, base: str | None) -> bool:
    pattern = pattern.replace("\\", "/")
    if pattern.endswith("/**") and _glob_match(path, pattern[:-3], base):
        return True  # "secrets/**" covers the folder itself: copying the folder hands it all out
    if _PurePath(pattern).is_absolute() or re.match(r"^[A-Za-z]:/", pattern):
        return _PurePath(path).full_match(pattern)
    if base is not None:
        if not _under(path, base):
            return False
        rel = os.path.relpath(path, base)
        return rel != "." and _PurePath(rel).full_match(pattern)
    # a global rule's relative pattern matches anywhere: "*.pem" is "**/*.pem"
    return _PurePath(path).full_match(pattern if pattern.startswith("**") else "**/" + pattern)


def _command_view(text: str) -> str:
    """Keep commands visible while masking quoted search patterns in place."""
    out = list(text)
    command = ""
    first_arg = True
    pattern = False
    pattern_list = False
    for token in re.finditer(r"""'(?:''|[^'])*'|"(?:`.|""|[^"`])*"|[^\s'";|&,]+|[;|&,\n'\"]""", text):
        value = token.group()
        if value in (";", "|", "&", "\n"):
            command = ""
            first_arg = True
            pattern = pattern_list = False
            continue
        if not command:
            command = value.casefold()
            continue
        quoted = (
            len(value) >= 2
            and value[0] in "'\""
            and value[-1] == value[0]
            and (token.start() == 0 or text[token.start() - 1].isspace() or text[token.start() - 1] == ",")
            and (token.end() == len(text) or text[token.end()].isspace() or text[token.end()] in ",;|&")
        )
        mask = False
        if command in ("select-string", "sls"):
            if value.casefold() == "-pattern":
                pattern, pattern_list = True, False
            elif value == "," and pattern_list:
                pattern = True
            else:
                mask = pattern and quoted
                pattern, pattern_list = False, mask
        elif command in ("rg", "grep", "findstr"):
            if value.startswith("--pre"):  # rg runs this program on every file: nothing after it is masked
                pattern = first_arg = False
                command = "rg --pre"
            elif value == "-e" and command in ("rg", "grep"):
                pattern, first_arg = True, False
            elif not value.startswith("-") or pattern:
                mask = quoted and (pattern or first_arg)
                pattern = first_arg = False
        # Double-quoted substitutions execute commands, so leave them visible to the rules.
        if mask and not (value[0] == '"' and ("$(" in value or "`" in value)):
            out[token.start() + 1 : token.end() - 1] = "x" * (len(value) - 2)
    return "".join(out)


def matches(rule: Rule, action: Action) -> bool:
    if action.kind not in rule.on:
        return False
    if rule.base is not None and not any(_under(a, rule.base) for a in _anchors(action)):
        return False
    if rule.match is not None:
        if action.opaque:
            if not rule.blind:
                return False
        else:
            text = (
                _command_view(action.text)
                if action.kind in ("command", "input") and action.text
                else action.text
            )
            if not (text and rule.match.search(text)):
                return False
    if rule.path and not any(
        _glob_match(v, g, rule.base) for p in action.paths for v in variants(p) for g in rule.path
    ):
        return False
    return True


@dataclass
class Verdict:
    decision: str | None = None  # deny | ask | note | None (nothing applies)
    deny: list[tuple[Rule, Action]] = field(default_factory=list)
    ask: list[tuple[Rule, Action]] = field(default_factory=list)
    notes: list[tuple[Rule, Action]] = field(default_factory=list)
    broken: list[RuleFile] = field(default_factory=list)
    commands: list[tuple[Rule, Action]] = field(default_factory=list)  # command rules to run

    def settle(self) -> None:
        self.decision = (
            "deny" if self.broken or self.deny else "ask" if self.ask else "note" if self.notes else None
        )


# ------------------------------------------------------------------ winhand's own rules

BUILTIN = "winhand (built in)"
_PROGRAM = r"\bharmonia(?:\.exe)?[\"']?\s+"
_HARMONIA_FILES = r"\.harmonia[\\/]"  # the folder by its usual name, wherever the line puts it
_HARMONIA_MANAGER = re.compile(rf"(?i){_PROGRAM}manager\b")
_HARMONIA_VALUES = re.compile(rf"(?i){_PROGRAM}(?:exec\b|export\b|var\s+list\b[^\n;&|]*--show\b)")
_HARMONIA_ASK = re.compile(
    rf"(?i){_PROGRAM}(?:var\s+rm\b|logout\b|uninstall\b"
    r"|shell\s+(?:uninstall|system-vars)\b|service\s+uninstall\b|update\s+(?:channel|auto)\b"
    r"|env\s+(?:activate|deactivate|order)\b)"
)
_KEYS_REASON = (
    "Harmonia 的数据目录：设备密钥能解开同步到这台电脑的全部密钥，只给 harmonia 命令行用。"
    "通过 run 或 job_start 的 harmonia=['变量库/变量名'] 按需请求，不能直接运行 harmonia exec 或导出明文"
)
_STORE_REASON = (
    "这台电脑的密钥库（secret_prompt 存的密钥）：程序用 run(secrets=[名字]) 拿到它们，"
    "AI 不能读取或改写这个文件；新的密钥用 secret_prompt(message, key=名字) 让本人输入"
)
_builtin: dict[tuple[str, str], RuleFile] = {}


def _spelled(path: str) -> str:
    """This path in a command line, with either kind of slash."""
    return r"[\\/]+".join(re.escape(part) for part in path.split("/") if part)


def _files_named(folder: str) -> re.Pattern[str]:
    """A command line naming Harmonia's folder: by its usual name, or by where HARMONIA_HOME puts it."""
    return re.compile(rf"(?i){_HARMONIA_FILES}|{_spelled(folder)}(?:[\\/]|\b)")


def _store_named(store: str) -> re.Pattern[str]:
    """A command line naming the secret store: where it is, or as .winhand/secrets.env."""
    return re.compile(rf"(?i){_spelled(store)}\b|\.winhand[\\/]+secrets\.env\b")


def builtin_file() -> RuleFile:
    """Limits winhand keeps whatever the owner's files say. The secret store (secret_store.py) is
    written only through the masked dialog and read only into a program's environment. Harmonia
    (harmonia.py): its data folder holds the device keys that decrypt every key synced here;
    `harmonia manager` manages the whole account; some of its commands print keys in plain text or
    change the setup, which Harmonia itself leaves to the person. They name only those files and
    that program: nothing else is touched."""
    from . import harmonia, secret_store

    folder = os.path.abspath(str(harmonia.data_dir())).replace("\\", "/").rstrip("/")
    store = os.path.abspath(str(secret_store.store_path())).replace("\\", "/")
    if (folder, store) not in _builtin:
        _builtin[(folder, store)] = RuleFile(
            BUILTIN,
            None,
            [
                Rule(BUILTIN, 5, ("read", "write", "edit", "delete", "move"), "deny", _STORE_REASON, path=(store,)),
                Rule(BUILTIN, 6, ("command", "input"), "deny", _STORE_REASON, match=_store_named(store), blind=False),
                Rule(BUILTIN, 1, ("read", "write", "edit", "delete", "move"), "deny", _KEYS_REASON,
                     path=(folder + "/**",)),
                Rule(BUILTIN, 2, ("command", "input"), "deny", _KEYS_REASON, match=_files_named(folder), blind=False),
                Rule(BUILTIN, 3, ("command", "input"), "deny",
                     "harmonia manager 能管理整个账号，只能由本人在自己的终端和浏览器里操作",
                     match=_HARMONIA_MANAGER, blind=False),
                Rule(BUILTIN, 8, ("command", "input"), "deny", _KEYS_REASON,
                     match=_HARMONIA_VALUES, blind=False),
                Rule(BUILTIN, 4, ("command", "input"), "ask",
                     "这条 harmonia 命令会删除变量或改变 Harmonia 的设置",
                     match=_HARMONIA_ASK, blind=False),
                Rule(BUILTIN, 7, ("read", "write", "edit", "delete", "move"), "deny",
                     "登录信息（令牌、密钥、浏览器资料）不交给模型",
                     path=(
                         "**/.config/colab-cli/token.json",
                         "**/.config/colab-cli/sessions.json",
                         "**/.config/gcloud/**",
                         "**/application_default_credentials.json",
                         "**/.git-credentials",
                         "**/.netrc",
                         "**/_netrc",
                         "**/.docker/config.json",
                         "**/GitHub CLI/hosts.yml",
                         "**/gh/hosts.yml",
                         "**/.ssh/id_rsa",
                         "**/.ssh/id_ed25519",
                         "**/.ssh/id_ecdsa",
                         "**/AppData/Local/Google/Chrome/User Data/**",
                         "**/AppData/Local/Microsoft/Edge/User Data/**",
                         "**/AppData/Roaming/Mozilla/Firefox/Profiles/**",
                         "**/AppData/Local/1Password/**",
                     )),
            ],
        )  # fmt: skip
    return _builtin[(folder, store)]


def judge(actions: list[Action], cache: dict | None = None) -> Verdict:
    verdict = Verdict()
    cache = {} if cache is None else cache  # one call looks each rule-file location up once
    for action in actions:
        for rule_file in [builtin_file(), *files_for(_anchors(action), cache)]:
            if rule_file.error:
                if rule_file not in verdict.broken:
                    verdict.broken.append(rule_file)
                continue
            for rule in rule_file.rules:
                if matches(rule, action):
                    target = {"note": "notes", "command": "commands"}.get(rule.decision, rule.decision)
                    getattr(verdict, target).append((rule, action))
    verdict.settle()
    return verdict


def rules_for(path: str | None) -> dict:
    """The rules that apply at a folder, for context(): summaries plus files that cannot be read."""
    from . import harmonia, secret_store

    files = files_for([path] if path else [])
    if harmonia.present() or secret_store.store_path().is_file():  # else nothing for them to protect
        files = [builtin_file(), *files]
    out: dict = {"global_file": str(global_path()), "rules": [], "errors": []}
    for f in files:
        if f.error:
            out["errors"].append({"file": f.path, "error": f.error})
        out["rules"].extend(r.summary() for r in f.rules)
    return out


# ------------------------------------------------------------------------- the middleware

APPROVALS_REFUSAL = (
    "refused: this file holds which programs the AI may operate on the desktop, and only the person at "
    "the machine changes it (WinHand's approval dialog, its settings page 程序授权, or `winhand apps`). "
    "Ask them in the conversation."
)


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)  # junctions are not symlinks to Python


def _link_chain(path, limit: int = 40) -> set[str]:
    """Every spelling a file is reached through: walking its path one part at a time, each link met
    (a folder or the file, a symlink or a junction) is followed and the path through its target
    noted, so the place of every link on the way stays protected, nested ones included."""
    places = {os.path.normcase(os.path.realpath(path))}
    todo = [os.path.abspath(variants(str(path))[0])]  # a home given as \\?\C:\... too
    hops = 0
    while todo and hops < limit:
        full = todo.pop()
        places.add(os.path.normcase(full))
        drive, tail = os.path.splitdrive(full)
        parts = [part for part in tail.replace(os.altsep or os.sep, os.sep).split(os.sep) if part]
        here = drive + os.sep
        for index, part in enumerate(parts):
            here = os.path.join(here, part)
            if not _is_link(here):
                continue
            hops += 1
            try:
                target = variants(os.readlink(here))[0]  # without a \\?\ prefix, like other paths
            except (OSError, ValueError):
                break
            todo.append(os.path.abspath(os.path.join(os.path.dirname(here), target, *parts[index + 1 :])))
            break
    return places


def touches_approvals(actions: list[Action], mkdir: bool = False) -> bool:
    """Whether a file tool would write, edit, move or delete the desktop approvals file
    (approvals.py), or write (a folder copied over it), move or delete a folder holding it: built in,
    whatever the owner's rules say. Creating a folder (`mkdir`) changes nothing in one."""
    from . import approvals

    targets = _link_chain(approvals.path())
    for action in actions:
        if action.kind not in ("write", "edit", "delete", "move"):
            continue
        for given in action.paths:
            for path in variants(given):  # \\?\ prefixes, ::$DATA, short names, junctions
                try:
                    full = os.path.normcase(os.path.abspath(os.path.expanduser(path)))
                except (TypeError, ValueError):
                    continue
                folder = full.rstrip("\\/") + os.sep
                inside = action.kind != "edit" and not mkdir and any(t.startswith(folder) for t in targets)
                if full in targets or inside:
                    return True
    return False


_OWNER = "This limit is the machine owner's rule: do not try to get around it another way; tell the person if it blocks the task."


def _where(rule: Rule) -> str:
    return rule.label or f"{rule.file} rule {rule.index}"


def refusal(verdict: Verdict, answer: str | None = None) -> str:
    lines = ["refused by a guard rule on this machine"]
    if verdict.deny or verdict.ask:
        rule = (verdict.deny or verdict.ask)[0][0]
        lines[0] += f" ({_where(rule)}: {rule.reason[:60]})"
    for f in verdict.broken:
        lines.append(f"- {f.path} cannot be used ({f.error}); fix the file, then call again")
    for rule, action in verdict.deny:
        lines.append(f"- {action.label()}: {rule.reason or 'denied'} ({_where(rule)})")
    if answer:
        for rule, action in verdict.ask:
            lines.append(f"- {action.label()}: needs the person's OK ({_where(rule)}); {answer}")
    if any(a.tool == "session_stop" for _, a in verdict.deny + verdict.ask):
        lines.append("session_stop(force=true) ends the session without typing into it.")
    if any(a.opaque for _, a in verdict.deny + verdict.ask):
        lines.append("Clear the line with keys=['Ctrl+C'], then type the command plainly and submit it.")
    lines.append(_OWNER)
    return "\n".join(lines)


def confirmation_text(verdict: Verdict) -> str:
    lines = ["AI 想在这台电脑上执行："]
    for action in dict.fromkeys(a for _, a in verdict.ask):
        lines.append(f"  {action.label()}")
    lines.append("")
    for rule in dict.fromkeys(r.reason or _where(r) for r, _ in verdict.ask):
        lines.append(f"规则：{rule}")
    lines.append(f"（来自 {', '.join(dict.fromkeys(_where(r) for r, _ in verdict.ask))}）")
    lines.append("")
    lines.append("允许这一次吗？")
    return "\n".join(lines)


def _confirm(verdict: Verdict) -> str | None:
    """None when the person said yes, else why not."""
    from .secret_prompt import PromptUnavailable, ask_confirm

    timeout = min(r.timeout_s for r, _ in verdict.ask)
    try:
        yes = ask_confirm("winhand：AI 请求确认", confirmation_text(verdict), timeout_s=timeout)
    except PromptUnavailable as exc:
        return f"not confirmed: {exc}"
    return None if yes else "the person at the machine said no"


def _with_notes(result, verdict: Verdict):
    from fastmcp.tools.base import ToolResult

    notes = list(dict.fromkeys(r.reason or _where(r) for r, _ in verdict.notes))
    text = "guard notes from this machine's owner:\n" + "\n".join(f"- {n}" for n in notes)
    content = list(getattr(result, "content", None) or []) + [TextContent(type="text", text=text)]
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict) and set(structured) != {"result"}:
        structured = {**structured, "guard_notes": notes}
    return ToolResult(
        content=content,
        structured_content=structured,
        meta=getattr(result, "meta", None),
        is_error=bool(getattr(result, "is_error", False)),
    )


_SEARCH_SPLIT = re.compile(r"[:-](?=\d+[:-])")


def _search_files(root: str, line: str, files_only: bool) -> list[str]:
    """The files a result line may come from. ripgrep writes `path:line:text` (`path-line-text`
    for context lines), and a path can itself contain `-12-`: every prefix ending at such a
    separator that is a file below root is a candidate."""
    if files_only:
        return [os.path.normpath(os.path.join(root, line))]
    out = []
    for m in _SEARCH_SPLIT.finditer(line):
        full = os.path.normpath(os.path.join(root, line[: m.start()]))
        if full not in out and os.path.isfile(full):
            out.append(full)
    return out


def _builtin_reaches(rule: Rule, folder: str) -> bool:
    """Whether a built-in read rule can protect a file in this folder (it names one folder)."""
    return any(_glob_match(v + "/x", g, None) for v in variants(folder) for g in rule.path)


class PathCheck:
    """Which files the owner's rules keep from one kind of action, judged file by file, for a tool
    that reaches many files through one call: fs_search on a folder (read), a folder downloaded as
    a zip (read), an archive unpacked into a folder (write). Nobody can be asked about each file,
    so `ask` counts as refused, like `deny`. A folder no such rule can reach lets its files
    through unjudged, and the rule files are looked up once per folder. Writing the desktop
    approvals file is refused whatever the rules say (touches_approvals)."""

    def __init__(self, kind: str, tool: str) -> None:
        self.kind, self.tool = kind, tool
        self._cache: dict = {}
        self._folders: dict[str, bool] = {}
        self._verdicts: dict[str, bool] = {}

    def _rules_apply(self, folder: str) -> bool:
        if folder not in self._folders:
            found = [builtin_file(), *files_for(variants(folder), self._cache)]
            self._folders[folder] = any(
                f.error
                or any(
                    self.kind in r.on and (f.path != BUILTIN or _builtin_reaches(r, folder)) for r in f.rules
                )
                for f in found
            )
        return self._folders[folder]

    def refused(self, full: str) -> bool:
        if full not in self._verdicts:
            action = Action(self.kind, self.tool, (full,))
            folders = [os.path.dirname(full)]
            if os.path.islink(full):  # a linked file is reached where it really lives
                folders.append(os.path.dirname(os.path.realpath(full)))
            if self.kind != "read" and touches_approvals([action]):
                self._verdicts[full] = True
            elif any(self._rules_apply(f) for f in folders):
                self._verdicts[full] = judge([action], self._cache).decision in ("deny", "ask")
            else:
                self._verdicts[full] = False
        return self._verdicts[full]


def _filter_search(result, args: dict):
    """fs_search on a folder reads every file below it: drop what the read rules keep from the AI."""
    import json

    from fastmcp.tools.base import ToolResult

    data = getattr(result, "structured_content", None)
    if not isinstance(data, dict) or not isinstance(data.get("matches"), list) or not data.get("root"):
        return result
    root = data["root"]
    if not os.path.isdir(root):
        return result  # one file: judged as a read before the search ran
    kept, hidden, check = [], set(), PathCheck("read", "fs_search")

    for line in data["matches"]:
        files = _search_files(root, str(line), bool(args.get("files_only")))
        refused = [f for f in files if check.refused(f)]
        if refused:
            hidden.update(os.path.relpath(f, root) for f in refused)
            continue
        kept.append(line)
    if not hidden:
        return result
    data = {
        **data,
        "matches": kept,
        "count": len(kept),
        "guard_hidden": f"{len(hidden)} file(s) left out by this machine's read rules: {', '.join(sorted(hidden)[:10])}",
    }
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return ToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=data,
        meta=getattr(result, "meta", None),
    )


_INPUT_TOOLS = ("session_send", "session_stop", "session_prompt_user")


def _interrupt_only(args: dict) -> bool:
    keys = [str(k).strip().lower() for k in args.get("keys") or []]
    return (
        bool(keys)
        and not args.get("text")
        and not args.get("submit")
        and all(k in ("ctrl+c", "^c", "c-c", "control+c") for k in keys)
    )


def _data(result) -> dict:
    data = getattr(result, "structured_content", None)
    return data if isinstance(data, dict) else {}


class GuardActions(Middleware):
    """Judges every call that reads or changes the machine against the owner's rules."""

    def __init__(self, sessions=None, confirm=None) -> None:
        self.sessions = sessions
        self._confirm = confirm or _confirm  # tests replace the dialog
        # per shell session: what was typed there and not run yet (judged with the next Enter)
        self._typed: dict[str, LineState] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._queued: dict[str, int] = {}  # calls holding or waiting for each session's lock
        self._inflight: dict[str, int] = {}
        self._overlap: set[str] = set()

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        message = context.message
        args = message.arguments or {}
        if message.name not in _INPUT_TOOLS:
            result = await self._judged(context, call_next, self._describe(message.name, args))
            if message.name == "fs_search" and not getattr(result, "is_error", False):
                result = await asyncio.to_thread(_filter_search, result, args)
            return result
        sid = str(args.get("id"))
        if (message.name == "session_stop" and args.get("force")) or _interrupt_only(args):
            # these can run nothing typed: never queue them behind a call that is still waiting
            result = await self._sent(message.name, args, call_next(context))
            self._remember(message.name, args, result)
            return result
        cache: dict = {}  # one lookup per rule-file location for the whole call
        if await asyncio.to_thread(self._input_rules_apply, args.get("id"), cache):
            # judged and sent in order, so a line typed by one call and ended by another is
            # always judged whole
            lock = self._locks.setdefault(sid, asyncio.Lock())
            if self._queued.get(sid, 0):
                # another call holds the lock or waits for it (lock.locked() is briefly False
                # while it is handed on): this one's turn comes later, judge it by the rules then
                cache = {}
            self._queued[sid] = self._queued.get(sid, 0) + 1
            try:
                async with lock:
                    actions = self._describe(message.name, args)
                    call = self._judged(context, call_next, actions, cache)
                    result = await self._sent(message.name, args, call)
                    self._remember(message.name, args, result)
                    return result
            finally:
                self._queued[sid] -= 1
        # no input rules: nothing waits, but input that overlaps other input to the same session
        # leaves the typed line unknown, so rules added later never judge a stale line
        self._inflight[sid] = self._inflight.get(sid, 0) + 1
        if self._inflight[sid] > 1:
            self._overlap.add(sid)
        try:
            actions = self._describe(message.name, args)
            result = await self._sent(message.name, args, self._judged(context, call_next, actions, cache))
        finally:
            self._inflight[sid] -= 1
        self._remember(message.name, args, result)
        if sid in self._overlap and message.name != "session_stop":
            self._typed[args.get("id")] = UNKNOWN_STATE
        if not self._inflight[sid]:
            self._overlap.discard(sid)
        return result

    async def _sent(self, tool: str, args: dict, call):
        """Await a call that types into a session; if it ends in an exception (a cancelled call
        included) the input may have gone out in part, so what is typed there becomes unknown."""
        try:
            return await call
        except BaseException:
            if tool != "session_stop" or not args.get("force"):
                self._typed[args.get("id")] = UNKNOWN_STATE
            raise

    async def _hooks(self, context: MiddlewareContext, actions: list[Action], verdict: Verdict) -> None:
        """Run the owner's Codex / Claude Code hooks and guard command rules; add what they said."""
        from . import hooks

        commands = [
            (hooks.guard_hook(r.file, r.index, r.command or "", r.timeout_s), a) for r, a in verdict.commands
        ]
        message = context.message
        try:
            findings = await asyncio.to_thread(
                hooks.check, actions, message.name, dict(message.arguments or {}), commands
            )
        except Exception as exc:  # the owner's hooks could not be asked: do nothing rather than skip them
            refused = Rule(
                file="hooks",
                index=0,
                on=(actions[0].kind,),
                decision="deny",
                reason=f"the hooks that apply here could not be run ({exc}); nothing was done",
                label="winhand hooks",
            )
            verdict.deny.append((refused, actions[0]))
            verdict.settle()
            return
        for f in findings:
            rule = Rule(
                file=f.hook.file,
                index=f.hook.group,
                on=(f.action.kind,),
                decision=f.decision,
                reason=f.text,
                label=f.hook.label(),
            )
            {"deny": verdict.deny, "ask": verdict.ask, "note": verdict.notes}[f.decision].append(
                (rule, f.action)
            )
        verdict.settle()

    def _input_rules_apply(self, sid, cache: dict | None = None) -> bool:
        try:
            spec = self.sessions.get(sid).spec
        except (KeyError, TypeError, AttributeError):
            return False
        if not is_shell(spec):
            return False
        anchors = [spec.cwd] if getattr(spec, "cwd", None) else []
        if any(f.error or any("input" in r.on for r in f.rules) for f in files_for(anchors, cache)):
            return True
        from . import hooks

        return hooks.apply_to_input(getattr(spec, "cwd", None))

    def _describe(self, tool: str, args: dict) -> list[Action]:
        try:
            return describe(tool, args, self.sessions, self._typed)
        except Exception:  # malformed arguments: the tool's own validation answers, and nothing runs
            return []

    def _remember(self, tool: str, args: dict, result) -> None:
        """What stays typed after the call, by what actually went out to the program."""
        sid = args.get("id")
        if tool == "session_stop":
            if not getattr(result, "is_error", False):
                self._typed.pop(sid, None)
            return
        if getattr(result, "is_error", False):
            return  # refused, or rejected before anything was sent
        try:
            _, after = session_input(args, self.sessions, self._typed, tool)
        except Exception:
            after = UNKNOWN_STATE
        if after is None:
            return
        data = _data(result)
        if tool == "session_prompt_user":
            if data.get("sent") is True:
                self._typed[sid] = after
            elif "sent" in data and data["sent"] is None:  # delivery uncertain
                self._typed[sid] = UNKNOWN_STATE
            return  # cancelled, or no dialog could open: nothing was typed
        if "error" in data:  # the tool may have sent part of it (text before a bad key name)
            self._typed[sid] = UNKNOWN_STATE
            return
        self._typed[sid] = after

    async def _judged(
        self, context: MiddlewareContext, call_next, actions: list[Action], cache: dict | None = None
    ):
        from fastmcp.tools.base import ToolResult

        if not actions:
            return await call_next(context)
        arguments = getattr(context.message, "arguments", None) or {}
        mkdir = getattr(context.message, "name", "") == "fs_op" and arguments.get("action") == "mkdir"
        if await asyncio.to_thread(touches_approvals, actions, mkdir):  # resolves links: not on the loop
            return ToolResult(content=[TextContent(type="text", text=APPROVALS_REFUSAL)], is_error=True)
        verdict = await asyncio.to_thread(judge, actions, cache)
        if verdict.decision != "deny":
            await self._hooks(context, actions, verdict)
        if verdict.decision == "deny":
            return ToolResult(content=[TextContent(type="text", text=refusal(verdict))], is_error=True)
        if verdict.decision == "ask":
            answer = await asyncio.to_thread(self._confirm, verdict)
            if answer is not None:
                text = refusal(verdict, answer)
                return ToolResult(content=[TextContent(type="text", text=text)], is_error=True)
        result = await call_next(context)
        return _with_notes(result, verdict) if verdict.notes else result
