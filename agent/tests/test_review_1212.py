"""Epic 004 / Issue 004, the review of 2026-12-12: where "winhand never takes the foreground unasked"
still leaked. The person's input taken for winhand's own, a foreground step that went on unchecked
after the control had been looked for, steps judged by the window that was in front when they began,
a refusal that carried control text, a menu or a click that belonged to another window of the same
program, and a refused step that still showed the window for its picture.

The Windows parts are simulated here; test_windows_scenarios.py drives the real thing.
"""

from __future__ import annotations

import contextlib
import ctypes
import types

import pytest
from fastmcp.client import Client
from test_hidden_chromium import _chromium
from test_no_silent_foreground import _menu_step, _typed, clock  # noqa: F401 - the fixture
from test_review_round4 import _control, _fake_window, _snapshot

from winhand import approvals, desktop, ocr, presence, uia
from winhand import tools_desktop as td
from winhand.config import Config
from winhand.server import build_server

_belongs_at = desktop.belongs_at  # _fake_window puts a stand-in in its place


async def _ui(client, **arguments):
    return (
        await client.call_tool("ui", {"window": "app", "verify_wait_s": 0, **arguments})
    ).structured_content


# ------------------------------------------------------------------ whose input it was


async def test_only_a_menu_step_takes_input_for_winhands_own(monkeypatch, clock):  # noqa: F811
    """Around every control action (until 2026-12-12) a key the person pressed right after a plain
    set_value in the front window was taken for winhand's, and the next action went on over them."""
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: True)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: False)  # the person works in it
    controls = [
        _control("姓名", "Edit", patterns=["Value"]),
        _control("文件(F)", "MenuItem", patterns=["ExpandCollapse"]),
    ]
    monkeypatch.setattr(uia, "snapshot", _snapshot(controls))
    monkeypatch.setattr(uia, "refresh", lambda e: None)

    def act(element, verb, *a, **k):
        clock[0] += 0.2
        if verb == "expand":
            _typed(monkeypatch, clock, 0.1)  # Windows' own input for the menu arrives during the step
        return {"set_value": "value set", "expand": "expanded"}[verb]

    monkeypatch.setattr(uia, "act", act)
    async with Client(build_server(Config())) as client:
        _typed(monkeypatch, clock, 30)
        assert (await _ui(client, action="set_value", name="姓名", value="x"))["done"] == "value set"
        clock[0] += 0.4
        _typed(monkeypatch, clock, 0.0)  # the person presses a key 0.4 s after it
        clock[0] += 0.6
        assert presence.owner_input_ago() == pytest.approx(0.6)
        busy = await _ui(client, action="set_value", name="姓名", value="y")
        assert busy["error"].startswith("owner_active: ")

        clock[0] += 100
        _typed(monkeypatch, clock, 30)
        assert (await _ui(client, action="expand", name="文件(F)"))["done"] == "expanded"
        clock[0] += 0.3
        assert presence.owner_input_ago() is None  # the menu's input: winhand's own


def test_a_long_menu_step_excuses_only_its_first_seconds(monkeypatch, clock):  # noqa: F811
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    _typed(monkeypatch, clock, 30)
    with presence.acting("ui invoke"), _menu_step():
        clock[0] += 5.0  # the item opened a dialog: Invoke waited 5 s for its handler
        _typed(monkeypatch, clock, 3.5)  # 1.5 s into the step: what Windows sent for the menu
    assert presence.owner_input_ago() is None
    clock[0] += 100
    _typed(monkeypatch, clock, 30)
    with presence.acting("ui invoke"), _menu_step():
        clock[0] += 5.0
        _typed(monkeypatch, clock, 0.5)  # 4.5 s into it: the person, back at the keyboard
    assert presence.owner_input_ago() == pytest.approx(0.5)


def test_waiting_for_the_person_does_not_run_past_its_time(monkeypatch, clock):  # noqa: F811
    """A fixed 250 ms sleep (until 2026-12-12) overran a shorter timeout and then reported the idle
    it found after it as matched."""
    _typed(monkeypatch, clock, 4.8)  # idle in 0.2 s
    began = clock[0]
    out = presence.wait_idle(0.01)
    assert out["matched"] is False and clock[0] - began == pytest.approx(0.01)
    assert presence.wait_idle(0.3)["matched"] is True  # and found once it is within the time


