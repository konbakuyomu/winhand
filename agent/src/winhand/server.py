"""The MCP surface: a small set of flat tools over the session engine, files,
processes and the desktop."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import textwrap
import weakref
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.types import Image
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, BeforeValidator, Field

from . import (
    __version__,
    coalesce,
    config,
    desktop,
    fs,
    local_mcp,
    media,
    patching,
    proc,
    profiles,
    remote,
    secret_store,
    skills,
    tools_desktop,
    transfer,
    venv_repair,
    waiting,
    winenv,
    workspace,
)
from . import history as history_mod
from .aliases import ArgumentAliases
from .config import Config
from .config import home as config_home
from .config import load as load_config
from .guard import GuardActions
from .history import RecentCalls
from .proc import split_command
from .redact import RedactOutput
from .secret_prompt import PromptUnavailable, ask_secret
from .session import SessionManager, SessionSpec, TransportError, wait_for
from .session.session import TRANSPORTS
from .session.wait import MAX_WAIT_S
from .tool_hints import ToolHints
from .tools_desktop import media_result

GUIDE_FULL = """\
winhand drives the Windows machine it runs on.

Quick rules
- Optional parameters: leave them out. Never write a parameter's name with nothing after it ('' or an
  empty value): the call can fail before it reaches winhand ("could not be parsed as JSON").
- One-shot command that finishes by itself -> `run`:
    run(command='git', args=['log', '-3'])        program + args, no shell, no quoting problems
    run(command='git', args=['commit', '-F', '-'], stdin=msg)
                                                   text such as a commit message goes in on stdin,
                                                   never inside a command line or a here-string
    run(script='...', shell='pwsh')                a multi-line script (pwsh | powershell | cmd |
                                                   python | bash | wsl), written to a file, so $vars,
                                                   quotes and Chinese text arrive exactly as written
    run(command=r'.venv\\Scripts\\python.exe', script='...', cwd=...)
                                                   the same script, run by that interpreter; a
                                                   relative program path is relative to cwd
    run(command='...')                             one command line for PowerShell
  Never put `powershell -Command "..."` inside a command line: the outer PowerShell expands its
  $variables first. Use script= or args= instead. Output comes back as clean UTF-8 text.
  `run` answers within ~40 s; a command still going then comes back with `still_running` and an id:
  it keeps running; job_status(id, since=cursor, wait_s=40) waits for the rest and the exit code;
  call it again with the new cursor until the job ends. Through the relay (claude.ai connectors)
  every call stops at 40 s: a connector ends a call at 60 s. A client on this machine (stdio) that
  shows progress may wait up to 1800 s per call. Never sleep or poll in a loop to wait:
  job_status(wait_s=..., patterns=[...]) does it.
- Waiting without spending turns (cloud sessions, through the relay): job_start, and a run that comes
  back still_running, also return `wake`, one bash line. Run it in your sandbox in the background
  (Claude Code: Bash run_in_background, timeout 7200000 ms): it ends when the job ends and you are
  woken with its last line ({"done":true,"state":...,"exit_code":...}); if it is stopped at 2 h, run it
  again. job_status(id, patterns=[...], wake=true) gives one that also ends when new output matches;
  job_status(files=[path], wake=true) when that file appears or changes; job_status(wake=true) alone
  when this PC is online again. Prefer it to send_later reminders: a wake costs nothing while waiting.
  Replies of run and job_status carry `now`, this PC's local time.
- Scripts for another machine over SSH: remote_run(host, script) uses this machine's keys and ssh
  config and says whether a failure was the connection, host key, key or the script. Prefer it to
  run('ssh', ...): the script goes in on stdin with LF line ends, nothing to quote; secrets=[...]
  hands it stored tokens as environment variables. Files and folders: remote_copy(host, local,
  remote_path, direction='up'|'down'). A tunnel that stays open in the background:
  job_start(command='ssh', args=['-N', '-o', 'ExitOnForwardFailure=yes', '-L',
  '127.0.0.1:8080:localhost:80', host]); job_stop(id) closes it.
  An interactive login: session_start(profile='ssh', vars={'host': ...}).
- Anything interactive, long-running or stateful (shells, REPLs, debuggers, gdbserver, installers,
  serial/telnet consoles, full-screen TUIs) -> a session:
    session_start -> session_send / session_wait -> session_read / session_screen -> session_stop
- Every session result carries `state` + `reason` + `next`:
    running | awaiting_input | needs_user | idle | blocked | exited
  `needs_user` means a password/one-time code/browser sign-in: never invent it. Give URLs to the user,
  or call session_prompt_user so they type a secret into a masked dialog on the machine.
- A token or password that must be stored on the machine: secret_prompt(message, key='NAME') lets the
  person type it into a masked dialog and keeps it in this machine's secret store; you never see it.
  run(..., secrets=['NAME']) and job_start(..., secrets=['NAME']) give it to the program as an
  environment variable, in this conversation and later ones. The names already stored are in the
  instructions you got when connecting ("Stored here") and in context(): use them, do not ask again.
  Never ask the person to paste a token into the chat. «redacted:…» in results marks masked values:
  never write such text back to a file.
- Keys the owner keeps in Harmonia (context() then has a `harmonia` part with its environments): run
  the program that needs them as run(command='harmonia', args=['exec', '--env', '<environment>', '--',
  'npx', 'wrangler', 'deploy']); the program gets them, you do not, and their values are masked as
  «redacted:harmonia:NAME». A new key goes there with secret_prompt(message, harmonia='<environment>/NAME').
  Printing them (harmonia export, var list --show) needs the person's OK; Harmonia's files are off limits.
- session_wait ORs its conditions across several sessions at once (e.g. gdb prompt OR serial "PANIC").
  A timeout is not a failure: call it again to keep waiting; already-returned output is not repeated.
  One wait at a time is enough: identical parallel waits share one answer, and calls sent in
  parallel may reach this machine one after another. To wait on several sessions or jobs, pass
  their ids to one session_wait / job_status call.
- After a connection error, call history() before resending anything: it shows whether your call
  ran, its run id and exit code. For sessions also session_read(since=the last cursor you received).
- Full-screen programs (menuconfig, htop, vim, setup wizards): after keys, session_wait(screen_stable_ms=300)
  then session_screen; `highlighted` shows the selected row.
- Profiles (profile_list) know prompts, exit commands and quirks of common tools: gdb, pyocd-gdbserver,
  pyocd-commander, openocd, jlink, rtthread-msh, serial, telnet, ssh, menuconfig, python, shell.
- Files: fs_read (numbered; tail=N for logs) / fs_edit (exact replace, several edits at once) /
  fs_write / fs_search (content) / fs_find (names) / fs_list (sort='mtime', newer_than='2h') /
  fs_stat (hash='sha256') / fs_op (copy, move, delete to the Recycle Bin, mkdir, clean_scratch) /
  fs_apply_patch (a unified diff onto a work tree: encoding, CRLF and -p handled, all or nothing).
  Prefer these over shell commands for files. fs_read returns sha256: pass it as expected_sha256
  to fs_write/fs_edit when someone else may change the file meanwhile. fs_write(overwrite=false)
  only creates a file that is not there yet. fs_write(append=true) and fs_edit keep the file's own
  line endings (CRLF or LF). fs_op(action='delete') of an empty folder (recursive=false) is no batch
  delete.
  fs_read also shows images and reads PDF (scans as page images), Word, PowerPoint and Excel.
  fs_send hands any file (<= 20 MB) to you as-is in one call (Claude Code saves it in your sandbox);
  fs_write_bytes writes binary content here;
  fs_pick lets the person choose files in a dialog (their way to "upload" to you).
  Moving more than a few KB between your own sandbox/shell and this machine: fs_upload_url /
  fs_download_url give a one-time link for curl, so the bytes never pass through the conversation
  (never paste base64 in parts). Several files at once: fs_download_url(folder, or paths=[...],
  include/exclude) gives one zip; fs_upload_url(folder, extract=true) unpacks a zip or tar you send
  (all or nothing). Over about 8 MB pass size=<bytes>: one link per part, so no single request
  runs into a sandbox's 30 s limit. fs_read(paths=[...]) reads up to 20 files in one call.
  A long Markdown or Python file: fs_read(path, outline=true) lists its headings or classes and
  functions with their line ranges; then fs_read(path, ranges=[[start, end], ...]) reads just those
  parts in one call. A multi-edit fs_edit that misses lists every edit that missed in one answer.
  Keep files you need later in winhand's scratch folder (context() names it; programs see
  %WINHAND_SCRATCH%), not in %TEMP%, which the owner clears. A folder there with a .keep file stays:
  once a week winhand asks the owner whether to move folders unchanged for 14 days to the Recycle Bin
  (fs_op(action='clean_scratch') asks now).
