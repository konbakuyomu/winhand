"""Real-machine Windows scenarios: shells, code pages, quoting, wrappers, prompts,
interrupts, REPLs, debuggers, serial ports, awkward paths and process trees.

Runs only on Windows; each scenario skips itself when the tool it needs is absent,
so the same file is useful on a bare CI runner and on a fully equipped dev box.
Set WINHAND_COM_PAIR=COM1,COM2 to exercise a virtual serial port pair.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import warnings
from pathlib import Path

import pytest
from conftest import wait_until_exited

from winhand import fs, proc
from winhand.config import Config
from winhand.server import build_server
from winhand.session import SessionSpec, wait_for

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="Windows-only scenarios"),
]


@pytest.fixture(autouse=True)
def _approval_off():
    """The desktop scenarios operate test windows with nobody there to answer the approval dialog;
    the approval scenarios at the end turn it back on (and test_approvals.py covers the rest)."""
    from winhand import approvals

    approvals.set_enabled(False)
    yield
    approvals.forget_session()


def need(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        pytest.skip(f"{tool} not installed")
    return path


async def settle(manager, s, timeout=30, **kw):
    kw.setdefault("states", ["awaiting_input", "needs_user", "exited"])
    return await wait_for(manager, [s.id], quiet_after_output=True, timeout_s=timeout, since={s.id: 0}, **kw)


async def send(manager, s, text, timeout=30, **kw):
    since = s.read_cursor
    s.send(text, submit=True)
    kw.setdefault("states", ["awaiting_input", "needs_user", "exited"])
    return await wait_for(manager, [s.id], timeout_s=timeout, since={s.id: since}, **kw)


@pytest.fixture
def weird_dir(tmp_path):
    d = tmp_path / "中文 目录 [test] (x86)"
    d.mkdir()
    return d


# ------------------------------------------------------------------ shells


@pytest.mark.parametrize("shell", ["pwsh", "powershell", "cmd"])
async def test_shell_prompt_unicode_and_cwd(manager, weird_dir, shell):
    exe = need(shell)
    from winhand import winenv

    if shell == "cmd":
        argv = [exe, "/K", "chcp 65001>nul"]
    else:
        argv = winenv.powershell_interactive(exe, str(weird_dir), load_profile=False)
    s = manager.create(SessionSpec(transport="pty", argv=argv, cwd=str(weird_dir)))
    r = await settle(manager, s)
    assert r["sessions"][s.id]["state"] == "awaiting_input", r["sessions"][s.id]
    echo = "echo 你好-世界 ✓" if shell == "cmd" else "Write-Output '你好-世界 ✓'"
    r = await send(manager, s, echo)
    snap = r["sessions"][s.id]
    assert "你好-世界" in snap["output"] and snap["state"] == "awaiting_input", snap
    r = await send(manager, s, "cd" if shell == "cmd" else "(Get-Location).Path")
    assert "中文 目录 [test] (x86)" in r["sessions"][s.id]["output"]


async def test_default_shell_survives_user_profile(manager):
    """The real default shell loads the user's profile (oh-my-posh etc.) yet ends on a plain prompt."""
    s = manager.create(SessionSpec(transport="pty"))
    r = await settle(manager, s, timeout=45)
    snap = r["sessions"][s.id]
    assert snap["state"] == "awaiting_input" and snap.get("kind") == "prompt", snap


async def test_git_bash(manager):
    git = need("git")
    bash = Path(git).resolve().parents[1] / "bin" / "bash.exe"
    if not bash.exists():
        bash = Path(git).resolve().parents[1] / "usr" / "bin" / "bash.exe"
    if not bash.exists():
        pytest.skip("git bash not found next to git")
    s = manager.create(
        SessionSpec(
            transport="pty",
            argv=[str(bash), "--noprofile", "--norc", "-i"],
            env={"PS1": "gb$ "},
            prompts=[r"^gb\$ ?$"],
        )
    )
    r = await settle(manager, s)
    assert r["sessions"][s.id]["state"] == "awaiting_input", r["sessions"][s.id]
    r = await send(manager, s, "echo $((6*7)) 中文")
    assert "42 中文" in r["sessions"][s.id]["output"]


# ---------------------------------------------------------- code pages


async def test_gbk_program_output_through_pipe(manager):
    code = "import sys; sys.stdout.buffer.write('编码测试 GBK\\n'.encode('gbk')); sys.stdout.flush()"
    s = manager.create(SessionSpec(transport="pipe", argv=[sys.executable, "-c", code], encoding="gbk"))
    r = await wait_for(manager, [s.id], patterns=["编码测试 GBK"], timeout_s=15, since={s.id: 0})
    assert r["hit"]["condition"] in ("pattern", "exited") and "编码测试 GBK" in r["sessions"][s.id]["output"]


def test_run_decodes_legacy_codepage_output():
    """Programs that ignore UTF-8 print in the machine's ANSI code page (cp936 on Chinese
    Windows, cp1252 on English ones); `run` must still return readable text."""
    import locale

    enc = locale.getpreferredencoding(False)
    text = next(t for t in ("旧代码页输出", "Ünïcödé façade", "legacy") if _encodable(t, enc))
    code = f"import sys; sys.stdout.buffer.write({text!r}.encode({enc!r}))"
    res = proc.run(sys.executable, ["-c", code])
    assert res["stdout"] == text, (enc, res)


def _encodable(text: str, enc: str) -> bool:
    try:
        text.encode(enc)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


# --------------------------------------------------- quoting & wrappers


def test_run_args_with_quotes_spaces_and_cjk(weird_dir):
    tricky = ['a "quoted" arg', "with space", "中文参数", r"C:\path\ending\\", "&|<>^%"]
    res = proc.run(
        sys.executable,
        ["-c", "import sys, json; print(json.dumps(sys.argv[1:], ensure_ascii=False))", *tricky],
        cwd=str(weird_dir),
    )

    assert json.loads(res["stdout"]) == tricky, res


def test_cmd_and_bat_wrappers(weird_dir):
    bat = weird_dir / "hello wrapper.cmd"
    bat.write_text("@echo off\r\necho wrapper-ok %1\r\n", encoding="ascii")
    res = proc.run(str(bat), ["arg1"])
    assert "wrapper-ok arg1" in res["stdout"], res
    npm = shutil.which("npm")
    if npm:
        # resolved to npm.cmd via PATHEXT; its first start on a fresh CI runner has taken over 45 s
        res = proc.run("npm", ["--version"], timeout_s=180, reply_within_s=180)
        assert res.get("exit_code") == 0 and res["stdout"].strip()[:1].isdigit(), res


def test_shell_command_line_with_pipes_and_cjk():
    res = proc.run("Write-Output '甲','乙','丙' | Sort-Object -Descending | Select-Object -First 1")
    assert res["stdout"].strip() in ("丙", "乙", "甲") and res["exit_code"] == 0, res


def test_nested_powershell_command_line_keeps_its_variables():
    need("powershell")
    res = proc.run('powershell -NoProfile -Command "$p = \'a b\'; Write-Output \\"[$p]\\""')
    assert res["exit_code"] == 0 and "[a b]" in res["stdout"], res
    assert res.get("notes"), res


def test_powershell_with_args_prints_utf8():
    need("powershell")
    res = proc.run("powershell", ["-NoProfile", "-Command", "Write-Output '中文 😀 done'"])
    assert "中文 😀 done" in res["stdout"], res


def test_scripts_in_every_windows_shell():
    res = proc.run(script="$x = \"a $(1+1)\"\nWrite-Output $x\nWrite-Output '中文 😀'", shell="powershell")
    assert "a 2" in res["stdout"] and "中文 😀" in res["stdout"], res
    res = proc.run(script="@echo off\necho 中文 %~nx0", shell="cmd")
    assert "中文 run-" in res["stdout"], res
    if shutil.which("pwsh"):
        res = proc.run(script="Get-Item -LiteralPath . | ForEach-Object { $_.GetType().Name }")
        assert res["stdout"].strip() == "DirectoryInfo", res