def test_the_key_that_unlocks_the_foreground_is_winhands_only_when_it_went_out(monkeypatch):
    class Key(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class Kinds(ctypes.Union):
        _fields_ = [("ki", Key)]

    class Input(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("u", Kinds)]

    sent, noted, answer = [], [], [2]

    def send(count, events, size):
        sent.append([(e.type, e.u.ki.wVk, e.u.ki.dwFlags, e.u.ki.dwExtraInfo) for e in events[:count]])
        return answer[0]

    monkeypatch.setattr(desktop, "INPUT", Input, raising=False)  # defined on Windows only
    monkeypatch.setattr(desktop, "KEYBDINPUT", Key, raising=False)
    monkeypatch.setattr(desktop, "user32", types.SimpleNamespace(SendInput=send), raising=False)
    monkeypatch.setattr(presence, "note_sent", lambda: noted.append("sent"))
    desktop._unlock_foreground()
    # a key no program acts on, down and up, both with this process's mark
    assert sent == [[(1, 0xFC, 0, presence.TAG), (1, 0xFC, 2, presence.TAG)]] and noted == ["sent"]
    answer[0] = 0  # Windows blocked it: the input seen next is not winhand's
    desktop._unlock_foreground()
    assert len(sent) == 2 and noted == ["sent"]
    answer[0] = 1  # only the key down went out: it is not left held
    desktop._unlock_foreground()
    assert sent[3] == [(1, 0xFC, 2, presence.TAG)] and len(sent) == 4 and noted == ["sent", "sent"]


# ------------------------------------------------------------------ looked at again before it acts


async def test_the_person_coming_back_while_the_control_is_looked_for_stops_it(monkeypatch, clock):  # noqa: F811
    """A control worked in the front window lands in what the person does there: it waited for them
    before the controls were read, and (until 2026-12-12) went on however long that took."""
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: True)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: False)  # the person works in it
    read = _snapshot([_control("姓名", "Edit", patterns=["Value"])])

    def slow(hwnd, timeout=uia.TIMEOUT_S):
        clock[0] += 3.0  # the program took its time
        _typed(monkeypatch, clock, 0.1)  # and the person began to type in it
        return read(hwnd)

    monkeypatch.setattr(uia, "snapshot", slow)
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("typed over the person"))
    _typed(monkeypatch, clock, 30)
    async with Client(build_server(Config())) as client:
        busy = await _ui(client, action="set_value", name="姓名", value="x")
    assert busy["error"].startswith("owner_active: ") and "ui set_value" in busy["error"]


async def test_the_stop_keys_pressed_while_the_person_was_asked_hold(monkeypatch, clock):  # noqa: F811
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(presence, "_last_input_tick", lambda: None)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: True)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("保存")]))
    monkeypatch.setattr(td.desktop, "require_operable", lambda hwnd, what: presence.stop_pressed())
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("went on after the stop keys"))
    async with Client(build_server(Config())) as client:
        stopped = await _ui(client, action="invoke", name="保存")
    presence.resume()
    assert "Ctrl+Alt+Shift+Backspace" in stopped["error"] and "nothing was done" in stopped["error"]


@pytest.mark.parametrize(
    "state,said",
    [
        ("covered", "this window is completely covered by other windows"),
        ("minimized", "this window is minimized"),
        ("unknown", "this window is not found among the windows on the screen"),
    ],
)
async def test_a_window_that_went_out_of_sight_while_the_person_answered_is_not_worked(
    monkeypatch, state, said
):
    """Looked at before the approval only (until 2026-12-12): the person maximized another window
    over it while the dialog was open, and the control was worked all the same."""
    _chromium(monkeypatch, None)
    now = [None]
    monkeypatch.setattr(td.desktop, "out_of_sight", lambda hwnd: now[0])
    monkeypatch.setattr(td.desktop, "require_operable", lambda hwnd, what: now.__setitem__(0, state))
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("worked the control"))
    async with Client(build_server(Config())) as client:
        refused = await _ui(client, action="invoke", name="切换视图")
    assert refused["error"].startswith(f"BACKGROUND_UNAVAILABLE: {said}")