- The desktop like a person: screenshot (desktop, monitor, region or a window) -> input
  (click/type/keys/scroll/drag in the screenshot's pixels) or, more reliably, ui (inspect a
  window's controls, then invoke/set_value/toggle/expand/select by name: buttons, fields, lists,
  trees, menu bars and open menus; also classic Win32/WinForms/Delphi programs and installers,
  even in the background). window lists/focuses windows; clipboard reads/writes text, images and
  copied files.
  Several ways to the same goal, most reliable first: the program's own command line, API or files;
  ui by name; keyboard shortcuts (input keys); ocr for text where there are no controls (canvases,
  games, remote desktops, self-drawn programs): ocr(action='read') lists the lines with screen
  rectangles, ocr(action='click', text='Save') clicks a text, ocr(action='wait', text=...) waits for
  it (state='gone': until it disappears); last, input clicks at pixels, checked with a screenshot.
  When one way fails, take the next.
  Need to see what the person sees, or whether a program/dialog/installer is in the right state?
  Take a screenshot yourself instead of asking them for one, and operate it with ui instead of
  telling them where to click (anything sensitive: ask first). ui(action='wait'),
  window(action='wait'), ocr(action='wait') and screenshot(wait='change' | 'stable') wait for a
  control, a window, a text or the picture instead of sleeping.
  ui reads back after an action: verified=true confirms the observed state; false/null requires
  inspecting the result. A button being invoked does not prove its task finished; do not blindly retry.
  A dialog or popup of the window that the action opened comes back in new_windows; other new
  windows are only counted (other_windows): they may be the person's. inspect gives each control a
  ref (e12): ui(window, action, ref='e12') acts on exactly that one; filter='a|b' takes either text.
  ui(window, steps=[{action, name | ref, value}, ...]) does several actions (also keys, type, wait)
  in order, stops at the first that fails or when a window it does not own opens
  (UNEXPECTED_DIALOG), and ends with a picture of the window or of its dialog.
  input: modifiers=['ctrl'] with a click or scroll, triple_click, hold_key (keys, duration_s),
  keys with repeat=N, cursor_position; window=<title> takes that window's pixels and brings it to
  the front. screenshot(path=...) also saves the picture; a minimized window is shown for it and
  put back. Without a window, screenshot(wait='stable') looks at the window in front.
  The person comes first. ui actions other than click and focus go on in the background while they
  work in another window: no focus taken, no pointer moved. In the window they are in, a dialog of
  it or the window it is a dialog of, and in any WPF window (its controls take the focus), a ui
  action gives way like real input. window move/minimize of a window behind theirs go on too; not
  of a topmost one, and a move not of a minimized or maximized window nor of one lying above
  theirs: those give way. A control that invoke/toggle/select cannot work in place answers
  BACKGROUND_UNAVAILABLE and nothing is done; ui click is then the real
  mouse, your choice to make: it brings the window to the front, as ui focus does (the keyboard
  focus is the front window's). Two kinds of window must be in front first (window focus), or they
  answer BACKGROUND_UNAVAILABLE: one with a classic menu bar for its menus, which Windows works with
  real input, and a Chromium/Electron window (Obsidian, VS Code, Chrome ...) that is minimized or
  completely covered, which would come to the front by itself; prefer such a program's own command
  line. Real input (input, ui click and focus, keys and text, ocr clicks) and window
  focus/restore/maximize/close give way: while the person uses the mouse or keyboard they wait at
  most 2 s for them (all the checks of one call together, also all the steps of ui steps), then
  answer owner_active and do nothing; they are looked at again right before the window comes
  forward or the input goes out (the first use of a program asks the person in between, which can
  take 40 s). Input goes only to a window that was checked: when another one is in front or at the
  point by then, that one is checked first, and input for a named window (window=, a control's
  click) is not sent to any other: keys and text go by the window in front, the mouse by the one
  at the point, or under the pointer without x and y (a drag: where it starts). Modifiers held
  for a mouse action are keys: the window in front is checked for them too. The dialog that asks
  the person about a program does not open while they use the mouse or keyboard or after the stop
  keys, for a background action either: owner_active, nobody was asked. input type with x and y
  clicks, then checks the window in front again before the text ("the click went out, no text was
  typed" when the click brought another one forward that may not have it). A background action is
  judged again
  then too, and once more right before the control is worked: it gives way when its window has
  become the one they work in meanwhile. When the program does not answer in time before its
  control was worked, the action is called off and nothing was done; it is not done later. Then do
  what needs no foreground, or wait with
  window(action='wait', state='owner_idle'), or ask them; do not retry in a loop. After they press
  Ctrl+Alt+Shift+Backspace desktop actions are refused for a minute: ask them before going on. A
  thin frame lines the screen while you operate it (not in screenshots).
  run and job_status name a sign-in or signing window that appeared while a command went quiet
  (`prompts`): it is probably what the command waits for; tell the person.
  A locked screen, a UAC prompt or a disconnected session cannot be seen or operated, and Windows
  drops clicks and keys to programs running as administrator (window list: admin=true): the
  error says which; screenshots and ocr can still read admin windows. Tell the person what to do.
  Program approval: before the AI first clicks, types into or operates a program (input, ui
  actions other than inspect/wait, ocr clicks, window focus/close/move ...), a dialog on the machine
  asks the person: allow until winhand restarts, always allow, or refuse. A call waits up to ~40 s
  for the answer; without one it returns "waiting" (the dialog stays open 2 minutes: call again
  later). After a refusal that program is refused for 10 minutes without asking: ask the person in
  the conversation instead of retrying. window(action='list') shows each window's `approval`
  (always | session | denied | terminal | ask | winhand). Terminals (console windows, Windows
  Terminal, PuTTY ...) are refused: use run or a session, where the guard rules apply. WinHand's own
  windows (its dialogs, its app) are never operated. Reading (screenshot, ocr read, ui inspect) is
  not asked about, except password managers (1Password, Bitwarden, KeePass, KeePassXC, Dashlane,
  Enpass): their windows are neither shown nor operated until the person allows it, for 10 minutes
  each time; other screenshots and ocr black them out (`masked` names them).
- job_start runs PowerShell in the background, independent of winhand (long work, anything that
  restarts or reinstalls winhand, and elevated=true for admin tasks after the person approves UAC);
  follow it with job_status(id, wait_s=40). With args it starts the program directly and stdin= gives
  it text as UTF-8, never through a PowerShell pipe (Codex: command='codex', args=['exec', '-'],
  stdin=brief); stdin_file=<path> feeds it a UTF-8 file instead. job_status shows its stdout and
  stderr while it runs. job_status(id=[a, b]) waits on several jobs, or `run` ids, at once: it
  answers when the first finishes or matches. job_status() lists recent jobs, one status line each
  (prefix='q19-' narrows it); job_stop(id) answers with the state and the last 20 lines.
  keep=true: a job that vanishes without an exit code (the PC restarted, it was killed) is started
  again within a minute by the winhand app; job_stop ends that. quiet_ok_s=<s>: that long without
  output is normal for it (no stall warning before). sys_info(load=true): free memory, CPU, running
  jobs before starting more.
- Something odd about this machine (garbled text, a shim that fails, missing tools)?
  sys_info(checks=true) lists the usual suspects with fixes.
- A tool named here but missing from your tool list (winhand was updated after the conversation
  started): call(tool, arguments) reaches every current tool; help() lists them.
- Skills on this machine are not all listed: the pinned ones and a short map come at the start (and in
  context()), context(path) lists a project's own. For anything that needs a dedicated tool, search
  first with the task's own words: skill(query=['烧录固件', 'flash firmware']) searches every folder,
  project and enabled Claude Code / Codex plugin; skill(area='hardware') lists an area. Load one with
  skill(<id or name>, path=<the folder you work in>) for its SKILL.md and files; follow it, and run its
  scripts here. A project's skill found from another project: check its paths before running it.
- Local MCP servers set up in the winhand app (pyocd-debug, a camera ...): mcp_tools() lists them and
  their tools, mcp_tools(server) gives a server's tools with parameters (starting it if need be), and
  mcp_call(server, tool, arguments) calls one; a call still going after ~40 s returns a call_id for
  mcp_call(call_id=...). Each is also its own MCP endpoint at <relay>/mcp/<name>.
- The machine's owner may have written rules and skills for agents: before working in a folder, and
  again after the conversation is compacted, call context(path=<that folder>) and follow what it
  returns (repo=<owner/name> finds the folder of a repository you only know by name). Calls that read or change the machine are checked against the owner's guard rules
  (~/.winhand/guards.toml, <project>/.winhand/guards.toml): a refusal, or a call held until the person
  at the machine says yes, is the owner's wish; do not work around it.
"""

# What a client shows the model when it connects. Claude Code keeps only the first 4096 characters
# of a server's instructions, so this is the essentials; help() returns GUIDE_FULL.
GUIDE = """\
winhand drives the Windows machine it runs on. help() has the full guide: read it once.

- One-shot command that finishes by itself -> `run`:
    run(command='git', args=['commit', '-F', '-'], stdin=msg)   program + args (+ text on stdin): no
                                              shell, no quoting problems
    run(script='...', shell='pwsh')           multi-line script (pwsh | powershell | cmd | python | bash
                                              | wsl) written to a file: $vars, quotes, Chinese arrive as is
    run(command='...')                        one command line for PowerShell
  Never nest `powershell -Command "..."` in a command line; use script= or args=. `run` answers within
  ~40 s; if still going you get `still_running` + an id: job_status(id, since=cursor, wait_s=40)
  waits for the rest (through the relay 40 s per call). Never sleep or poll in a loop.
- Another machine over SSH -> remote_run(host, script) with this machine's ssh config and keys, not
  run('ssh', ...).
- Interactive or stateful programs (shells, REPLs, gdb, serial/telnet consoles, TUIs, installers) -> a
  session: session_start -> session_send / session_wait -> session_read / session_screen -> session_stop
  (profile_list: gdb, pyocd, serial ...). Results carry `state` + `next`; `needs_user` (a password, code
  or sign-in): never invent it, tell the person or call session_prompt_user. A wait timeout is no failure.
{secrets}
- Files: fs_read / fs_edit / fs_write / fs_search / fs_find / fs_list / fs_stat / fs_op / fs_apply_patch;
  prefer them to shell commands. A file from here into your sandbox: fs_send(path) (<= 20 MB, one call).
  Uploads and bigger files: fs_upload_url / fs_download_url (one-time curl links), never base64 in parts.
- The desktop: take a screenshot yourself instead of asking the person for one. To operate a program
  prefer its own CLI/API, then ui (controls and menus by name), then keys; without controls (canvases,
  self-drawn apps) ocr(action='click', text=...) finds text on screen; input pixel clicks come last.
  screenshot(wait='change' | 'stable') waits for the screen instead of sleeping. The first click, key
  or ui action on a program waits for the person's OK there (window list: `approval`); terminals: use
  run or a session.
- job_start runs in the background, independent of winhand (long work, winhand restarts, elevated=true
  for admin); args= runs a program directly, stdin= or stdin_file= feeds it text (Codex:
  command='codex', args=['exec', '-'], stdin=brief). job_status(id, wait_s=40) follows one or several.
  Through the relay, job_start and a run still going also return `wake`: run it in your sandbox with
  Bash run_in_background and you are woken when the job ends.
- Odd behaviour? sys_info(checks=true). A tool not in your list: call(tool, arguments).
{skills}
- After a connection error, call history() before resending anything.
"""

# The secret store's names, filled in when a client connects: an agent that never calls context()
# still knows which tokens are there and does not ask the person to type one in again.
SECRETS_LINE = (
    "- Tokens and passwords: run(..., secrets=['NAME']) or job_start(..., secrets=[...]) gives the program "
    "the stored value; you never see it. Stored here: {names}. Only a name not stored needs "
    "secret_prompt(message, key='NAME') (the person types it in a masked dialog); never ask for a token "
    "in the chat. «redacted:…» marks masked values: never write them back to a file."
)

GUIDE_CONTEXT = """\
- The machine's owner may have written rules and skills for agents: before working in a folder, and
  again after the conversation is compacted, call context(path=<that folder>, or repo=<owner/name>)
  and follow what it returns. A call refused, or held until the person at the machine says yes, by the owner's guard
  rules is their wish: do not work around it.
"""


INSTRUCTIONS_MAX = 4096  # what Claude Code keeps of a server's instructions


def _secrets_line(room: int) -> str:
    """SECRETS_LINE with the stored names, as many as fit in `room` characters."""

    def line(names: str) -> str:
        return textwrap.fill(
            SECRETS_LINE.replace("{names}", names),
            width=104,
            subsequent_indent="  ",
            break_long_words=False,
            break_on_hyphens=False,
        )

    stored = secret_store.stored_names()
    for shown in range(len(stored), -1, -1):
        more = len(stored) - shown
        names = ", ".join(stored[:shown]) or "none yet"
        if more:
            names = (names + ", " if shown else "") + f"{more} more (context() lists them)"
        text = line(names)
        if len(text) <= room:
            return text
    return line("see context()")


def instructions(cfg: Config, local_stdio: bool = False) -> str:
    """The instructions for this entry point: stdio clients on this machine read their own rules,
    so they get the context() hint only when [context] stdio_hint is set. The secret store's names
    are filled in (refreshed when it changes, see _live)."""
    flag = (cfg.context or {}).get("stdio_hint")
    hint = not local_stdio or flag is True or str(flag).strip().lower() in ("true", "1", "yes", "on")
    guide = GUIDE.replace("{skills}", skills.instructions_line(cfg))
    rest = guide.replace("{secrets}\n", "") + (GUIDE_CONTEXT if hint else "")
    secrets = _secrets_line(INSTRUCTIONS_MAX - len(rest) - 1)
    text = guide.replace("{secrets}", secrets)
    return text + GUIDE_CONTEXT if hint else text


# servers running in this process, so a change to the secret store reaches the next client to connect
_live: weakref.WeakKeyDictionary[FastMCP, tuple[Config, bool]] = weakref.WeakKeyDictionary()


def _refresh_instructions() -> None:
    for server, (cfg, local_stdio) in list(_live.items()):
        server.instructions = instructions(cfg, local_stdio)


secret_store.listeners.append(_refresh_instructions)


READ_SEVERAL_MAX = 20


def _read_clash(paths, offset: int, limit: int, tail, ranges, outline: bool) -> str | None:
    """fs_read's ways of choosing lines exclude one another: say so instead of guessing."""
    lines_chosen = tail is not None or offset != 1 or limit != 2000
    if ranges is not None:
        if paths:
            return "ranges reads several parts of one file: give path, not paths"
        if lines_chosen or outline:
            return "give ranges, or offset/limit/tail, or outline: one way of choosing lines at a time"
    if outline and lines_chosen:
        return "outline shows the whole file's headings; leave out offset/limit/tail (then read parts with ranges)"
    return None


def _read_several(paths: list[str], max_chars: int, encoding: str | None, outline: bool = False) -> dict:
    """fs_read(paths=[...]): text files and documents in one answer, the size budget shared out.
    Pictures need fs_read(path) one at a time: they come back as images. outline=True: each
    text file's outline instead of its lines."""
    paths = list(dict.fromkeys(paths))[:READ_SEVERAL_MAX]
    share = max(2000, max_chars // max(1, len(paths)))
    files: list[dict] = []
    for one in paths:
        kind = media.kind_of(one)
        try:
            if outline:
                if kind in ("image", "document", "legacy_office"):
                    files.append({"path": one, "error": "outline is for text files (Markdown, Python)"})
                else:
                    files.append(fs.fs_outline(one, max_chars=share, encoding=encoding))
            elif kind == "image":
                files.append({"path": one, "note": "a picture: read it with fs_read(path) to see it"})
            elif kind == "document":
                full = winenv.long_path(one)
                if not os.path.isfile(full):
                    files.append({"path": one, "error": f"no such file: {one}"})
                    continue
                result = media.read_document(full, None, False, max_chars=share)
                files.append({**result["facts"], "path": one, "text": result["text"] or "(no text found)"})
            else:
                files.append(fs.fs_read(one, max_chars=share, encoding=encoding))
        except (fs.FsError, media.MediaError, OSError, ValueError) as exc:
            files.append({"path": one, "error": str(exc)})
    return {"files": files, "each_up_to": share}


SSH_HINT = (
    "remote_run(host, script, secrets=[...]) does this with less to get wrong: the script goes in on "
    "stdin with LF line ends, stored secrets reach it as environment variables, and a failure says "
    "whether it was the connection, the host key, the key or the script. Files: remote_copy. A tunnel: "
    "job_start(command='ssh', args=['-N', '-L', '127.0.0.1:<port>:localhost:<port>', host]), job_stop ends it."
)


def _ssh_program(command: str | None) -> bool:
    """`run` started ssh or scp itself (run(command='ssh', args=[...]) or a command line)."""
    first = (command or "").strip().strip('"').split()[:1]
    return bool(first) and Path(first[0]).stem.lower() in ("ssh", "scp")


def _text(value: str) -> TextContent:
    return TextContent(type="text", text=value)


def _none_as_empty(value: Any) -> Any:
    """null for an optional string whose "not given" is the empty string: some clients send it."""
    return "" if value is None else value


def _mcp_result(result: dict) -> ToolResult:
    """A local MCP server's tools/call answer as this tool's own result: content as given."""
    try:
        parsed = CallToolResult.model_validate(result)
    except ValueError:
        text = json.dumps(result, ensure_ascii=False, default=str)
        return ToolResult(content=[_text(text)], is_error=bool(result.get("isError")))
    return ToolResult(
        content=list(parsed.content) or [_text("(the tool returned no content)")],
        structured_content=parsed.structured_content,
        is_error=parsed.is_error,
    )


Ids = Annotated[list[str] | str, Field(description="Session id, or a list of ids to watch together")]


class Edit(BaseModel):
    old: str
    new: str
    replace_all: bool = False


class FileEdits(BaseModel):
    path: str
    old: str | None = None
    new: str | None = None
    replace_all: bool = False
    edits: list[Edit] | None = None
    expected_sha256: str | None = None


def _spec_from_args(transport: str, command: list[str] | str | None, **kw: Any) -> SessionSpec:
    if transport not in TRANSPORTS:
        raise ValueError(f"transport must be one of {TRANSPORTS}")
    argv = split_command(command) if isinstance(command, str) else list(command or [])
    return SessionSpec(transport=transport, argv=argv, **{k: v for k, v in kw.items() if v is not None})


def build_server(
    cfg: Config | None = None, manager: SessionManager | None = None, *, local_stdio: bool = False
) -> FastMCP:
    cfg = cfg if cfg is not None else load_config()
    with contextlib.suppress(Exception):  # programs started here find winhand's scratch folder
        os.environ[config.SCRATCH_ENV] = str(config.scratch_dir(cfg.raw))
    with contextlib.suppress(Exception):  # the stop keys work from the start, not after the first action
        from . import presence

        if presence.settings()["stop_keys"]:
            presence.start()
    sessions = manager or SessionManager()
    mcp = FastMCP("winhand", instructions=instructions(cfg, local_stdio), version=__version__)
    _live[mcp] = (cfg, local_stdio)
    local_servers = [s.name for s in cfg.servers if s.enabled]
    recent = RecentCalls()
    mcp.add_middleware(ToolHints())  # read-only / idempotent / always-load hints on tools/list
    mcp.add_middleware(recent)
    mcp.add_middleware(RedactOutput())  # inside RecentCalls: history only ever sees masked results
    # Claude Code-style names (file_path, old_string, -A ...) become winhand's before anything is judged
    mcp.add_middleware(ArgumentAliases(mcp))
    # innermost: a refusal is masked and recorded like any result; call() runs through it again
    mcp.add_middleware(GuardActions(sessions))

    async def _progress(ctx: Context | None):
        if ctx is None:
            return None

        async def report(elapsed: float, total: float) -> None:
            try:
                await ctx.report_progress(elapsed, total)
            except Exception:
                pass

        return report

    # ------------------------------------------------------------------ meta

    @mcp.tool
    async def help() -> str:
        """How to use winhand well (read once at the start)."""
        names = sorted(t.name for t in await mcp.list_tools())
        return (
            GUIDE_FULL
            + f"\nTools on this machine (winhand {__version__}): {', '.join(names)}\n"
            + "If one of them is missing from your own tool list (your client loaded the list when the "
            "conversation started, before winhand was updated), reach it with call(tool, arguments).\n"
        )

    @mcp.tool
    async def call(
        tool: Annotated[str, Field(description="Name of any winhand tool, e.g. screenshot")],
        arguments: Annotated[dict | None, Field(description="Its arguments, as that tool takes them")] = None,
    ):
        """Call any winhand tool by name. For tools missing from your tool list: clients keep the
        list they loaded when the conversation started, so tools added by a winhand update only
        show up here (help() lists them all). Pictures come back as with the tool itself."""
        if tool == "call":
            return {"error": "call cannot call itself"}
        try:
            return await mcp.call_tool(tool, arguments or {})
        except Exception as exc:  # unknown tool, bad arguments: tell the model, do not raise
            names = sorted(t.name for t in await mcp.list_tools())
            return {"error": f"{type(exc).__name__}: {exc}", "tools": names}

    @mcp.tool
    async def sys_info(
        checks: Annotated[
            bool,
            Field(description="Also check for setups that break tools (PowerShell, code page, shims ...)"),
        ] = False,
        load: Annotated[
            bool, Field(description="Also report memory, CPU usage and running job/run counts")
        ] = False,
    ) -> dict:
        """Machine facts: OS, shell, code page, available dev tools, serial ports, local MCP servers.
        With checks=true, a health check of the things that commonly trip work here, with fixes."""
        info = await asyncio.to_thread(proc.sys_info, load)
        if checks:
            info["checks"] = await asyncio.to_thread(proc.doctor)
            entries = [s.entry for s in local_mcp.services().services.values()]
            info["checks"] += await asyncio.to_thread(venv_repair.checks, entries)
            info["checks"] += await asyncio.to_thread(desktop.checks)
        info["winhand"] = __version__
        info["local_mcp_servers"] = {
            "names": local_servers,
            "note": "mcp_tools() lists their tools, mcp_call(server, tool, arguments) calls one",
        }
        from . import presence

        info["desktop_owner"] = presence.status()  # waiting for the person, the stop keys, the frame
        return info

    @mcp.tool
    async def context(
        path: Annotated[
            str | None,
            Field(
                description="The folder (or a file in it) you are about to work in; omit for the machine-wide "
                "part. With repo, a relative path is inside that repository's checkout"
            ),
        ] = None,
        repo: Annotated[
            str | None,
            Field(
                description="owner/name (or a git remote URL) of the repository you work on, when you do not "
                "know where it is checked out on this machine"
            ),
        ] = None,
        brief: Annotated[
            bool, Field(description="Skills by id and name only (skill(name) loads one): a shorter answer")
        ] = False,
        since: Annotated[
            str | None,
            Field(
                description="The digest of an earlier answer that is still in your conversation: if nothing "
                "changed the answer is just `unchanged`. Never after compaction (you no longer have it)"
            ),
        ] = None,
    ) -> dict:
        """This machine's rules and skills for agents, read the way Codex and Claude Code read them:
        the global rule files, AGENTS.md / CLAUDE.md / .claude/rules from the project down to `path`
        (with their @imports), the project's own skills, the pinned ones and a map of the rest (search
        them with skill(query=...)), the guard rules in force and the local MCP servers. Call it before
        working in a folder and again after the conversation is compacted."""
        full = await asyncio.to_thread(workspace.context, cfg, path, repo, since)
        mark = full["digest"]
        if since and since.strip() == mark:
            return {
                "unchanged": True,
                "digest": mark,
                **({"path": full["path"]} if full.get("path") else {}),
                "note": "the same rules, skills and guards as the answer with this digest: keep following "
                "it. If that answer is no longer in your conversation, call context again without since",
            }
        return {**(workspace.briefed(full) if brief else full), "digest": mark}

    @mcp.tool
    async def skill(
        name: Annotated[
            str | None,
            Field(
                description="Load this skill: its id (project:..., user:..., plugin:...) or its name, as the "
                "map, context() or a search gave it"
            ),
        ] = None,
        query: Annotated[
            str | list[str] | None,
            Field(
                description="Search instead: one to four words of the task, in the person's language and in "
                "English (['烧录固件', 'flash firmware']); every folder, project and enabled plugin is searched"
            ),
        ] = None,
        path: Annotated[
            str | None,
            Field(
                description="The folder you work in: its project's own skills come first (and a project's "
                "skill needs it: the load.path a search gave)"
            ),
        ] = None,
        repo: Annotated[
            str | None, Field(description="owner/name of the repository you work on, instead of path")
        ] = None,
        area: Annotated[
            str | None,
            Field(description="Search within one area of the map: " + ", ".join(skills.AREA_KEYS)),
        ] = None,
        limit: Annotated[
            int, Field(description="How many search results (at most 30)")
        ] = skills.SEARCH_LIMIT,
    ) -> dict:
        """This machine's skills. With name: load one, as Claude Code's Skill tool does: its SKILL.md
        (the instructions to follow), its folder and the files in it; the scripts it names run on this
        machine. With query (or area): search them all, those of the folder you work in first, and get
        each one's id and how to load it. Search before working on anything that needs a dedicated tool:
        not every skill is listed at the start."""
        if name and name.strip():
            return await asyncio.to_thread(workspace.skill, cfg, name, path, repo)
        queries = [query] if isinstance(query, str) else list(query or [])
        if not any(q.strip() for q in queries) and not area:
            raise ValueError("give name= to load a skill, or query= (or area=) to search them")
        if area and area not in skills.AREA_KEYS:
            raise ValueError(f"area is one of {', '.join(skills.AREA_KEYS)}")
        return await asyncio.to_thread(skills.search_folder, cfg, queries, path, repo, area, limit)

    @mcp.tool
    async def mcp_tools(
        server: Annotated[
            str | None, Field(description="A local MCP server's name; omit to see all of them")
        ] = None,
    ) -> dict:
        """The MCP servers set up in the winhand app on this machine and their tools. Without server:
        each enabled server, its state and its tools as last listed (nothing is started). With server:
        starts it if need be and lists every tool with its description and parameters (inputSchema).
        Call a tool with mcp_call."""
        await local_mcp.refresh()  # a server just added to config.toml is there at once
        if not server:
            return {
                "servers": await asyncio.to_thread(local_mcp.overview),
                "next": "mcp_tools(server) for a server's tools with their parameters; "
                "mcp_call(server, tool, arguments) calls one",
            }
        listed = await local_mcp.listing(server)
        if listed is None:
            return {
                "server": server,
                "still_running": True,
                "next": f"{server} is still starting (some take minutes); call mcp_tools({server!r}) again to "
                "keep waiting",
            }
        out = {"server": server, "tools": listed.get("tools") or []}
        if listed.get("instructions"):
            out["instructions"] = listed["instructions"]
        return out

    @mcp.tool
    async def mcp_call(
        server: Annotated[
            str | None, Field(description="The local MCP server, as mcp_tools names it")
        ] = None,
        tool: Annotated[str | None, Field(description="The name of one of its tools")] = None,
        arguments: Annotated[
            dict | None, Field(description="The tool's arguments, as its inputSchema describes them")
        ] = None,
        timeout_s: Annotated[
            float,
            Field(
                description="Give up on the tool after this many seconds (starting the server not counted)"
            ),
        ] = 120,
        call_id: Annotated[
            str | None,
            Field(
                description="Keep waiting for a call that came back still_running: its call_id, nothing else"
            ),
        ] = None,
    ):
        """Call a tool of a local MCP server on this machine (mcp_tools lists them). The answer comes
        back as the server gave it, text and pictures. A call still going after ~40 s comes back with
        still_running and a call_id; mcp_call(call_id=...) waits for the rest."""
        if call_id:
            result, pending = await local_mcp.wait_call(call_id)
        else:
            await local_mcp.refresh()
            if not server or not tool:
                raise ValueError("give server and tool (mcp_tools lists them), or call_id to keep waiting")
            if timeout_s <= 0:
                raise ValueError("timeout_s must be more than 0")
            result, pending = await local_mcp.start_call(server, tool, arguments or {}, timeout_s)
        if pending is not None:
            return {
                "still_running": True,
                "call_id": pending,
                "next": f"mcp_call(call_id={pending!r}) waits up to 40 s more for the answer",
            }
        return _mcp_result(result)

    # ------------------------------------------------------------ processes

    @mcp.tool
    async def run(
        command: Annotated[
            str | None,
            Field(
                description="Program name (with `args`) or one command line for PowerShell (without `args`)"
            ),
        ] = None,
        args: Annotated[
            list[str] | None, Field(description="Arguments passed verbatim, no shell involved")
        ] = None,
        cwd: str | None = None,
        timeout_s: Annotated[
            float,
            Field(description="Kill the process tree after this many seconds (it may outlive this answer)"),
        ] = 120,
        env: dict[str, str] | None = None,
        stdin: Annotated[str | None, Field(description="Text piped to stdin")] = None,
        script: Annotated[
            str | None,
            Field(
                description="A multi-line script, written to a file and run by `shell`, or by `command` "
                "when that is an interpreter (a project's .venv\\Scripts\\python.exe, node ...): quotes, "
                "$variables and non-ASCII text need no escaping"
            ),
        ] = None,
        shell: Annotated[
            str | None,
            Field(
                description="For script: pwsh (default) | powershell | cmd | python | bash (Git Bash) | wsl"
            ),
        ] = None,
        raw: Annotated[bool, Field(description="Keep ANSI colour codes in the output")] = False,
        lang: Annotated[
            str | None, Field(description="'en': ask dotnet/MSBuild/Visual Studio for English messages")
        ] = None,
        secrets: Annotated[
            list[str] | None,
            Field(
                description="Names in this machine's secret store (context() lists them; "
                "secret_prompt(key=...) adds one): the program gets them as environment variables, you "
                "never see the values"
            ),
        ] = None,
    ) -> dict:
        """Run a command or script to completion and return exit code, stdout and stderr. Answers
        within about 40 s: if it is still going then, the answer has `still_running` and an id, it
        keeps running, and job_status(id, wait_s=40) waits for the rest.
        Use a session instead for anything interactive or that must keep running."""
        result = await asyncio.to_thread(
            lambda: proc.run(
                command,
                args,
                cwd,
                timeout_s,
                env,
                stdin,
                script=script,
                shell=shell,
                raw=raw,
                lang=lang,
                secrets=secrets,
            )  # fmt: skip
        )
        if script is None and _ssh_program(command) and isinstance(result, dict):
            result["hint_ssh"] = SSH_HINT
        result["now"] = datetime.now().astimezone().isoformat(timespec="seconds")
        if result.get("still_running") and waiting.relayed():
            result["wake"] = transfer.issue_wait({"job": result["id"]})["wake"]
            result["wake_note"] = transfer.WAKE_NOTE
        return result

    @mcp.tool
    async def remote_run(
        host: Annotated[str, Field(description="An alias from this machine's ~/.ssh/config, or user@host")],
        script: Annotated[str, Field(description="The script to run there (sent through stdin)")],
        shell: Annotated[
            str, Field(description="Remote interpreter: bash (default), sh, zsh, python3 ...")
        ] = "bash",
        args: Annotated[list[str] | None, Field(description="Arguments for the script ($1, $2 ...)")] = None,
        env: Annotated[dict[str, str] | None, Field(description="Exported before the script runs")] = None,
        cwd: Annotated[str | None, Field(description="Remote folder to run in")] = None,
        timeout_s: float = 120,
        secrets: Annotated[
            list[str] | None,
            Field(
                description="Names in this machine's secret store: exported to the script on the other "
                "machine (sent over ssh's stdin, never on a command line); you never see the values"
            ),
        ] = None,
    ) -> dict:
        """Run a script on another machine over SSH from this one, with this machine's keys and ssh
        config (aliases, ProxyJump). Non-interactive (BatchMode), with keep-alives. Answers like `run`
        (still_running + job_status for long ones); on failure `ssh_error` says whether it was the
        connection, the host key, the key, or the script itself. Files: remote_copy."""
        if secrets:
            try:
                env = {**(env or {}), **secret_store.load(list(secrets))}
            except secret_store.SecretError as exc:
                return {"error": str(exc)}
        return await asyncio.to_thread(remote.remote_run, host, script, shell, args, env, cwd, timeout_s)

    @mcp.tool
    async def remote_copy(
        host: Annotated[str, Field(description="An alias from this machine's ~/.ssh/config, or user@host")],
        local: Annotated[str, Field(description="File or folder on this machine")],
        remote_path: Annotated[str, Field(description="File or folder on the other machine")],
        direction: Annotated[
            str, Field(description="up: this machine -> host (default); down: host -> this machine")
        ] = "up",
        timeout_s: float = 600,
    ) -> dict:
        """Copy a file or a folder between this machine and another one over scp, with this machine's
        ssh config and keys (the way remote_run reaches it). Answers like `run` (still_running +
        job_status for big copies)."""
        return await asyncio.to_thread(remote.remote_copy, host, local, remote_path, direction, timeout_s)

    @mcp.tool
    async def proc_list(
        name: Annotated[str | None, Field(description="Filter by name/command line substring")] = None,
        limit: int = 100,
    ) -> dict:
        """List running processes (pid, name, memory, start time, command line)."""
        return await asyncio.to_thread(proc.proc_list, name, limit)

    @mcp.tool
    async def proc_kill(pid: int, tree: bool = True, force: bool = False) -> dict:
        """Terminate a process (and by default its children)."""
        return await asyncio.to_thread(proc.proc_kill, pid, tree, force)

    # -------------------------------------------------------------- sessions

    @mcp.tool
    def profile_list() -> list[dict]:
        """Session profiles (built-in + ~/.winhand/profiles/*.toml) with the vars each needs."""
        return profiles.list_profiles()

    @mcp.tool
    async def session_start(
        ctx: Context,
        profile: Annotated[
            str | None,
            Field(description="Profile name from profile_list (e.g. gdb, rtthread-msh, menuconfig)"),
        ] = None,
        command: Annotated[
            list[str] | str | None,
            Field(description="Program + args (pty/pipe). Leave out for an interactive shell"),
        ] = None,
        args: Annotated[
            list[str] | None, Field(description="Extra args appended to the profile's command")
        ] = None,
        vars: Annotated[
            dict[str, str] | None, Field(description="Values for profile placeholders, e.g. {'port': 'COM5'}")
        ] = None,
        transport: Annotated[
            str, Field(description="pty (real terminal, default) | pipe | serial | tcp")
        ] = "pty",
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        name: str | None = None,
        port: Annotated[
            str | None, Field(description="Serial port (COM3, /dev/ttyUSB0) or pyserial URL")
        ] = None,
        baudrate: int | None = None,
        host: str | None = None,
        tcp_port: int | None = None,
        encoding: str | None = None,
        prompts: Annotated[
            list[str] | None, Field(description="Regexes for this program's input prompt")
        ] = None,
        exit_command: str | None = None,
        restart_on_exit: Annotated[
            int | None,
            Field(
                ge=0,
                le=100,
                description="Start the program again (up to this many times) when it exits by itself, "
                "e.g. a `ssh host tail -F log` watcher after the connection drops",
            ),
        ] = None,
        cols: int | None = None,
        rows: int | None = None,
        startup_wait_s: Annotated[
            float, Field(description="How long to wait for the program to settle")
        ] = 15,
        lang: Annotated[
            str | None, Field(description="'en': ask dotnet/MSBuild/Visual Studio for English messages")
        ] = None,
    ) -> dict:
        """Start an interactive session (process in a real terminal, plain pipes, serial port or TCP socket),
        wait until it settles and return its first output and state."""
        if lang:
            if lang.lower() != "en":
                return {"error": "lang supports 'en'"}
            env = {**winenv.ENGLISH, **(env or {})}
        overrides = dict(
            transport=None if profile else transport,
            cwd=cwd,
            env=env,
            name=name,
            port=port,
            baudrate=baudrate,
            host=host,
            tcp_port=tcp_port,
            encoding=encoding,
            exit_command=exit_command,
            restart_on_exit=restart_on_exit,
            cols=cols,
            rows=rows,
        )
        extras: dict = {"init": [], "notes": ""}
        try:
            if profile:
                data = profiles.get_profile(profile)
                if command is not None:
                    overrides["argv"] = split_command(command) if isinstance(command, str) else command
                if prompts:
                    overrides["prompts"] = prompts + list(data.get("prompts", []))
                spec, extras = profiles.build_spec(data, variables=vars, extra_args=args, overrides=overrides)
            else:
                argv = split_command(command) if isinstance(command, str) else list(command or [])
                spec = _spec_from_args(
                    transport,
                    [*argv, *(args or [])],
                    prompts=prompts,
                    **{k: v for k, v in overrides.items() if k != "transport"},
                )
            session = await asyncio.to_thread(sessions.create, spec)
        except (TransportError, KeyError, ValueError) as exc:
            return {"error": str(exc)}

        ready = spec.ready or {}
        progress = await _progress(ctx)
        if ready.get("patterns"):
            result = await wait_for(
                sessions,
                [session.id],
                patterns=ready["patterns"],
                timeout_s=min(float(ready.get("timeout_s", startup_wait_s)), MAX_WAIT_S),
                progress=progress,
                since={session.id: 0},
            )
        else:
            result = await wait_for(
                sessions,
                [session.id],
                states=["awaiting_input", "needs_user", "exited"],
                quiet_ms=1500,
                quiet_after_output=True,
                timeout_s=startup_wait_s,
                progress=progress,
                since={session.id: 0},
            )
        snap = result["sessions"][session.id]
        init_log = []
        for cmd in extras.get("init", []):
            if not session.alive:
                break
            session.send(cmd, submit=True)
            r = await wait_for(sessions, [session.id], timeout_s=10)
            init_log.append({"sent": cmd, "state": r["sessions"][session.id]["state"]})
        if init_log:
            snap = session.snapshot()
            snap["init"] = init_log
        out = {"session": session.summary(), **snap}
        if result.get("hit"):
            out["startup"] = result["hit"]
        if extras.get("notes"):
            out["notes"] = extras["notes"].strip()
        return out

    @mcp.tool
    async def session_send(
        ctx: Context,
        id: str,
        text: Annotated[str | None, Field(description="Text to type (sent as-is)")] = None,
        keys: Annotated[
            list[str] | None,
            Field(
                description="Keys after the text: Enter, Tab, Esc, Up, Down, Left, Right, PageUp, PageDown, Home, End, F1-F12, Backspace, Delete, Space, Ctrl+C, Alt+X"
            ),
        ] = None,
        submit: Annotated[
            bool, Field(description="Press the session's line ending after text/keys (runs a command)")
        ] = False,
        wait_s: Annotated[
            float,
            Field(
                description="Then wait up to this long for a prompt/quiet before returning (0 = return immediately)"
            ),
        ] = 5,
        include_screen: Annotated[
            bool | None,
            Field(description="Add the virtual screen; default: when the program redraws a full-screen UI"),
        ] = None,
    ) -> dict:
        """Type into a session and return what it printed in response, with the resulting state.
        Full-screen programs (menuconfig, installers, TUIs) also get their screen, since their output
        is only redraw fragments."""
        try:
            session = sessions.get(id)
            since = session.read_cursor
            await asyncio.to_thread(session.send, text, keys, submit)
        except (KeyError, TransportError, ValueError) as exc:
            return {"error": str(exc)}
        if wait_s <= 0:
            screen = include_screen if include_screen is not None else session.redraws_screen(since)
            return session.snapshot(since=since, with_screen=screen)
        result = await wait_for(
            sessions,
            [id],
            states=["awaiting_input", "needs_user", "exited"],
            quiet_ms=1200,
            quiet_after_output=True,
            timeout_s=wait_s,
            since={id: since},
            progress=await _progress(ctx),
            include_screen=bool(include_screen),
        )
        snap = result["sessions"][id]
        if include_screen is None and session.screen is not None and session.redraws_screen(since):
            snap["screen"] = session.screen.snapshot()
        if result.get("timed_out"):
            snap["note"] = "still busy; use session_wait to keep waiting"
        return snap

    @mcp.tool
    async def session_wait(
        ctx: Context,
        ids: Ids,
        patterns: Annotated[
            list[str] | None, Field(description="Regexes (multiline) searched in new output")
        ] = None,
        ignore_case: bool = False,
        states: Annotated[
            list[str] | None,
            Field(
                description="Stop when a session reaches one of: awaiting_input, idle, blocked, running, exited"
            ),
        ] = None,
        quiet_ms: Annotated[
            int | None, Field(description="Stop once a session printed nothing for this long")
        ] = None,
        screen_stable_ms: Annotated[
            int | None, Field(description="Stop once a full-screen UI stopped changing for this long")
        ] = None,
        min_chars: Annotated[int | None, Field(description="Stop once this much new output arrived")] = None,
        timeout_s: Annotated[
            float,
            Field(
                description="Max wait for this call: 40 s (up to 1800 s for a client on this machine "
                "that shows progress); call again to keep waiting"
            ),
        ] = 30,
        include_screen: bool = False,
    ) -> dict:
        """Wait until something happens in one or more sessions. Conditions are OR-ed across all sessions;
        with no condition it waits for a prompt, a request for the user, or exit. `needs_user` and exit
        always end the wait. Returns which session/condition fired plus each session's new output and state."""
        id_list = [ids] if isinstance(ids, str) else list(ids)
        ceiling = waiting.limit(ctx, timeout_s)
        key = coalesce.freeze(
            ("session_wait", id_list, patterns, ignore_case, states, quiet_ms, screen_stable_ms, min_chars)
            + (ceiling, include_screen)
        )

        async def wait() -> dict:
            try:
                return await wait_for(
                    sessions,
                    id_list,
                    patterns=patterns,
                    ignore_case=ignore_case,
                    states=states,
                    quiet_ms=quiet_ms,
                    screen_stable_ms=screen_stable_ms,
                    min_chars=min_chars,
                    timeout_s=ceiling,
                    include_screen=include_screen,
                    max_wait_s=max(ceiling, waiting.SHORT_WAIT_S),
                )
            except (KeyError, ValueError) as exc:
                return {"error": str(exc)}

        # each caller gets its own progress beat (the wait itself may be shared with identical calls)
        return await waiting.heartbeat(ctx, coalesce.shared(key, wait), ceiling, "session_wait")

    @mcp.tool
    def session_read(
        id: str,
        since: Annotated[
            int | None, Field(description="Cursor to read from (default: everything unread)")
        ] = None,
        max_chars: int = 20000,
    ) -> dict:
        """Page through a session's output (escape codes removed). Returns a cursor for the next call.
        After a lost response, pass the last cursor you actually received to recover its output;
        use since=0 if unknown (old output outside the memory window is available in log_file)."""
        try:
            session = sessions.get(id)
        except KeyError as exc:
            return {"error": str(exc)}
        return {"id": id, "state": session.state()["state"], **session.read(since, max_chars)}

    @mcp.tool
    def session_screen(id: str) -> dict:
        """What a full-screen terminal program currently shows: lines, cursor, highlighted (selected) rows."""
        try:
            session = sessions.get(id)
        except KeyError as exc:
            return {"error": str(exc)}
        if session.screen is None:
            return {
                "error": f"session {id} has no virtual screen (only pty sessions or screen=true); "
                "use session_read"
            }
        return {"id": id, **session.state(), "screen": session.screen.snapshot()}

    @mcp.tool
    def session_list() -> list[dict]:
        """All sessions with transport, state, unread output and log file."""
        return [s.summary() for s in sessions.list()]

    @mcp.tool
    async def session_stop(
        id: str,
        force: bool = False,
        forget: Annotated[bool, Field(description="Remove it from session_list afterwards")] = True,
    ) -> dict:
        """End a session (sends the profile's exit command first unless force=true)."""
        try:
            session = sessions.get(id)
        except KeyError as exc:
            return {"error": str(exc)}
        final = session.collect()
        result = await asyncio.to_thread(session.stop, force)
        if forget:
            sessions.remove(id)
        return {**result, "final_output": final["output"]}

    @mcp.tool
    def session_resize(id: str, cols: int, rows: int) -> dict:
        """Resize a session's terminal (pty) and virtual screen."""
        try:
            session = sessions.get(id)
            session.resize(cols, rows)
        except (KeyError, TransportError) as exc:
            return {"error": str(exc)}
        return {"id": id, "cols": cols, "rows": rows}

    @mcp.tool
    async def session_prompt_user(
        id: str,
        message: Annotated[
            str, Field(description="What to ask the person at the machine, e.g. 'npm one-time password'")
        ],
        submit: bool = True,
    ) -> dict:
        """Open a masked input dialog on the machine's desktop and send the answer directly to the session.
        Literal echoes are masked in session output, virtual screens and logs, including split reads.
        Use for passwords/OTPs; this cannot protect secrets a program encodes or transforms."""
        try:
            session = sessions.get(id)
        except KeyError as exc:
            return {"error": str(exc)}
        try:
            value = await asyncio.to_thread(ask_secret, "winhand", message)
        except PromptUnavailable as exc:
            return {
                "error": str(exc),
                "hint": "Ask the user to type it in a terminal on the machine instead.",
            }
        if value is None:
            return {"id": id, "sent": False, "reason": "the user cancelled"}
        since = session.read_cursor
        try:
            await asyncio.to_thread(session.send_secret, value, submit)
        except TransportError as exc:
            return {
                "id": id,
                "sent": None,
                "error": str(exc),
                "hint": "Input delivery is uncertain; inspect the session before sending it again.",
            }
        result = await wait_for(
            sessions, [id], quiet_ms=1500, quiet_after_output=True, timeout_s=10, since={id: since}
        )
        return {"id": id, "sent": True, **result["sessions"][id]}

    @mcp.tool
    async def secret_prompt(
        message: Annotated[
            str, Field(description="What to ask for, e.g. 'Cloudflare API token (Zone DNS edit)'")
        ],
        save_to: Annotated[
            str | None, Field(description="File to store it in (only this user can read it)")
        ] = None,
        key: Annotated[
            str | None,
            Field(
                description="A name such as CLOUDFLARE_API_TOKEN. Alone: kept in this machine's secret "
                "store, which run/job_start(secrets=[name]) hand to programs. With save_to: a KEY=value "
                "line in that .env file (others kept)"
            ),
        ] = None,
        credential: Annotated[
            str | None, Field(description="Or: a Windows Credential Manager entry name to store it under")
        ] = None,
        validate: Annotated[
            str | None, Field(description="Regex the value must match (format check; asks again if not)")
        ] = None,
        harmonia: Annotated[
            str | None,
            Field(
                description="Or: <environment>/<NAME> to store it in Harmonia, which syncs it to the "
                "owner's other machines (context() lists the environments); then run programs with "
                "harmonia exec --env <environment> -- ..."
            ),
        ] = None,
    ) -> dict:
        """Ask the person at the machine to type a secret (masked dialog) and store it there without it
        ever reaching you: you get back only where it was saved. It is also masked in later results.
        Use this whenever a token or password must exist on the machine. A token a program needs
        (Cloudflare, GitHub ...): secret_prompt(message, key='NAME') once, then
        run(..., secrets=['NAME']) every time, in this and later conversations. A name already stored
        (winhand's instructions and context() list them) needs no prompt; ask again only to replace it."""

        def work():
            try:
                return secret_store.prompt_and_save(
                    message, save_to, key, credential, validate, harmonia_target=harmonia
                )
            except (secret_store.SecretError, PromptUnavailable, fs.FsError, OSError) as exc:
                return {"error": str(exc)}

        return await asyncio.to_thread(work)

    # ----------------------------------------------------------------- files

    def _fs(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except (fs.FsError, OSError, UnicodeError, ValueError) as exc:
            return {"error": str(exc)}

    @mcp.tool
    async def fs_read(
        path: Annotated[str | None, Field(description="The file (or give several as paths)")] = None,
        paths: Annotated[
            list[str] | None,
            Field(description="Several text files or documents in one call, each with its share of the size"),
        ] = None,
        offset: Annotated[int, Field(description="Text: 1-based first line")] = 1,
        limit: Annotated[int, Field(description="Text: number of lines")] = 2000,
        pages: Annotated[str | None, Field(description="PDF/PowerPoint: pages such as '1-3,5'")] = None,
        render_pages: Annotated[bool, Field(description="PDF: also return the pages as images")] = False,
        region: Annotated[
            list[int] | None,
            Field(description="Image: only [left, top, width, height] of it, in the file's pixels (zoom in)"),
        ] = None,
        tail: Annotated[int | None, Field(ge=1, description="Text: only the last N lines (logs)")] = None,
        max_chars: Annotated[
            int,
            Field(
                ge=1000,
                description="Text: stop adding lines past this size (a Chinese character counts 3, "
                "about its token cost); the answer says where to go on",
            ),
        ] = fs.READ_MAX_CHARS,
        encoding: Annotated[
            str | None, Field(description="Text: force the encoding, e.g. gbk (default: detected)")
        ] = None,
        ranges: Annotated[
            list[list[int]] | None,
            Field(
                description="Text: several parts of this file in one read, [[start, end], ...] (1-based, end included)"
            ),
        ] = None,
        outline: Annotated[
            bool,
            Field(
                description="Markdown headings or Python classes/functions with their line ranges, instead of the text"
            ),
        ] = False,
    ):
        """Read any file. Text: numbered lines (UTF-8/GBK/BOM detected) plus the file's sha256;
        also logs another program is still writing. Images: returned as a picture you can see.
        PDF, Word (.docx), PowerPoint (.pptx), Excel (.xlsx): extracted text; PDF pages without
        text (scans) come back as page images. Other binaries: use fs_send. A long file:
        outline=true first, then ranges for the parts you need."""
        clash = _read_clash(paths, offset, limit, tail, ranges, outline)
        if clash:
            return {"error": clash}
        if paths:
            return await asyncio.to_thread(
                _read_several, [*([path] if path else []), *paths], max_chars, encoding, outline
            )
        if not path:
            return {"error": "give path (or paths=[...] for several files)"}
        kind = media.kind_of(path)
        if ranges is not None or outline:
            if kind in ("image", "document", "legacy_office"):
                what = "ranges" if ranges is not None else "outline"
                return {
                    "error": f"{what} is for text files; read {Path(path).name} with fs_read(path) (PDF: pages=...)"
                }
            if outline:
                return await asyncio.to_thread(_fs, fs.fs_outline, path, max_chars, encoding)
            return await asyncio.to_thread(_fs, fs.fs_read_ranges, path, ranges, max_chars, encoding)
        full = winenv.long_path(path)
        if kind in ("image", "document") and not os.path.isfile(full):
            return {"error": f"no such file: {path}"}
        try:
            if kind == "image":
                data, fmt, facts = await asyncio.to_thread(media.read_image, full, media.MAX_SIDE, region)
                facts["path"] = path
                return media_result(facts, Image(data=data, format=fmt))
            if kind == "document":
                result = await asyncio.to_thread(media.read_document, full, pages, render_pages)
                result["facts"]["path"] = path
                text = result["text"] or "(no text found)"
                # explicit content blocks: a list of plain strings would be merged into one JSON string.
                # The text goes into the structured copy as well: Claude Code shows the model that copy
                # instead of the text blocks, and without it the model saw only the page count.
                return media_result(
                    result["facts"],
                    _text(text),
                    *[Image(data=data, format=fmt) for data, fmt, _ in result["images"]],
                    structured_extra={"text": text},
                )
        except (media.MediaError, ImportError, OSError, ValueError) as exc:
            return {"error": str(exc)}
        if kind == "legacy_office":
            return {
                "error": f"{Path(path).suffix} is the old binary Office format; open and save it as "
                ".docx/.xlsx/.pptx (or convert with LibreOffice via run) to read it"
            }
        return await asyncio.to_thread(_fs, fs.fs_read, path, offset, limit, tail, max_chars, encoding)

    @mcp.tool
    async def fs_write(
        path: str,
        content: str,
        encoding: str = "utf-8",
        append: Annotated[bool, Field(description="Add to the end instead of replacing the file")] = False,
        overwrite: Annotated[
            bool, Field(description="false: create only, refuse if the file already exists")
        ] = True,
        expected_sha256: Annotated[
            str,
            BeforeValidator(_none_as_empty),
            Field(
                description="Only write if the file still has this sha256 (from fs_read). Leave it out "
                "to write without that check"
            ),
        ] = "",
    ) -> dict:
        """Create or overwrite a file (parent folders are created). Replacing is atomic: a reader
        never sees half a file. Returns the new sha256."""
        return await asyncio.to_thread(
            _fs, fs.fs_write, path, content, encoding, True, append, expected_sha256, overwrite
        )

    @mcp.tool
    async def fs_edit(
        path: Annotated[
            str | None, Field(description="The file to edit (or files=[...] for several)")
        ] = None,
        old: Annotated[
            str | None, Field(description="Exact text to replace (must be unique unless replace_all)")
        ] = None,
        new: Annotated[
            str | None,
            Field(description="Replacement text. To delete text, use edits=[{old, new: ''}]"),
        ] = None,
        replace_all: bool = False,
        edits: Annotated[
            list[Edit] | None,
            Field(
                description="Several replacements at once, applied in order: all succeed or none is written"
            ),
        ] = None,
        expected_sha256: Annotated[
            str,
            BeforeValidator(_none_as_empty),
            Field(
                description="Only edit if the file still has this sha256 (from fs_read). Leave it out "
                "to edit without that check"
            ),
        ] = "",
        files: Annotated[
            list[FileEdits] | None,
            Field(
                description="Several files at once, each {path, old, new} or {path, edits: [...]}: every "
                "edit is checked first and if one fails nothing is written"
            ),
        ] = None,
        dry_run: Annotated[
            bool, Field(description="Show the diff of what would change; write nothing")
        ] = False,
    ) -> dict:
        """Replace exact snippets in a file, or in several files at once (all or nothing); keeps each
        file's encoding and CRLF/LF line endings. dry_run=true shows the diff first."""
        if files:
            entries = [f.model_dump() for f in files]
            if path:
                ops = [e.model_dump() for e in edits] if edits else None
                entries.insert(
                    0, {"path": path, "old": old, "new": new, "replace_all": replace_all, "edits": ops}
                )
            return await asyncio.to_thread(_fs, fs.fs_edit_files, entries, dry_run)
        if not path:
            return {"error": "give path (or files=[...] for several files)"}
        ops = [e.model_dump() for e in edits] if edits else None
        return await asyncio.to_thread(
            _fs, fs.fs_edit, path, old, new, replace_all, ops, expected_sha256, dry_run
        )

    @mcp.tool
    async def fs_list(
        path: str = ".",
        depth: int = 1,
        pattern: str | None = None,
        show_hidden: bool = False,
        sort: Annotated[
            str, Field(description="name | mtime (newest first) | size (largest first)")
        ] = "name",
        newer_than: Annotated[
            str | None, Field(description="Only entries changed since: '2h', '3d' or '2026-10-05 13:30'")
        ] = None,
        kind: Annotated[str, Field(description="all | file | dir")] = "all",
        limit: int = 500,
    ) -> dict:
        """List a directory (optionally recursive to `depth`, filtered by glob `pattern`), with sizes
        and modification times."""
        return await asyncio.to_thread(
            _fs, fs.fs_list, path, depth, pattern, show_hidden, limit, sort, newer_than, kind
        )

    @mcp.tool
    async def fs_find(
        name: Annotated[
            str, Field(description="Glob (*.py, report-*.xlsx) or, without wildcards, text the name contains")
        ],
        path: str = ".",
        max_depth: int | None = None,
        kind: Annotated[str, Field(description="all | file | dir")] = "all",
        newer_than: Annotated[
            str | None, Field(description="Only entries changed since: '2h', '3d' or '2026-10-05 13:30'")
        ] = None,
        max_results: int = 200,
    ) -> dict:
        """Find files and folders by name below `path` (case-insensitive). Answers within ~35 s,
        with what it found so far if the tree is huge (then narrow path or max_depth)."""
        return await asyncio.to_thread(_fs, fs.fs_find, name, path, max_depth, kind, newer_than, max_results)

    @mcp.tool
    async def fs_search(
        pattern: Annotated[str, Field(description="Regex (or text with literal=true)")],
        path: str = ".",
        glob: str | None = None,
        ignore_case: bool = False,
        literal: bool = False,
        max_results: int = 200,
        context: Annotated[int, Field(ge=0, le=20, description="Lines of context around each match")] = 0,
        files_only: Annotated[bool, Field(description="Only list the files that match")] = False,
        encoding: Annotated[
            str | None, Field(description="Force the files' encoding, e.g. gbk (default: auto)")
        ] = None,
    ) -> dict:
        """Search file contents (ripgrep when available); returns path:line:text. Answers within
        ~35 s, with the matches found so far on very large trees."""
        return await asyncio.to_thread(
            _fs,
            fs.fs_search,
            pattern,
            path,
            glob,
            ignore_case,
            literal,
            max_results,
            context,
            files_only,
            encoding,
        )

    @mcp.tool
    async def fs_stat(
        path: str,
        hash: Annotated[str | None, Field(description="Also return the file's sha256 | md5 | sha1")] = None,
    ) -> dict:
        """Existence, type, size and modification time of a path (and optionally its hash)."""
        return await asyncio.to_thread(_fs, fs.fs_stat, path, hash)

    @mcp.tool
    async def fs_op(
        action: Annotated[str, Field(description="copy | move | delete | mkdir | clean_scratch")],
        path: str,
        to: Annotated[str | None, Field(description="For copy/move: destination file or folder")] = None,
        overwrite: bool = False,
        recursive: Annotated[bool, Field(description="For delete: also a folder that is not empty")] = False,
        permanent: Annotated[
            bool, Field(description="For delete: skip the Recycle Bin (default: it goes there)")
        ] = False,
    ) -> dict:
        """Copy, move, delete or create files and folders without a shell. Deleting moves to the
        Recycle Bin unless permanent=true; drive roots, the home folder and Windows are refused.
        clean_scratch asks the owner to recycle old scratch folders; path is ignored for it."""
        if action == "clean_scratch":
            from . import scratch_cleanup

            return await asyncio.to_thread(scratch_cleanup.ask_and_clean, force=True)
        return await asyncio.to_thread(_fs, fs.fs_op, action, path, to, overwrite, recursive, permanent)

    @mcp.tool
    async def fs_apply_patch(
        root: Annotated[
            str, Field(description="Folder the patch paths are relative to (the repo/work tree)")
        ],
        patch: Annotated[str | None, Field(description="Unified diff text (diff -u or git diff)")] = None,
        patch_file: Annotated[
            str | None,
            Field(description="Or: a .diff/.patch file on this machine (e.g. sent with fs_upload_url)"),
        ] = None,
        strip: Annotated[
            int | None, Field(ge=0, le=5, description="Path components to strip (-p); default: worked out")
        ] = None,
        dry_run: Annotated[bool, Field(description="Only check that every hunk fits; write nothing")] = False,
        partial: Annotated[
            bool,
            Field(description="Write the files that apply even if others fail (default: all or nothing)"),
        ] = False,
    ) -> dict:
        """Apply a unified diff to files here, without git or patch. Keeps each file's encoding and
        CRLF/LF, finds hunks that moved, works out -p, creates/deletes/renames files, and writes
        nothing unless every hunk fits. The answer lists each file and hunk (line, offset, or why not)."""
        return await asyncio.to_thread(_fs, patching.apply, patch, root, patch_file, strip, dry_run, partial)

    @mcp.tool
    def history(
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        tool: Annotated[str | None, Field(description="Only calls of this tool, e.g. run")] = None,
    ) -> dict:
        """The most recent tool calls this machine handled (newest first): status, summary, exit code
        and run id. After a connection error, check here whether your call ran before resending it.
        Other clients may use this machine too: `client` names each call's client and, where the
        client keeps an MCP session, this_session=true marks your own (a reconnect may start a new
        one). A tool reached through call() is listed under its own name, with via="call"."""
        session, _ = history_mod.caller(ctx)
        calls = recent.list(limit, tool, session)
        out = {"calls": calls, "winhand": __version__}
        if len(calls) < limit:
            before = history_mod.earlier(config_home() / "activity", recent.started, limit - len(calls), tool)
            if before:
                calls += before
                out["restarted"] = (
                    f"winhand started at {history_mod.stamp(recent.started)}; the calls marked "
                    "before_restart ran before that and their run ids are gone: check what they did "
                    "before sending one again"
                )
        if transfer.recent:
            out["transfers"] = list(transfer.recent)[::-1][:10]
        return out

    tools_desktop.register(mcp)

    mcp.sessions = sessions  # type: ignore[attr-defined]  # for tests and the relay client
    return mcp