def test_batch_file_refuses_multiline_arguments(weird_dir):
    bat = weird_dir / "shim.cmd"
    bat.write_text("@echo off\r\necho %*\r\n", encoding="ascii")
    assert "line breaks" in proc.run(str(bat), ["one\ntwo"])["error"]


def test_delete_goes_to_the_recycle_bin(weird_dir):
    target = weird_dir / "回收站测试.txt"
    target.write_text("x", encoding="utf-8")
    out = fs.fs_op("delete", str(target))
    assert out["recycled"] and not target.exists(), out


def test_atomic_write_keeps_crlf_and_replaces_in_place(weird_dir):
    p = weird_dir / "keep.ini"
    p.write_bytes(b"a=1\r\n")
    fs.fs_edit(str(p), "a=1", "a=2")
    assert p.read_bytes() == b"a=2\r\n"
    assert sorted(x.name for x in weird_dir.iterdir()) == ["keep.ini"]


def test_secret_file_is_readable_only_by_this_user(weird_dir):
    from winhand import secret_store

    out = secret_store.save_to_file(str(weird_dir / "token.env"), "s3cret-value", key="TOKEN")
    assert out["saved"]
    # icacls prints in the console code page (cp936 on Chinese Windows), not UTF-8
    acl = proc._decode(subprocess.run(["icacls", str(weird_dir / "token.env")], capture_output=True).stdout)
    assert "(I)" not in acl and os.environ["USERNAME"].lower() in acl.lower(), acl


def test_secret_goes_into_the_credential_manager():
    import ctypes
    import uuid

    from winhand import secret_store

    target = f"winhand-test-{uuid.uuid4().hex[:8]}"
    out = secret_store.save_to_credential_manager(target, "value-123")
    assert out == {"saved": True, "credential": target, "chars": 9}
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    assert advapi32.CredDeleteW(ctypes.c_wchar_p(target), 1, 0), ctypes.get_last_error()


# ------------------------------------------------------------ prompts


async def test_powershell_confirm_readhost_and_secure_prompt(manager):
    exe = need("pwsh")
    s = manager.create(SessionSpec(transport="pty", argv=[exe, "-NoLogo", "-NoProfile"]))
    await settle(manager, s)
    r = await send(manager, s, "$a = Read-Host 'Enter name'; \"hi $a\"")
    assert r["sessions"][s.id]["state"] == "awaiting_input", r["sessions"][s.id]
    r = await send(manager, s, "小明")
    assert "hi 小明" in r["sessions"][s.id]["output"]
    r = await send(manager, s, "$p = Read-Host 'Password' -AsSecureString; 'len=' + $p.Length")
    assert r["sessions"][s.id]["state"] == "needs_user", r["sessions"][s.id]
    r = await send(manager, s, "s3cret")
    assert "len=6" in r["sessions"][s.id]["output"]
    r = await send(manager, s, "Remove-Item C:\\definitely\\missing -Confirm")
    assert r["sessions"][s.id]["state"] in ("awaiting_input", "idle"), r["sessions"][s.id]


async def test_cmd_choice_yes_no(manager):
    exe = need("cmd")
    s = manager.create(SessionSpec(transport="pty", argv=[exe, "/K", "chcp 65001>nul"]))
    await settle(manager, s)
    # cmd expands %errorlevel% when it parses a line, so ask for it in a separate command
    r = await send(manager, s, 'choice /M "Continue"')
    snap = r["sessions"][s.id]
    assert snap["state"] == "awaiting_input" and snap.get("kind") in ("confirm", "prompt_guess"), snap
    s.send(keys=["y"])
    await wait_for(manager, [s.id], states=["awaiting_input"], timeout_s=15)
    r = await send(manager, s, "echo errorlevel=%errorlevel%")
    assert "errorlevel=1" in r["sessions"][s.id]["output"], r["sessions"][s.id]


# ------------------------------------------------- interrupt & output


async def test_ctrl_c_stops_long_command_in_pty(manager):
    exe = need("pwsh")
    s = manager.create(SessionSpec(transport="pty", argv=[exe, "-NoLogo", "-NoProfile"]))
    await settle(manager, s)
    s.send("1..100000 | ForEach-Object { Start-Sleep -Milliseconds 200; $_ }", submit=True)
    await wait_for(manager, [s.id], patterns=[r"^3$"], timeout_s=20)
    s.send(keys=["Ctrl+C"])
    r = await wait_for(manager, [s.id], states=["awaiting_input"], timeout_s=20)
    assert r["sessions"][s.id]["state"] == "awaiting_input", r["sessions"][s.id]


async def test_flood_of_output_is_complete(manager):
    s = manager.create(
        SessionSpec(
            transport="pty",
            argv=[sys.executable, "-u", "-c", "for i in range(20000): print(f'line {i} 中文')"],
        )
    )
    r = await wait_until_exited(manager, s)
    assert r["hit"]["condition"] == "exited"
    text = s.read(since=0, limit=10_000_000)["output"]
    assert "line 0 中文" in text and "line 19999 中文" in text


# ---------------------------------------------------------------- REPLs


async def test_node_repl(manager):
    need("node")
    s = manager.create(SessionSpec(transport="pty", argv=["node"], prompts=[r"^> ?$"]))
    await settle(manager, s)
    r = await send(manager, s, "[1,2,3].map(x => x * 14).join('+') + ' 完成'")
    assert "14+28+42 完成" in r["sessions"][s.id]["output"]
    r = await send(manager, s, ".exit")
    assert r["sessions"][s.id]["state"] == "exited"


async def test_python_repl_multiline_block(manager):
    s = manager.create(SessionSpec(transport="pty", argv=[sys.executable, "-q"]))
    await settle(manager, s)
    for line in ["def f(x):", "    return x * 2", ""]:
        r = await send(manager, s, line)
    r = await send(manager, s, "f(21)")
    assert "42" in r["sessions"][s.id]["output"]


# ---------------------------------------------------------- embedded


async def test_real_gdb_prompt_and_pagination(manager):
    need("arm-none-eabi-gdb")
    from winhand import profiles

    spec, extras = profiles.build_spec(profiles.get_profile("gdb"))
    s = manager.create(spec)
    r = await settle(manager, s, timeout=60)
    assert r["sessions"][s.id]["state"] == "awaiting_input", r["sessions"][s.id]
    for cmd in extras["init"]:
        await send(manager, s, cmd)
    r = await send(manager, s, "show version")
    assert "GNU gdb" in r["sessions"][s.id]["output"]
    r = await send(manager, s, "target extended-remote localhost:1")  # nothing listens there
    snap = r["sessions"][s.id]
    # the reason is localized (e.g. 由于目标计算机积极拒绝) so only check the command was answered
    assert snap["state"] == "awaiting_input" and "localhost:1" in snap["output"], snap
    s.stop()


async def test_pyocd_without_probe_reports_and_exits(manager):
    need("pyocd")
    s = manager.create(SessionSpec(transport="pty", argv=["pyocd", "list", "--probes"]))
    r = await wait_for(manager, [s.id], states=["exited"], timeout_s=90, since={s.id: 0})
    assert r["hit"]["condition"] == "exited", r["sessions"][s.id]


async def test_serial_pair(manager):
    pair = os.environ.get("WINHAND_COM_PAIR")
    if not pair:
        pytest.skip("set WINHAND_COM_PAIR=COM1,COM2")
    a_port, b_port = pair.split(",")
    a = manager.create(SessionSpec(transport="serial", port=a_port, prompts=[r"^msh />?$"], line_ending="\r"))
    b = manager.create(SessionSpec(transport="serial", port=b_port))
    b.send("\r\n \\ | /\r\n- RT -     Thread Operating System\r\nmsh />")
    r = await wait_for(manager, [a.id], timeout_s=10)
    assert r["sessions"][a.id]["state"] == "awaiting_input", r["sessions"][a.id]
    a.send("ps", submit=True)
    r = await wait_for(manager, [b.id], patterns=[r"ps\r?$"], timeout_s=10)
    assert r["hit"]["condition"] == "pattern"