async def test_steps_judge_each_step_by_the_window_in_front_then(monkeypatch):
    """Judged once when the steps began (until 2026-12-12): after a focus step the window is the one
    the person may be typing in, and the set_value after it still ran as a background action."""
    _fake_window(monkeypatch)
    front = [False]
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: not front[0])

    def act(w, action, **kw):
        front[0] = front[0] or action == "focus"
        return {"done": action}

    monkeypatch.setattr(td, "_ui_act", act)
    monkeypatch.setattr(td, "wait_control", lambda *a, **k: {"matched": True})
    monkeypatch.setattr(td.desktop, "screenshot", lambda *a, **k: (b"\x89PNG", "png", {"width": 1}))
    asked = []

    @contextlib.contextmanager
    def acting(what, background=False):
        asked.append((what, background))
        yield {}

    monkeypatch.setattr(td.presence, "acting", acting)
    steps = [
        {"action": "set_value", "name": "姓名", "value": "a"},
        {"action": "focus", "name": "姓名"},
        {"action": "wait", "name": "下一步"},
        {"action": "set_value", "name": "姓名", "value": "b"},
    ]
    async with Client(build_server(Config())) as client:
        await client.call_tool("ui", {"window": "app", "steps": steps})
    assert asked == [
        ("ui step 1 set_value", True),  # behind the person's window
        ("ui step 2 focus", False),
        ("ui step 3 wait", True),  # only reads
        ("ui step 4 set_value", False),  # in front now: it waits for the person
    ]


# ------------------------------------------------------------------ what a refusal may say and show


async def test_a_hidden_window_is_refused_before_its_controls_are_read(monkeypatch):
    """The refusal named the control (until 2026-12-12), and came before the person had allowed the
    program: for a password manager that is its text, unasked."""
    _chromium(monkeypatch, "covered")
    monkeypatch.setattr(uia, "snapshot", lambda *a, **k: pytest.fail("read the controls"))
    monkeypatch.setattr(td.desktop, "require_capture", lambda *a: pytest.fail("asked to show it"))
    async with Client(build_server(Config())) as client:
        refused = await _ui(client, action="invoke", name="切换视图")
    assert refused["error"].startswith("BACKGROUND_UNAVAILABLE: this window is completely covered")
    assert "切换视图" not in refused["error"] and "nothing was done" in refused["error"]


async def test_a_password_managers_controls_answer_only_once_the_person_allowed(monkeypatch):
    """ui inspect asked first; an action answered with the matches or a disabled control unasked."""
    _fake_window(monkeypatch)

    def capture(w, what):
        assert what == "读取控件（为了 invoke）"  # not "截图", as it asked until the second review
        raise approvals.NotOperable("这是密码管理器，要用请让电脑前的人放开一次。")

    monkeypatch.setattr(td.desktop, "require_capture", capture)
    monkeypatch.setattr(uia, "snapshot", lambda *a, **k: pytest.fail("read the controls"))
    async with Client(build_server(Config())) as client:
        refused = await _ui(client, action="invoke", name="保存")
    assert refused["error"].startswith("这是密码管理器")


async def test_a_refused_step_on_a_minimized_window_shows_nothing_for_a_picture(monkeypatch):
    """The picture after the steps shows a minimized window for a moment (desktop.peek): after
    "nothing was done" that was something."""
    window = _chromium(monkeypatch, "minimized")
    window["minimized"] = True
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("worked the control"))
    monkeypatch.setattr(td.desktop, "screenshot", lambda *a, **k: pytest.fail("showed the window"))
    steps = [{"action": "invoke", "name": "切换视图"}]
    async with Client(build_server(Config())) as client:
        out = (await client.call_tool("ui", {"window": "app", "steps": steps})).structured_content
    assert out["steps"][0]["error"].startswith("BACKGROUND_UNAVAILABLE: this window is minimized")
    assert out["screenshot"].startswith("no picture: the window is minimized") and out["done"] == 0