# ---------------------------------------------------------------- files


def test_long_path_and_bracket_names(tmp_path):
    deep = tmp_path
    for i in range(12):
        deep = deep / f"很长的目录名称_{i:02d}_[segment]"
    target = deep / "文件 [1].txt"
    assert len(str(target)) > 300
    fs.fs_write(str(target), "第一行\r\n第二行\r\n")
    out = fs.fs_read(str(target))
    assert "第二行" in out["content"] and out["newline"] == "crlf"
    fs.fs_edit(str(target), "第二行", "改过的第二行")
    assert "改过的第二行" in fs.fs_read(str(target))["content"]
    assert fs.fs_search("改过", str(tmp_path))["count"] == 1


def test_bom_file_roundtrip(tmp_path):
    p = tmp_path / "bom.ini"
    p.write_bytes(b"\xef\xbb\xbf" + "[section]\r\nkey=值\r\n".encode())
    fs.fs_edit(str(p), "key=值", "key=新值")
    assert p.read_bytes() == b"\xef\xbb\xbf" + "[section]\r\nkey=新值\r\n".encode()


# ------------------------------------------------------------ processes


def test_proc_kill_takes_down_nested_tree(tmp_path):
    script = tmp_path / "tree.py"
    script.write_text(
        textwrap.dedent("""
        import subprocess, sys, time
        depth = int(sys.argv[1])
        if depth:
            subprocess.Popen([sys.executable, __file__, str(depth - 1)])
        time.sleep(120)
    """)
    )
    root = subprocess.Popen([sys.executable, str(script), "3"])
    import psutil

    for _ in range(100):
        if len(psutil.Process(root.pid).children(recursive=True)) >= 3:
            break
        time.sleep(0.1)
    kids = [c.pid for c in psutil.Process(root.pid).children(recursive=True)]
    assert len(kids) >= 3
    proc.proc_kill(root.pid, tree=True, force=True)
    time.sleep(1)
    assert not any(psutil.pid_exists(pid) for pid in [root.pid, *kids])


def test_run_timeout_kills_grandchildren(tmp_path):
    script = tmp_path / "spawn.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print(p.pid, flush=True)\ntime.sleep(120)\n"
    )
    res = proc.run(sys.executable, [str(script)], timeout_s=3)
    import psutil

    grandchild = int(res["stdout"].split()[0])
    time.sleep(1)
    assert res["timed_out"] and not psutil.pid_exists(grandchild)


def test_user_default_environment_restores_standard_variables():
    from winhand import winenv

    defaults = winenv.user_default_environment()
    names = {name.upper() for name in defaults}
    assert {"PROGRAMFILES(X86)", "PROGRAMDATA", "USERPROFILE", "PATH"} <= names


# ---------------------------------------------------------------- desktop

_FORM = r"""
Add-Type -AssemblyName System.Windows.Forms
$f = New-Object Windows.Forms.Form -Property @{ Text = 'winhand-ui-test'; Width = 420; Height = 220; TopMost = $true }
$box = New-Object Windows.Forms.TextBox -Property @{ Name = 'NameBox'; Left = 20; Top = 20; Width = 360 }
$btn = New-Object Windows.Forms.Button -Property @{ Name = 'Go'; Text = 'Press me'; Left = 20; Top = 70; Width = 160; Height = 50 }
$chk = New-Object Windows.Forms.CheckBox -Property @{ Text = 'Remember me'; Left = 200; Top = 80; Width = 180 }
$pwd = New-Object Windows.Forms.TextBox -Property @{ Left = 20; Top = 130; Width = 200; UseSystemPasswordChar = $true; Text = 'hunter2' }
$btn.Add_Click({ $f.Text = 'winhand-ui-test pressed: ' + $box.Text + ' / ' + $chk.Checked })
$f.Controls.AddRange(@($box, $btn, $chk, $pwd))
[void]$f.ShowDialog()
"""


@pytest.fixture
def test_form(tmp_path):
    script = tmp_path / "form.ps1"
    script.write_text(_FORM, encoding="utf-8-sig")
    proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)])
    from winhand import desktop

    try:
        for _ in range(240):  # PowerShell loading WinForms on a fresh CI runner has taken over 15 s
            try:
                window = desktop.find_window("winhand-ui-test")
                break
            except desktop.DesktopError:
                time.sleep(0.25)
        else:
            pytest.fail("test form did not appear")
        yield window
    finally:
        proc.kill()
        proc.wait(timeout=10)


async def test_ui_automation_fills_and_presses_controls(test_form):
    from fastmcp import Client

    from winhand import desktop

    async with Client(build_server(Config())) as client:
        found = (
            await client.call_tool("ui", {"window": "winhand-ui-test", "filter": "Press"})
        ).structured_content
        assert any(e["name"] == "Press me" and e["type"] == "Button" for e in found["elements"])
        # two Edits (a text box and a password box): which one is the caller's to say
        unsure = (
            await client.call_tool(
                "ui",
                {"window": "winhand-ui-test", "action": "set_value", "control_type": "Edit", "value": "x"},
            )
        ).structured_content
        assert "nothing was done" in unsure["error"] and len(unsure["matches"]) == 2, unsure
        changed = (
            await client.call_tool(
                "ui",
                {
                    "window": "winhand-ui-test",
                    "action": "set_value",
                    "control_type": "Edit",
                    "index": 0,
                    "value": "你好 UIA",
                },
            )
        ).structured_content
        assert changed["verified"] is True and changed["element"]["value"] == "你好 UIA", changed
        toggled = (
            await client.call_tool(
                "ui",
                {
                    "window": "winhand-ui-test",
                    "action": "toggle",
                    "name": "Remember me",
                },
            )
        ).structured_content
        assert toggled["verified"] is True and toggled["element"]["toggle"] == "On", toggled
        await client.call_tool("ui", {"window": "winhand-ui-test", "action": "invoke", "name": "Press me"})
        time.sleep(0.5)
        assert desktop.find_window(test_form["hwnd"])["title"] == "winhand-ui-test pressed: 你好 UIA / True"
        found = (await client.call_tool("ui", {"window": "winhand-ui-test"})).structured_content
    edits = [e for e in found["elements"] if e["type"] == "Edit"]
    assert "hunter2" not in json.dumps(found) and {e.get("value") for e in edits} >= {"你好 UIA"}, edits
    assert next(e for e in found["elements"] if e["name"] == "Remember me")["toggle"] == "On"


def test_background_controls_keep_notepad_foreground(test_form):
    from winhand import desktop
    from winhand.tools_desktop import _ui_act

    before = desktop.top_level_handles()
    notepad = subprocess.Popen(["notepad.exe"])
    notepad_hwnd = None
    try:
        for _ in range(240):
            found = [
                w
                for w in desktop.windows()
                if w["process"].lower() == "notepad.exe" and w["hwnd"] not in before
            ]
            if found:
                notepad_hwnd = found[0]["hwnd"]
                break
            time.sleep(0.25)
        else:
            pytest.fail("notepad did not appear")
        assert desktop._force_foreground(notepad_hwnd)
        assert desktop.user32.GetForegroundWindow() == notepad_hwnd
        for action, arguments in (
            ("set_value", {"automation_id": "NameBox", "value": "background"}),
            ("invoke", {"name": "Press me"}),
        ):
            done = _ui_act(test_form, action, **arguments)
            assert done["done"] == ("value set" if action == "set_value" else "invoked"), done
            assert desktop.user32.GetForegroundWindow() == notepad_hwnd
            style = desktop.user32.GetWindowLongPtrW(test_form["hwnd"], desktop.GWL_EXSTYLE)
            assert not style & desktop.WS_EX_NOACTIVATE
            assert desktop.user32.IsWindowEnabled(test_form["hwnd"])
        assert desktop.find_window(test_form["hwnd"])["title"].startswith(
            "winhand-ui-test pressed: background"
        )
    finally:
        if notepad_hwnd is not None:
            desktop.user32.PostMessageW(notepad_hwnd, 0x0010, 0, 0)
        notepad.wait(timeout=10)