# ------------------------------------------------------------------ a window, not its program


class _Menus:
    """Windows 5 and 6 are two windows of one program; 40 is a classic menu open in 5, 41 one the
    program opened from its hidden helper window 20, 42 one nothing owns, 50 a drop-down 6 owns,
    60 another program's."""

    pids = {5: 1, 6: 1, 20: 1, 40: 1, 41: 1, 42: 1, 50: 1, 60: 2}
    owners = {40: 5, 41: 20, 50: 6}
    classes = {40: "#32768", 41: "#32768", 42: "#32768", 60: "#32768", 50: "ComboLBox"}

    def __init__(self, front):
        self.front = front

    def GetWindowThreadProcessId(self, hwnd, pid):
        pid._obj.value = self.pids.get(int(getattr(hwnd, "value", hwnd)), 0)

    def GetForegroundWindow(self):
        return self.front

    def GetAncestor(self, hwnd, flag):
        assert flag == 3  # GA_ROOTOWNER
        window = hwnd.value
        while window in self.owners:
            window = self.owners[window]
        return window

    def IsWindowVisible(self, hwnd):
        return getattr(hwnd, "value", hwnd) != 20  # the helper window is hidden

    def GetWindowLongW(self, hwnd, index):
        return 0  # no caption

    def GetWindow(self, hwnd, relation):
        return self.owners.get(getattr(hwnd, "value", hwnd))

    def EnumWindows(self, each, _):
        return all(each(hwnd, 0) for hwnd in (40, 41, 42, 50, 60, 5, 6, 20))


@pytest.mark.parametrize(
    "front,top,active,expected",
    [
        # in front: its own menu, and those without a showing owner, whose thread is active in it
        (5, 5, 5, [40, 41, 42]),
        (5, 6, 5, [50]),  # behind it: its own drop-down, not the menu the person has open in 5
        # In front, with a menu another window of the program provably owns (40): not its menu.
        # It was, while the window was in front, until the second review of 2026-12-12.
        (6, 6, 6, [41, 42, 50]),
        (6, 5, 6, [40]),  # behind: only the menu that is provably its own
        (6, 6, 5, [50]),  # in front, but the menus' thread is active in the other window: theirs
        (6, 6, 0, [50]),  # the thread cannot be read: nobody's (no click on a guess)
        (99, 5, 99, [40]),
        (99, 6, 99, [50]),
        (None, 6, 0, [50]),
    ],
)
def test_a_classic_menu_belongs_to_a_window_not_to_its_program(monkeypatch, front, top, active, expected):
    """Any open menu of the process was listed with a window's controls (until 2026-12-12). Since a
    window behind another of its own program is worked in the background, that handed it the menu
    the person has open in the other one."""
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(desktop, "WNDENUMPROC", lambda fn: fn, raising=False)  # defined on Windows only
    monkeypatch.setattr(desktop, "user32", _Menus(front), raising=False)
    monkeypatch.setattr(desktop, "_class", lambda hwnd: _Menus.classes.get(hwnd, "App"))
    monkeypatch.setattr(desktop, "_thread_active", lambda hwnd: active)
    assert desktop.menus_of(top) == expected


def test_the_active_window_of_a_menus_thread_is_read_from_windows(monkeypatch):
    class Info(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("flags", ctypes.c_ulong), ("hwndActive", ctypes.c_void_p)]

    asked = []

    def info(thread, pointer):
        asked.append((thread, pointer._obj.cbSize))
        pointer._obj.hwndActive = 5
        return thread == 7

    threads = types.SimpleNamespace(
        GetWindowThreadProcessId=lambda hwnd, pid: {41: 7, 42: 8}.get(hwnd.value, 0), GetGUIThreadInfo=info
    )
    monkeypatch.setattr(desktop, "GUITHREADINFO", Info, raising=False)  # defined on Windows only
    monkeypatch.setattr(desktop, "user32", threads, raising=False)
    assert desktop._thread_active(41) == 5 and asked == [(7, ctypes.sizeof(Info))]
    assert desktop._thread_active(42) == 0  # Windows would not say
    assert desktop._thread_active(43) == 0 and len(asked) == 2  # no thread: not asked