_TWIN_FORMS = r"""
Add-Type -AssemblyName System.Windows.Forms
$a = New-Object Windows.Forms.Form -Property @{ Text = 'winhand-twin-front'; StartPosition = 'Manual'; Left = 40; Top = 40; Width = 360; Height = 200 }
$a.Controls.Add((New-Object Windows.Forms.TextBox -Property @{ Left = 20; Top = 20; Width = 300 }))
$b = New-Object Windows.Forms.Form -Property @{ Text = 'winhand-twin-behind'; StartPosition = 'Manual'; Left = 460; Top = 40; Width = 420; Height = 220 }
$box = New-Object Windows.Forms.TextBox -Property @{ Name = 'NameBox'; Left = 20; Top = 20; Width = 360 }
$btn = New-Object Windows.Forms.Button -Property @{ Name = 'Go'; Text = 'Press me'; Left = 20; Top = 70; Width = 160; Height = 50 }
$chk = New-Object Windows.Forms.CheckBox -Property @{ Text = 'Remember me'; Left = 200; Top = 80; Width = 180 }
$btn.Add_Click({ $b.Text = 'winhand-twin-behind pressed: ' + $box.Text + ' / ' + $chk.Checked })
$b.Controls.AddRange(@($box, $btn, $chk))
$b.Show()
[Windows.Forms.Application]::Run($a)
"""


@pytest.fixture
def twin_forms(tmp_path):
    """Two unrelated windows of one program, on one thread: neither owns the other, neither is topmost."""
    script = tmp_path / "twins.ps1"
    script.write_text(_TWIN_FORMS, encoding="utf-8-sig")
    proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)])
    from winhand import desktop

    try:
        for _ in range(240):  # PowerShell loading WinForms on a fresh CI runner has taken over 15 s
            try:
                forms = (
                    desktop.find_window("winhand-twin-front"),
                    desktop.find_window("winhand-twin-behind"),
                )
                break
            except desktop.DesktopError:
                time.sleep(0.25)
        else:
            pytest.fail("the twin test forms did not appear")
        yield forms
    finally:
        proc.kill()
        proc.wait(timeout=10)


@pytest.fixture
def notepad_front():
    """Notepad in front, as the window the person works in; its handle."""
    from winhand import desktop

    before = desktop.top_level_handles()
    notepad = subprocess.Popen(["notepad.exe"])
    hwnd = None
    try:
        for _ in range(240):
            found = [
                w
                for w in desktop.windows()
                if w["process"].lower() == "notepad.exe" and w["hwnd"] not in before
            ]
            if found:
                hwnd = found[0]["hwnd"]
                break
            time.sleep(0.25)
        else:
            pytest.fail("notepad did not appear")
        assert desktop._force_foreground(hwnd)
        yield hwnd
    finally:
        if hwnd is not None:
            desktop.user32.PostMessageW(hwnd, 0x0010, 0, 0)
        notepad.wait(timeout=10)


def _z_order() -> list[int]:
    """Top-level windows from the top down."""
    from ctypes import wintypes

    from winhand import desktop

    desktop.user32.GetTopWindow.restype = wintypes.HWND
    desktop.user32.GetTopWindow.argtypes = [wintypes.HWND]
    out, hwnd = [], desktop.user32.GetTopWindow(None)
    while hwnd:
        out.append(hwnd)
        hwnd = desktop.user32.GetWindow(wintypes.HWND(hwnd), 2)  # GW_HWNDNEXT
    return out


def test_window_focus_brings_a_window_forward_and_says_so(twin_forms, notepad_front):
    """Epic 004 ticket 4: the key that unlocks the foreground is no longer Alt, and focus no longer
    answers 'Windows refused' for a window that did come forward (a handle object was compared with
    a number)."""
    from winhand import desktop

    _, behind = twin_forms
    for hwnd in (behind["hwnd"], notepad_front, behind["hwnd"]):
        desktop.window_action(hwnd, "focus")  # raises when the window is not in front afterwards
        assert desktop.user32.GetForegroundWindow() == hwnd


def test_another_window_of_the_program_in_front_is_background(twin_forms):
    """Epic 004 ticket 4: the person in one window of a program, the AI on another window of it
    (same process, same thread): a background action, and the foreground stays where it is."""
    from winhand import desktop
    from winhand.tools_desktop import _ui_act

    front, behind = twin_forms
    assert front["pid"] == behind["pid"]
    assert desktop._force_foreground(front["hwnd"])
    assert desktop.user32.GetForegroundWindow() == front["hwnd"]
    assert desktop.background_ok(behind) and not desktop.background_ok(front)
    for action, arguments in (
        ("set_value", {"automation_id": "NameBox", "value": "twin"}),
        ("toggle", {"name": "Remember me"}),
        ("invoke", {"name": "Press me"}),
    ):
        done = _ui_act(behind, action, **arguments)
        assert done["done"] and "clicked at" not in done["done"], done
        assert desktop.user32.GetForegroundWindow() == front["hwnd"], f"{action} took the foreground"
        style = desktop.user32.GetWindowLongPtrW(behind["hwnd"], desktop.GWL_EXSTYLE)
        assert not style & desktop.WS_EX_NOACTIVATE and desktop.user32.IsWindowEnabled(behind["hwnd"])
    assert desktop.find_window(behind["hwnd"])["title"] == "winhand-twin-behind pressed: twin / True"


def test_moving_and_minimizing_a_window_behind_waits_for_nobody(twin_forms, notepad_front, monkeypatch):
    """Epic 004 ticket 4: while the person types in Notepad, an ordinary window behind it is moved
    and minimized at once; Notepad stays in front and on top. restore still gives way, within 2 s."""
    from winhand import desktop, presence

    _, behind = twin_forms
    hwnd = behind["hwnd"]
    monkeypatch.setattr(presence, "owner_input_ago", lambda idle_s=presence.IDLE_S: 0.1)  # typing now
    began = time.monotonic()
    desktop.window_action(hwnd, "move", left=300, top=200, width=500, height=300)
    assert time.monotonic() - began < presence.WAIT_S  # it did not wait for the person
    moved = desktop.find_window(hwnd)
    for key, wanted in (("left", 300), ("top", 200), ("width", 500), ("height", 300)):
        assert abs(moved[key] - wanted) <= 20, moved  # the visible frame is a few pixels inside
    order = _z_order()
    assert desktop.user32.GetForegroundWindow() == notepad_front
    assert order.index(notepad_front) < order.index(hwnd)  # not over the person's window
    desktop.window_action(hwnd, "minimize")
    assert desktop.user32.IsIconic(hwnd) and desktop.user32.GetForegroundWindow() == notepad_front
    began = time.monotonic()
    with pytest.raises(desktop.OwnerBusy, match="^owner_active: "):
        desktop.window_action(hwnd, "restore")
    assert time.monotonic() - began < presence.WAIT_S + 1.5 and desktop.user32.IsIconic(hwnd)


_OPENER_FORM = r"""
Add-Type -AssemblyName System.Windows.Forms
$f = New-Object Windows.Forms.Form -Property @{ Text = 'winhand-opener-test'; Width = 360; Height = 200 }
$open = New-Object Windows.Forms.Button -Property @{ Text = 'Open other'; Left = 20; Top = 20; Width = 160; Height = 40 }
$ask = New-Object Windows.Forms.Button -Property @{ Text = 'Ask'; Left = 20; Top = 80; Width = 160; Height = 40 }
$open.Add_Click({ (New-Object Windows.Forms.Form -Property @{ Text = 'winhand-marker-7f3a'; Width = 300; Height = 150 }).Show() })
$ask.Add_Click({ [void][Windows.Forms.MessageBox]::Show($f, 'Sure?', 'winhand-confirm') })
$f.Controls.AddRange(@($open, $ask))
[void]$f.ShowDialog()
"""


@pytest.fixture
def opener_form(tmp_path):
    script = tmp_path / "opener.ps1"
    script.write_text(_OPENER_FORM, encoding="utf-8-sig")
    proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)])
    from winhand import desktop

    try:
        for _ in range(240):  # PowerShell loading WinForms on a fresh CI runner has taken over 15 s
            try:
                window = desktop.find_window("winhand-opener-test")
                break
            except desktop.DesktopError:
                time.sleep(0.25)
        else:
            pytest.fail("opener test form did not appear")
        yield window
    finally:
        proc.kill()
        proc.wait(timeout=10)


async def test_a_window_the_target_does_not_own_stays_out_of_the_reply(opener_form):
    """Epic 004 ticket 3: a second, unowned window (here of the same program, as a person's own
    second window would be) is counted, not named, stops the steps and is not their picture; the
    form's own dialog is named."""
    from fastmcp import Client

    from winhand import desktop

    steps = [{"action": "invoke", "name": "Open other"}, {"action": "invoke", "name": "Ask"}]
    async with Client(build_server(Config())) as client:
        out = (
            await client.call_tool("ui", {"window": "winhand-opener-test", "steps": steps})
        ).structured_content
        assert desktop.find_window("winhand-marker-7f3a")  # it did open
        assert out["stopped"].startswith("UNEXPECTED_DIALOG: during step 1"), out
        assert [s["step"] for s in out["steps"]] == [1] and out["steps"][0]["other_windows"] == 1, out
        assert out["screenshot"]["window"]["hwnd"] == opener_form["hwnd"], out
        assert "winhand-marker" not in json.dumps(out, ensure_ascii=False)
        asked = (
            await client.call_tool("ui", {"window": "winhand-opener-test", "action": "invoke", "name": "Ask"})
        ).structured_content
    assert [w["title"] for w in asked.get("new_windows", [])] == ["winhand-confirm"], asked
    assert "other_windows" not in asked and "winhand-marker" not in json.dumps(asked, ensure_ascii=False)


async def test_real_mouse_click_lands_where_the_screenshot_shows(test_form):
    from winhand import desktop

    try:
        desktop.window_action(test_form["hwnd"], "focus")
    except desktop.DesktopError:
        pass  # the form is topmost: visible and clickable either way
    data, fmt, facts = desktop.screenshot(window=test_form["hwnd"])
    assert facts["width"] > 100 and fmt in ("png", "jpeg")
    # the button sits at client (20..180, 70..120); click its middle in screenshot pixels
    # (client area starts below the title bar, so aim a little low)
    button = next(e for e in _uia_elements(test_form) if e["name"] == "Press me")
    left, top, width, height = button["rect"]
    x = (left + width / 2 - facts["screen_left"]) * facts["scale"]
    y = (top + height / 2 - facts["screen_top"]) * facts["scale"]
    desktop.input_action("click", x, y)
    time.sleep(0.5)
    assert desktop.find_window(test_form["hwnd"])["title"].startswith("winhand-ui-test pressed")


def _uia_elements(window):
    from winhand.tools_desktop import _inspect_controls

    return _inspect_controls(window["hwnd"])["elements"]


async def test_ui_through_the_powershell_script_still_works(test_form, monkeypatch):
    from fastmcp import Client

    from winhand import uia

    def unavailable(hwnd, timeout=0):
        raise uia.Unavailable("simulated")

    monkeypatch.setattr(uia, "snapshot", unavailable)
    async with Client(build_server(Config())) as client:
        found = (
            await client.call_tool("ui", {"window": "winhand-ui-test", "filter": "Press"})
        ).structured_content
        assert found["backend"] == "powershell", found
        assert any(e["name"] == "Press me" and e["type"] == "Button" for e in found["elements"])
        done = (
            await client.call_tool(
                "ui", {"window": "winhand-ui-test", "action": "toggle", "name": "Remember me"}
            )
        ).structured_content
    assert done["verified"] is True, done


def _diag_now() -> str:  # DIAG
    """Last system input tick, the pointer, the window in front, and whether presence takes the input for the person's."""
    import ctypes
    from ctypes import wintypes

    from winhand import desktop, presence

    pt = wintypes.POINT()
    desktop.user32.GetCursorPos(ctypes.byref(pt))
    return (
        f"[tick={presence._last_input_tick()} now={presence._tick()} cursor=({pt.x},{pt.y}) "
        f"front={desktop.user32.GetForegroundWindow()} owner_ago={presence.owner_input_ago()}]"
    )


def _diag_reply(reply: dict) -> str:  # DIAG
    return str({k: reply[k] for k in ("done", "error", "verified", "waited_for_owner_s") if k in reply})[:400]


def _diag_direct(window: dict, action: str, **arguments) -> str:  # DIAG
    """The action without the wait for the person: what the routes themselves do."""
    from winhand.tools_desktop import _ui_act

    try:
        return _diag_reply(_ui_act(window, action, **arguments))
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {str(exc)[:300]}"


def test_diag_classic_menu_of_a_window_behind(tmp_path, notepad_front):  # DIAG
    """What Windows does for a classic menu of a window that is not in front: beside the person's
    window, then under it."""
    from winhand import desktop

    script = tmp_path / "classic-behind.ps1"
    form = _CLASSIC_FORM.replace("winhand-classic-test", "winhand-classic-behind").replace(
        "TopMost = $true", "TopMost = $false"
    )
    script.write_text(form, encoding="utf-8-sig")
    proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)])
    diag = []
    try:
        for _ in range(240):
            try:
                window = desktop.find_window("winhand-classic-behind")
                break
            except desktop.DesktopError:
                time.sleep(0.25)
        else:
            pytest.fail("the classic form did not appear")
        hwnd = window["hwnd"]
        swp = 0x0010 | 0x0004  # SWP_NOACTIVATE | SWP_NOZORDER
        for label, place in (("beside", (720, 60, 600, 400)), ("covering", (20, 20, 760, 520))):
            desktop.user32.SetWindowPos(hwnd, None, 40, 40, 620, 380, swp)
            desktop.user32.SetWindowPos(notepad_front, None, *place, swp)
            diag.append(f"{label}: notepad in front {desktop._force_foreground(notepad_front)}")
            time.sleep(5.5)  # past the idle time: every tick below is this test's
            diag.append(
                f"notepad={notepad_front} form={hwnd} z_form_above_notepad="
                f"{_z_order().index(hwnd) < _z_order().index(notepad_front)} {_diag_now()}"
            )
            diag.append(
                f"expand -> {_diag_direct(window, 'expand', name='文件(F)', control_type='MenuItem')} {_diag_now()}"
            )
            time.sleep(0.5)
            diag.append(f"menus={desktop.menus_of(hwnd)} {_diag_now()}")
            if desktop.menus_of(hwnd):
                diag.append(
                    f"invoke -> {_diag_direct(window, 'invoke', name='关于(A)', control_type='MenuItem')} {_diag_now()}"
                )
                time.sleep(0.5)
                diag.append(
                    f"title={desktop.find_window(hwnd)['title']!r} menus={desktop.menus_of(hwnd)} {_diag_now()}"
                )
            diag.append(
                f"list select -> {_diag_direct(window, 'select', name='Disk', control_type='ListItem')} {_diag_now()}"
            )
            diag.append(
                f"set_value -> {_diag_direct(window, 'set_value', control_type='Edit', value=label)} {_diag_now()}"
            )
            diag.append(f"button -> {_diag_direct(window, 'invoke', name='Start')} {_diag_now()}")
    finally:
        warnings.warn("DIAG behind: " + " | ".join(diag), stacklevel=1)
        proc.kill()
        proc.wait(timeout=10)