def test_a_click_may_land_in_the_window_or_its_menus_not_in_its_program(monkeypatch):
    at = [0]
    monkeypatch.setattr(desktop, "root_window_at", lambda x, y: at[0])
    monkeypatch.setattr(desktop, "menus_of", lambda top: [31] if top == 11 else [])
    for window, expected in ((11, True), (31, True), (12, False), (0, False)):
        at[0] = window  # the window itself, a menu of it, another window of the program, none
        assert desktop.belongs_at(5, 5, 11) is expected


async def test_a_click_is_not_sent_into_another_window_of_the_program(monkeypatch):
    """The process at the point was compared (until 2026-12-12): with a second window of the program
    over the control, the click went into that one."""
    window = _fake_window(monkeypatch)
    monkeypatch.setattr(td.desktop, "root_window_at", lambda x, y: 12, raising=False)  # same program
    monkeypatch.setattr(td.desktop, "menus_of", lambda top: [])
    monkeypatch.setattr(td.desktop, "belongs_at", _belongs_at)  # the real rule
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("设置项", "Group", patterns=[])]))
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: {})
    monkeypatch.setattr(td.desktop, "input_action", lambda *a, **k: pytest.fail("clicked the other window"))
    async with Client(build_server(Config())) as client:
        refused = await _ui(client, action="click", name="设置项")
    assert refused["error"].startswith("another window is at (2, 4)") and window["pid"] == 9


@pytest.mark.parametrize(
    "refusal",
    [
        desktop.OwnerBusy("owner_active: another window came to the front"),
        desktop.OwnerStopped("the person at this computer pressed the stop keys"),
    ],
)
def test_an_ocr_click_stops_when_the_person_keeps_the_foreground(monkeypatch, refusal):
    """Every failure to bring the window forward was passed over (until 2026-12-12): with the text
    still showing beside the window the person had switched to, it was clicked all the same."""
    monkeypatch.setattr(
        ocr, "find", lambda *a, **k: {"matches": [{"text": "OK", "center": [5, 5]}], "window": "app"}
    )
    monkeypatch.setattr(desktop, "find_window", lambda _: {"hwnd": 11, "title": "app", "process": "a.exe"})
    monkeypatch.setattr(desktop, "require_operable", lambda hwnd, what: None)
    monkeypatch.setattr(desktop, "root_window_at", lambda x, y: 11)  # the text shows all the same
    clicks = []
    monkeypatch.setattr(desktop, "input_action", lambda *a, **k: clicks.append(a) or {})

    def focus(*a, **k):
        raise refusal

    monkeypatch.setattr(desktop, "window_action", focus)
    with pytest.raises(type(refusal)):
        ocr.act("click", "OK", window="app")
    assert clicks == []
    refusal = desktop.DesktopError("Windows refused to bring the window forward")
    ocr.act("click", "OK", window="app")  # it shows anyway (topmost, say): that click still goes
    assert clicks == [("click", 5, 5)]


def test_an_ocr_click_gives_way_before_the_person_is_asked(monkeypatch, clock):  # noqa: F811
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(
        ocr, "find", lambda *a, **k: {"matches": [{"text": "OK", "center": [5, 5]}], "window": "app"}
    )
    monkeypatch.setattr(desktop, "find_window", lambda _: {"hwnd": 11, "title": "app", "process": "a.exe"})
    monkeypatch.setattr(desktop, "require_operable", lambda *a: pytest.fail("a dialog before the typing"))
    monkeypatch.setattr(desktop, "window_action", lambda *a, **k: pytest.fail("took the foreground"))
    monkeypatch.setattr(desktop, "input_action", lambda *a, **k: pytest.fail("clicked"))
    monkeypatch.setattr(presence, "_last_input_tick", lambda: int(clock[0] * 1000))  # typing all the time
    with pytest.raises(desktop.OwnerBusy, match="^owner_active: .*ocr click"):
        ocr.act("click", "OK", window="app")


# ------------------------------------------------------------------ ui focus