# A classic Win32 menu (MainMenu makes a real HMENU), a list view, a text box, and a label that
# changes 3 s after "Start" is pressed.
_CLASSIC_FORM = r"""
Add-Type -AssemblyName System.Windows.Forms
$f = New-Object Windows.Forms.Form -Property @{ Text = 'winhand-classic-test'; Width = 620; Height = 380; TopMost = $true }
$menu = New-Object Windows.Forms.MainMenu
$file = $menu.MenuItems.Add('文件(&F)')
$about = $file.MenuItems.Add('关于(&A)')
$about.Add_Click({ $f.Text = 'winhand-classic-test about' })
$f.Menu = $menu
$list = New-Object Windows.Forms.ListView -Property @{ Left = 10; Top = 10; Width = 300; Height = 150; View = 'Details'; FullRowSelect = $true; HideSelection = $false }
[void]$list.Columns.Add('Item', 140)
[void]$list.Columns.Add('Value', 140)
foreach ($row in @(@('CPU', 'Intel'), @('内存', '32 GB'), @('Disk', 'SSD'))) { $item = New-Object Windows.Forms.ListViewItem($row[0]); [void]$item.SubItems.Add($row[1]); [void]$list.Items.Add($item) }
$box = New-Object Windows.Forms.TextBox -Property @{ Left = 330; Top = 10; Width = 250 }
$start = New-Object Windows.Forms.Button -Property @{ Text = 'Start'; Left = 330; Top = 50; Width = 120; Height = 40 }
$label = New-Object Windows.Forms.Label -Property @{ Left = 10; Top = 190; Width = 580; Height = 60; Text = 'Status: waiting'; Font = New-Object Drawing.Font('Segoe UI', 18) }
$timer = New-Object Windows.Forms.Timer -Property @{ Interval = 3000 }
$timer.Add_Tick({ $label.Text = 'Status: Done 已完成'; $timer.Stop() })
$start.Add_Click({ $timer.Start() })
$f.Controls.AddRange(@($list, $box, $start, $label))
[void]$f.ShowDialog()
"""


@pytest.fixture
def classic_form(tmp_path):
    script = tmp_path / "classic.ps1"
    script.write_text(_CLASSIC_FORM, encoding="utf-8-sig")
    proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)])
    from winhand import desktop

    try:
        for _ in range(240):  # PowerShell loading WinForms on a fresh CI runner has taken over 15 s
            try:
                window = desktop.find_window("winhand-classic-test")
                break
            except desktop.DesktopError:
                time.sleep(0.25)
        else:
            pytest.fail("classic test form did not appear")
        yield window
    finally:
        proc.kill()
        proc.wait(timeout=10)


async def test_native_ui_automation_reaches_classic_menus_and_lists(classic_form):
    from fastmcp import Client

    from winhand import desktop

    async with Client(build_server(Config())) as client:

        async def ui(**arguments):
            return (
                await client.call_tool("ui", {"window": "winhand-classic-test", **arguments})
            ).structured_content

        found = await ui()
        assert found["backend"] == "native", found
        menu = next(e for e in found["elements"] if e["type"] == "MenuItem" and e["name"] == "文件(F)")
        assert "ExpandCollapse" in menu["patterns"]
        rows = {e["name"]: e for e in found["elements"] if e["type"] == "ListItem"}
        assert {"CPU", "内存", "Disk"} <= rows.keys() and "SelectionItem" in rows["内存"]["patterns"]

        diag = [f"start {_diag_now()}"]  # DIAG
        expanded = await ui(action="expand", name="文件(F)", control_type="MenuItem")
        diag.append(f"expand -> {_diag_reply(expanded)} {_diag_now()}")  # DIAG
        opened = await ui(filter="关于")
        assert any(e["type"] == "MenuItem" and e["name"] == "关于(A)" for e in opened["elements"]), opened
        item = next(e for e in opened["elements"] if e["name"] == "关于(A)")  # DIAG
        diag.append(f"item patterns={item.get('patterns')} keys={sorted(item)}")  # DIAG
        invoked = await ui(action="invoke", name="关于(A)", control_type="MenuItem")
        diag.append(f"invoke -> {_diag_reply(invoked)} {_diag_now()}")  # DIAG
        if "error" in invoked:  # DIAG
            diag.append(
                f"direct invoke -> {_diag_direct(classic_form, 'invoke', name='关于(A)', control_type='MenuItem')} {_diag_now()}"
            )  # DIAG
        time.sleep(0.5)
        diag.append(f"title={desktop.find_window(classic_form['hwnd'])['title']!r}")  # DIAG
        chosen = await ui(action="select", name="内存", control_type="ListItem")
        diag.append(f"list select -> {_diag_reply(chosen)} {_diag_now()}")  # DIAG
        if "error" in chosen:  # DIAG
            diag.append(
                f"direct list select -> {_diag_direct(classic_form, 'select', name='内存', control_type='ListItem')} {_diag_now()}"
            )  # DIAG
        warnings.warn("DIAG classic: " + " | ".join(diag), stacklevel=1)  # DIAG
        assert "error" not in expanded, expanded
        assert "error" not in invoked, invoked
        assert desktop.find_window(classic_form["hwnd"])["title"] == "winhand-classic-test about"
        assert chosen["verified"] is True and chosen["element"]["selected"] is True, chosen


async def test_msinfo32_menus_and_tree_are_visible():
    from fastmcp import Client

    from winhand import desktop
    from winhand.tools_desktop import _inspect_controls

    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "msinfo32.exe"
    if not exe.is_file():
        pytest.skip("msinfo32 is not installed")
    proc = subprocess.Popen([str(exe)])
    try:
        for _ in range(80):
            try:
                window = desktop.find_window("msinfo32.exe")
                break
            except desktop.DesktopError:
                time.sleep(0.25)
        else:
            pytest.fail("msinfo32 did not open")
        snapshot = _inspect_controls(window["hwnd"])
        kinds = [e["type"] for e in snapshot["elements"]]
        assert snapshot["backend"] == "native"
        assert kinds.count("MenuItem") >= 4, kinds
        assert any(e["type"] == "TreeItem" and e["name"] for e in snapshot["elements"]), kinds
        # a menu of the menu bar opens, and the read-back confirms it (classic menus are reached
        # through their accessibility interface, whose runtime ids change from read to read)
        menu = [e for e in snapshot["elements"] if e["type"] == "MenuItem"][-2]["name"]
        async with Client(build_server(Config())) as client:
            opened = (
                await client.call_tool(
                    "ui",
                    {"window": "msinfo32.exe", "action": "expand", "name": menu, "control_type": "MenuItem"},
                )
            ).structured_content
            assert opened["verified"] is True and opened["element"]["expanded"] == "Expanded", opened
            diag = [f"after expand {_diag_reply(opened)} {_diag_now()}"]  # DIAG
            closed = (
                await client.call_tool(
                    "ui",
                    {
                        "window": "msinfo32.exe",
                        "action": "collapse",
                        "name": menu,
                        "control_type": "MenuItem",
                    },
                )
            ).structured_content
            diag.append(f"collapse -> {_diag_reply(closed)} {_diag_now()}")  # DIAG
            if "error" in closed:  # DIAG
                diag.append(
                    f"direct collapse -> {_diag_direct(window, 'collapse', name=menu, control_type='MenuItem')} {_diag_now()}"
                )  # DIAG
            # a node of its (real Win32) tree view can be selected, and the read-back says so
            node = [e for e in snapshot["elements"] if e["type"] == "TreeItem" and e["name"]][1]["name"]
            chosen = (
                await client.call_tool(
                    "ui",
                    {"window": "msinfo32.exe", "action": "select", "name": node, "control_type": "TreeItem"},
                )
            ).structured_content
            diag.append(f"tree select -> {_diag_reply(chosen)} {_diag_now()}")  # DIAG
            if "error" in chosen:  # DIAG
                time.sleep(5.5)  # DIAG: past the idle time, so the next line measures the action alone
                diag.append(f"start2 {_diag_now()}")  # DIAG
                diag.append(
                    f"direct tree select -> {_diag_direct(window, 'select', name=node, control_type='TreeItem')} {_diag_now()}"
                )  # DIAG
            warnings.warn("DIAG msinfo32: " + " | ".join(diag), stacklevel=1)  # DIAG
            assert "error" not in closed, closed
            assert chosen["verified"] is True and chosen["element"]["selected"] is True, chosen
    finally:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)


def _ocr_or_skip(fn, *args, **kwargs):
    from winhand import ocr

    try:
        return fn(*args, **kwargs)
    except ocr.OcrError as exc:
        if "no OCR language" in str(exc) or "has no OCR language" in str(exc):
            pytest.skip(f"no OCR language on this machine: {exc}")
        raise


async def test_ocr_reads_and_clicks_text(test_form):
    from fastmcp import Client

    from winhand import desktop, ocr

    found = _ocr_or_skip(ocr.find, "press  ME", window="winhand-ui-test")
    if not found["matches"]:  # DIAG
        time.sleep(1.5)
        again = ocr.find("press  ME", window="winhand-ui-test")
        read = ocr.read(window="winhand-ui-test")
        seen = [(w["title"], w["process"], w["hwnd"]) for w in desktop.windows()]
        pytest.fail(
            f"first: {found}; 1.5 s later: {again}; read: {read}; windows: {seen}; "
            f"front: {desktop.user32.GetForegroundWindow()}; {_diag_now()}"
        )
    assert found["matches"], str(found)
    button = next(e for e in _uia_elements(test_form) if e["name"] == "Press me")
    left, top, width, height = button["rect"]
    x, y = found["matches"][0]["center"]
    assert left <= x <= left + width and top <= y <= top + height, (found, button)
    async with Client(build_server(Config())) as client:
        done = (
            await client.call_tool(
                "ocr", {"action": "click", "text": "Press me", "window": "winhand-ui-test"}
            )
        ).structured_content
    assert "click at" in done.get("done", ""), done
    time.sleep(0.5)
    assert desktop.find_window(test_form["hwnd"])["title"].startswith("winhand-ui-test pressed")


async def test_waiting_for_the_picture_and_for_text(classic_form):
    from fastmcp import Client

    from winhand import ocr

    async with Client(build_server(Config())) as client:

        async def shot(**arguments):
            result = await client.call_tool("screenshot", {"window": "winhand-classic-test", **arguments})
            return result.structured_content

        await client.call_tool("ui", {"window": "winhand-classic-test", "action": "invoke", "name": "Start"})
        # once the button's press animation is over, that picture is what a change is measured against
        await shot(wait="stable", stable_ms=300, timeout_s=10)
        changed = await shot(wait="change", timeout_s=10)
        assert changed["wait"]["matched"] is True and changed["wait"]["waited_s"] >= 0.3, changed
        settled = await shot(wait="stable", stable_ms=500, timeout_s=10)
        assert settled["wait"]["matched"] is True, settled
        unchanged = await shot(wait="change", timeout_s=1)
        assert unchanged["wait"]["matched"] is False and "did not change" in unchanged["wait"]["note"]
        # a focused text box blinks its cursor: that is not a change
        focused = await client.call_tool(
            "ui", {"window": "winhand-classic-test", "action": "focus", "control_type": "Edit"}
        )
        assert "error" not in focused.structured_content, focused.structured_content
        blinking = await shot(wait="stable", stable_ms=1000, timeout_s=5)
        assert blinking["wait"]["matched"] is True, blinking
    done = _ocr_or_skip(ocr.wait, "Done", window="winhand-classic-test", timeout_s=5)
    assert done["matched"] is True, done
    gone = _ocr_or_skip(ocr.wait, "Done", window="winhand-classic-test", state="gone", timeout_s=1)
    assert gone["matched"] is False
    read = _ocr_or_skip(ocr.read, window="winhand-classic-test")
    assert any("Done" in line["text"] for line in read["lines"]), read