def _focusable(monkeypatch, front):
    _fake_window(monkeypatch)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("姓名", "Edit", patterns=["Value"])]))
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: front[0])


async def test_focus_is_not_set_when_the_person_took_another_window_again(monkeypatch):
    """SetFocus brings its window forward (8 of 8 on the owner's PC): after the person switched away
    in the moment since the window came forward, it would pull it over theirs again."""
    front = [False]
    _focusable(monkeypatch, front)
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: {})  # forward, and away again
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("pulled the window forward again"))
    async with Client(build_server(Config())) as client:
        busy = await _ui(client, action="focus", name="姓名")
    assert busy["error"].startswith("owner_active: another window came to the front right after")
    assert "the control was not focused" in busy["error"]


async def test_a_focus_that_fails_says_the_window_came_forward(monkeypatch):
    front = [False]
    _focusable(monkeypatch, front)
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: front.__setitem__(0, True) or {})

    def act(*a, **k):
        raise desktop.DesktopError("UI Automation: the control cannot take the keyboard focus")

    monkeypatch.setattr(uia, "act", act)
    async with Client(build_server(Config())) as client:
        failed = await _ui(client, action="focus", name="姓名")
        again = await _ui(client, action="focus", name="姓名")  # in front already: nothing to add
    said = "UI Automation: the control cannot take the keyboard focus"
    assert failed["error"] == f"{said}; the window was brought to the front for it, and stays there"
    assert again["error"] == said


async def test_focus_on_a_control_that_cannot_take_it_brings_nothing_forward(monkeypatch):
    """A control found only as a classic window has no way to take the focus here. The window came
    forward first (until 2026-12-12) and the answer was only "does not support focus"."""
    _fake_window(monkeypatch)
    label = {
        "type": "Text", "name": "Status", "automation_id": "", "class": "Static", "hwnd": 77,
        "enabled": True, "rect": [1, 2, 3, 4], "patterns": [], "native": True,
    }  # fmt: skip
    monkeypatch.setattr(td, "_inspect_retrying", lambda hwnd: {"elements": [label], "backend": "native"})
    monkeypatch.setattr(
        td.desktop, "require_operable", lambda *a: pytest.fail("asked the person to approve it")
    )
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: pytest.fail("took the foreground"))
    async with Client(build_server(Config())) as client:
        refused = await _ui(client, action="focus", name="Status")
    assert refused["error"].startswith("the control does not support focus: ")


# ------------------------------------------------------------------ window actions


def test_a_window_action_gives_way_before_the_person_is_asked(monkeypatch, clock):  # noqa: F811
    """window focus asked the person to allow the program first (until 2026-12-12): a dialog put
    before someone who is typing, for up to 40 s, and only then owner_active."""
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(desktop, "_require_windows", lambda: None)
    monkeypatch.setattr(desktop, "require_desktop", lambda: None)
    monkeypatch.setattr(desktop, "find_window", lambda _: {"hwnd": 6, "title": "app", "process": "app.exe"})
    monkeypatch.setattr(desktop, "quiet_window_action", lambda w, action: False)
    monkeypatch.setattr(desktop, "_window_act", lambda w, hwnd, action, *box: {"done": action})
    asked = []
    monkeypatch.setattr(desktop, "require_operable", lambda hwnd, what: asked.append(what))
    monkeypatch.setattr(presence, "_last_input_tick", lambda: int(clock[0] * 1000))  # typing all the time
    with pytest.raises(desktop.OwnerBusy, match="^owner_active: "):
        desktop.window_action("app", "focus")
    assert asked == []  # no dialog before someone who is typing
    _typed(monkeypatch, clock, 30)
    assert desktop.window_action("app", "focus") == {"done": "focus"} and asked == ["切到前台"]
    # allowed, and back at the keyboard while the dialog was open: the window stays where it is
    monkeypatch.setattr(desktop, "require_operable", lambda hwnd, what: _typed(monkeypatch, clock, 0.1))
    monkeypatch.setattr(desktop, "_window_act", lambda *a: pytest.fail("took the foreground"))
    with pytest.raises(desktop.OwnerBusy, match="^owner_active: "):
        desktop.window_action("app", "focus")