def test_window_screenshots_of_dpi_unaware_programs_fill_the_window(classic_form):
    from winhand import desktop

    scale = desktop._content_scale(classic_form["hwnd"])
    if scale <= 1.01:
        pytest.skip("the monitor is not scaled: nothing to enlarge")
    image, place = desktop.capture(window=classic_form["hwnd"])
    width, height = image.size
    corner = image.crop((width * 3 // 4, height * 3 // 4, width - 8, height - 8)).convert("L")
    assert corner.getextrema()[1] > 60, "the bottom-right quarter is black: the drawing was not enlarged"


def test_doctor_reports_native_ui_automation():
    from winhand import uia

    assert uia.status() == "native"


def test_screenshot_of_the_desktop_and_window_list():
    from winhand import desktop

    data, fmt, facts = desktop.screenshot()
    assert facts["desktop"] and len(data) > 1000 and facts["width"] <= 1568
    screens = desktop.monitors()
    assert screens and any(m["primary"] for m in screens)
    assert desktop.windows(), "at least one visible window"


def test_clipboard_text_roundtrip_restores_the_original():
    from winhand import desktop

    before = desktop.clipboard_get()
    try:
        desktop.clipboard_set(text="winhand 剪贴板 ✓")
        assert desktop.clipboard_get() == {"kind": "text", "text": "winhand 剪贴板 ✓"}
    finally:
        if before["kind"] == "text":
            desktop.clipboard_set(text=before["text"])


def test_background_job_reports_output_and_exit_code():
    from winhand import jobs

    started = jobs.start("Write-Output '你好 job'; cmd /c exit 3", name="winhand-test")
    for _ in range(80):
        status = jobs.status(started["id"])
        if status["state"] != "running":
            break
        time.sleep(0.25)
    assert status["state"] == "finished" and status["exit_code"] == 3, status
    assert "你好 job" in status["output"]


def test_exit_in_a_job_command_still_records_its_code():
    from winhand import jobs

    started = jobs.start("Write-Output 'before exit'; exit 4", name="winhand-exit-test")
    for _ in range(80):
        status = jobs.status(started["id"])
        if status["state"] != "running":
            break
        time.sleep(0.25)
    # `exit` used to end the wrapper script too: no exit.json, and the job showed as vanished
    assert status["state"] == "finished" and status["exit_code"] == 4, status
    assert "before exit" in status["output"]


# ------------------------------------------------------------------ program approval


async def test_approval_is_asked_once_and_a_refusal_sends_nothing(test_form, monkeypatch):
    from fastmcp import Client

    from winhand import approvals, desktop

    approvals.set_enabled(True)
    answers, asked = ["deny", "session"], []

    def person(app, action, warning):
        asked.append((app.exe, action, warning))
        return answers.pop(0)

    monkeypatch.setattr(approvals, "_ask_person", person)
    async with Client(build_server(Config())) as client:

        async def ui(**arguments):
            return (
                await client.call_tool("ui", {"window": "winhand-ui-test", **arguments})
            ).structured_content

        listed = await ui()  # reading is never asked about
        assert listed["elements"] and asked == []
        refused = await ui(action="invoke", name="Press me")
        assert "refused" in refused["error"], refused
        again = await ui(action="invoke", name="Press me")
        assert "a short while ago" in again["error"] and len(asked) == 1, again
        time.sleep(0.5)
        assert desktop.find_window(test_form["hwnd"])["title"] == "winhand-ui-test"
        approvals.forget_session()  # as after the ten minutes
        done = await ui(action="invoke", name="Press me")
        assert "error" not in done, done
        time.sleep(0.5)
        assert desktop.find_window(test_form["hwnd"])["title"].startswith("winhand-ui-test pressed")
        windows = (await client.call_tool("window", {})).structured_content["windows"]
    assert asked[0][:2] == ("powershell.exe", "控件操作：invoke「Press me」"), asked
    assert "终端窗口" in asked[0][2]  # a PowerShell script's form is not a terminal, but allowing it ...
    form = next(w for w in windows if w["hwnd"] == test_form["hwnd"])
    assert form["approval"] == "session", form


def test_console_windows_are_refused_without_asking(monkeypatch):
    from winhand import approvals, desktop

    approvals.set_enabled(True)
    monkeypatch.setattr(approvals, "_ask_person", lambda *a: pytest.fail("a terminal was asked about"))
    proc = subprocess.Popen(
        ["cmd.exe", "/k", "title winhand-console-test"], creationflags=subprocess.CREATE_NEW_CONSOLE
    )
    try:
        for _ in range(60):
            try:
                window = desktop.find_window("winhand-console-test")
                break
            except desktop.DesktopError:
                time.sleep(0.25)
        else:
            pytest.fail("the console window did not appear")
        entry = next(w for w in desktop.windows() if w["hwnd"] == window["hwnd"])
        assert entry["approval"] == "terminal", entry
        with pytest.raises(approvals.NotOperable, match="run or a session"):
            desktop.window_action(window["hwnd"], "close")
        with pytest.raises(approvals.NotOperable, match="run or a session"):
            desktop.require_operable(window["hwnd"], "按键 enter")
        approvals.allow_always(entry["process"])
        desktop.require_operable(window["hwnd"], "按键 enter")  # the person allowed this terminal
    finally:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)


async def test_winhands_own_dialog_cannot_be_operated():
    import psutil
    from fastmcp import Client

    from winhand import approvals, desktop, secret_prompt

    approvals.set_enabled(True)
    outcome: dict = {}

    def ask():
        try:
            outcome["answer"] = secret_prompt.ask_approval(
                "记事本", "notepad.exe", "无标题", "点击 (1, 2)", timeout_s=60
            )
        except secret_prompt.PromptUnavailable as exc:
            outcome["error"] = str(exc)

    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    entry = None
    try:
        for _ in range(120):
            entry = next((w for w in desktop.windows() if w["title"] == "WinHand：AI 想操作一个程序"), None)
            if entry or not asking.is_alive():
                break
            time.sleep(0.25)
        if entry is None:
            if "cannot open a dialog" in outcome.get("error", ""):
                pytest.skip(f"no dialogs on this machine: {outcome}")
            pytest.fail(f"the approval dialog did not appear: {outcome}")
        assert entry["approval"] == "winhand", entry
        for on in (True, False):  # even with asking turned off
            approvals.set_enabled(on)
            with pytest.raises(approvals.NotOperable, match="WinHand's own"):
                desktop.window_action(entry["hwnd"], "close")
            with pytest.raises(approvals.NotOperable, match="WinHand's own"):
                desktop.require_operable(entry["hwnd"], "按键 enter")
        async with Client(build_server(Config())) as client:
            pressed = (
                await client.call_tool(
                    "ui", {"window": entry["hwnd"], "action": "invoke", "name": "一直允许"}
                )
            ).structured_content
        assert "WinHand's own" in pressed["error"], pressed
        if desktop.user32.GetForegroundWindow() == entry["hwnd"]:
            with pytest.raises(approvals.NotOperable, match="WinHand's own"):
                desktop.input_action("keys", keys="enter")
        assert asking.is_alive() and "answer" not in outcome  # nobody answered it for the person
    finally:
        if entry is not None:
            try:
                psutil.Process(entry["pid"]).kill()
            except psutil.Error:
                pass
        asking.join(15)
    assert approvals.status("notepad.exe") == "ask"


# ---------------------------------------------------------------- 0.10.0 desktop


async def test_steps_fill_toggle_and_press_in_one_call(test_form):
    from fastmcp import Client

    from winhand import desktop

    steps = [
        {"action": "set_value", "control_type": "Edit", "index": 0, "value": "一次做完"},
        {"action": "toggle", "name": "Remember me"},
        {"action": "invoke", "name": "Press me"},
    ]
    async with Client(build_server(Config())) as client:
        result = await client.call_tool("ui", {"window": "winhand-ui-test", "steps": steps})
    out = result.structured_content
    assert out["done"] == 3 and "stopped" not in out, out
    assert any(block.type == "image" for block in result.content)
    time.sleep(0.5)
    assert desktop.find_window(test_form["hwnd"])["title"] == "winhand-ui-test pressed: 一次做完 / True"


async def test_a_ref_from_inspect_names_that_control(test_form):
    from fastmcp import Client

    async with Client(build_server(Config())) as client:
        listed = (
            await client.call_tool("ui", {"window": "winhand-ui-test", "control_type": "Edit"})
        ).structured_content
        box = next(e for e in listed["elements"] if e.get("value") != "(hidden)")
        done = (
            await client.call_tool(
                "ui",
                {"window": "winhand-ui-test", "action": "set_value", "ref": box["ref"], "value": "按编号"},
            )
        ).structured_content
    assert done["verified"] is True and done["element"]["value"] == "按编号", done


def test_a_minimized_window_is_shown_for_its_picture_and_put_back(test_form):
    from winhand import desktop

    hwnd = test_form["hwnd"]
    desktop.user32.ShowWindow(desktop.wintypes.HWND(hwnd), 6)  # SW_MINIMIZE
    time.sleep(0.5)
    assert desktop.find_window(hwnd)["minimized"]
    data, fmt, facts = desktop.screenshot(window=hwnd)
    assert facts["width"] > 100 and "minimized" in facts.get("note", ""), facts
    time.sleep(0.3)
    assert desktop.find_window(hwnd)["minimized"]


def test_input_takes_window_pixels_and_tells_the_cursor_position(test_form):
    from winhand import desktop

    hwnd = test_form["hwnd"]
    _, _, facts = desktop.screenshot(window=hwnd)
    desktop.screenshot()  # a picture of something else since: the window's own scale is kept
    button = next(e for e in _uia_elements(test_form) if e["name"] == "Press me")
    left, top, width, height = button["rect"]
    x = (left + width / 2 - facts["screen_left"]) * facts["scale"]
    y = (top + height / 2 - facts["screen_top"]) * facts["scale"]
    desktop.input_action("move", x, y, window=hwnd)
    where = desktop.input_action("cursor_position")
    assert (
        abs(where["screen"][0] - (left + width / 2)) <= 3
        and abs(where["screen"][1] - (top + height / 2)) <= 3
    )
    desktop.input_action("click", x, y, window=hwnd)
    time.sleep(0.5)
    assert desktop.find_window(hwnd)["title"].startswith("winhand-ui-test pressed")


def test_the_frame_shows_while_acting_and_stays_out_of_screenshots():
    from winhand import desktop, presence

    desk = presence.start()
    assert desk is not None and desk.ready.is_set()
    from PIL import Image

    presence._show_border()
    for _ in range(60):  # shown by the frame's own thread
        strips = presence.border_windows()
        if strips and all(desktop.user32.IsWindowVisible(desktop.wintypes.HWND(h)) for h in strips):
            break
        time.sleep(0.05)
    if not desk.border_ok:
        pytest.skip(f"this Windows cannot keep windows out of screenshots: {desk.problem}")
    assert strips, presence.status()
    try:
        assert not set(strips) & {w["hwnd"] for w in desktop.windows()}  # never listed as a window
        m = desktop.monitors()[0]
        _, _, facts = desktop.screenshot(region=[m["left"], m["top"], 400, presence.BORDER_PX])
        data = Image.open(facts["original_file"]).convert("RGB").tobytes()
        pixels = [tuple(data[i : i + 3]) for i in range(0, len(data), 3)]
        # 90 % opaque orange over anything: red high, green middling, blue low
        orange = [p for p in pixels if p[0] >= 220 and 95 <= p[1] <= 145 and p[2] <= 35]
        assert not orange, f"the frame shows in a screenshot ({len(orange)} orange pixels)"
    finally:
        presence._post(presence._WM_HIDE)


def test_the_stop_keys_are_ready_as_soon_as_winhand_starts():
    from winhand import presence

    build_server(Config())  # no desktop action yet
    desk = presence._thread
    assert desk is not None and desk.ready.is_set() and desk.tid, presence.status()
