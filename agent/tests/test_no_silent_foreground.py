"""Epic 004 / Issue 004: winhand never takes the foreground unasked. A ui action that has no
background way says BACKGROUND_UNAVAILABLE instead of falling back to a real click; while the person
uses the machine a foreground action answers owner_active within WAIT_S; bringing a window forward
sends no Alt and does not take a window the person switched to meanwhile; moving or minimizing an
ordinary window behind theirs waits for nobody.

The Windows parts are simulated here; test_windows_scenarios.py drives the real thing.
"""

from __future__ import annotations

import contextlib
import types
from ctypes import wintypes
from unittest.mock import Mock

import pytest
from fastmcp.client import Client
from test_review_round4 import _control, _fake_window, _snapshot

from winhand import desktop, presence, uia
from winhand import tools_desktop as td
from winhand.config import Config
from winhand.server import build_server


@pytest.fixture
def clock(monkeypatch):
    """A fake clock for presence: GetTickCount, monotonic and sleep move together."""
    now = [1000.0]
    fake = types.SimpleNamespace(monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(presence, "time", fake)
    monkeypatch.setattr(presence, "_wall", lambda: now[0])
    monkeypatch.setattr(presence, "_tick", lambda: int(now[0] * 1000) & 0xFFFFFFFF)
    monkeypatch.setattr(presence, "_ours", None)
    monkeypatch.setattr(presence, "_spans", [])
    monkeypatch.setattr(presence, "_stopped", None)
    return now


def _typing(monkeypatch, clock):
    """The person types all the time."""
    monkeypatch.setattr(presence, "_last_input_tick", lambda: int(clock[0] * 1000))


def _typed(monkeypatch, clock, seconds_ago):
    tick = int((clock[0] - seconds_ago) * 1000)
    monkeypatch.setattr(presence, "_last_input_tick", lambda: tick)


@contextlib.contextmanager
def _menu_step():
    """As _ui_act does around a menu control: the step, and once it worked its input claimed."""
    began = presence.mark()
    yield
    presence.own_input(began)


# ------------------------------------------------------------------ owner_active, and waiting on request


def test_a_foreground_action_answers_owner_active_within_two_seconds(monkeypatch, clock):
    _typing(monkeypatch, clock)
    began = clock[0]
    with pytest.raises(
        desktop.OwnerBusy, match="^owner_active: .*nothing was done \\(input click\\)"
    ) as busy:
        presence.before("input click")
    assert presence.WAIT_S == 2.0 and clock[0] - began == pytest.approx(presence.WAIT_S, abs=0.3)
    assert "state='owner_idle'" in str(busy.value)  # how to wait instead of retrying


def test_waiting_for_the_person_is_asked_for(monkeypatch, clock):
    _typed(monkeypatch, clock, 1.0)
    done = presence.wait_idle(30)
    assert done["matched"] is True and done["state"] == "owner_idle"
    assert done["waited_s"] == pytest.approx(presence.IDLE_S - 1.0, abs=0.3)
    _typing(monkeypatch, clock)
    still = presence.wait_idle(3)
    assert still["matched"] is False and still["waited_s"] == pytest.approx(3, abs=0.3)
    assert still["last_input_s_ago"] == 0 and "call again" in still["note"]
    began = clock[0]
    presence.wait_idle(999)  # one call never waits longer than a client lets a call take
    assert clock[0] - began == pytest.approx(presence.IDLE_WAIT_S, abs=0.3)


def test_waiting_ends_at_once_when_stopped_or_not_yielding(monkeypatch, clock, winhand_home):
    _typing(monkeypatch, clock)
    presence.stop_pressed()
    began = clock[0]
    stopped = presence.wait_idle(30)
    assert stopped["matched"] is False and "Ctrl+Alt+Shift+Backspace" in stopped["note"]
    assert clock[0] == began
    presence.resume()
    winhand_home.mkdir(parents=True, exist_ok=True)
    (winhand_home / "config.toml").write_text("[desktop]\nyield_to_owner = false\n", encoding="utf-8")
    assert presence.wait_idle(30)["matched"] is True and clock[0] == began


async def test_the_window_tool_waits_for_the_person_without_a_target(monkeypatch):
    monkeypatch.setattr(td.presence, "wait_idle", lambda timeout_s: {"matched": True, "asked": timeout_s})
    async with Client(build_server(Config())) as client:
        done = (
            await client.call_tool("window", {"action": "wait", "state": "owner_idle", "timeout_s": 30})
        ).structured_content
        needs = (await client.call_tool("window", {"action": "wait"})).structured_content
    assert done == {"matched": True, "asked": 30} and "give target" in needs["error"]


def test_input_windows_sends_for_a_foreground_ui_action_is_not_the_persons(monkeypatch, clock):
    """CI run 48840103109: Windows opens a classic menu with real input of its own. Taken for the
    person's, it made the next action answer owner_active."""
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    _typed(monkeypatch, clock, 30)
    with presence.acting("ui expand"):  # the person was idle: it goes on
        with _menu_step():
            clock[0] += 0.2
            _typed(monkeypatch, clock, 0.1)  # Windows' input for the menu arrives during the step
            clock[0] += 0.1
    clock[0] += 0.3  # read back, replied; the next action comes at once
    assert presence.owner_input_ago() is None
    assert presence.before("ui invoke") == {}
    clock[0] += 1.0
    _typed(monkeypatch, clock, 0.2)  # this one is the person
    assert presence.owner_input_ago() == pytest.approx(0.2)


def test_input_during_a_background_action_stays_the_persons(monkeypatch, clock):
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    for around in (lambda: presence.acting("ui invoke", background=True), contextlib.nullcontext):
        _typed(monkeypatch, clock, 30)
        with around(), _menu_step():
            clock[0] += 0.2
            _typed(monkeypatch, clock, 0.1)  # the person typed in their own window meanwhile
        assert presence.owner_input_ago() == pytest.approx(0.1), around
        clock[0] += 100
    # a foreground step inside a background action (steps: keys after a background invoke) did wait
    with presence.acting("ui steps", background=True), presence.acting("ui step 2 expand"):
        with _menu_step():
            clock[0] += 0.2
            _typed(monkeypatch, clock, 0.1)
    assert presence.owner_input_ago() is None


def test_many_steps_do_not_forget_the_input_of_an_earlier_one(monkeypatch, clock):
    """Kept by age, not by count: the menu's input is still winhand's after a dozen quiet steps."""
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    _typed(monkeypatch, clock, 30)
    with presence.acting("ui expand"), _menu_step():
        clock[0] += 0.1
        _typed(monkeypatch, clock, 0.05)
    for _ in range(12):
        clock[0] += 0.2
        with presence.acting("ui set_value"), _menu_step():
            clock[0] += 0.05
    assert presence.owner_input_ago() is None  # 3 s after the menu's input, nothing since
    clock[0] += 200
    with presence.dialog():
        clock[0] += 1
    assert len(presence._spans) == 1  # the old spans went


# ------------------------------------------------------------------ ui: no real click unasked


def _no_real_input(monkeypatch):
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: pytest.fail("took the foreground"))
    monkeypatch.setattr(td.desktop, "input_action", lambda *a, **k: pytest.fail("used the real mouse"))
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("no pattern to call"))


@pytest.mark.parametrize("action", ["invoke", "toggle", "select"])
async def test_a_control_without_a_background_way_is_refused(monkeypatch, action):
    _fake_window(monkeypatch)
    _no_real_input(monkeypatch)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("设置项", "Group", patterns=["ScrollItem"])]))
    async with Client(build_server(Config())) as client:
        refused = (
            await client.call_tool("ui", {"window": "app", "action": action, "name": "设置项"})
        ).structured_content
    assert refused["error"].startswith(f"BACKGROUND_UNAVAILABLE: this control cannot be used by {action}")
    assert "nothing was done" in refused["error"] and "it offers ScrollItem" in refused["error"]
    assert "ui(action='click'" in refused["error"]  # the real mouse is the caller's to choose


async def test_steps_stop_at_a_control_without_a_background_way(monkeypatch):
    _fake_window(monkeypatch)
    _no_real_input(monkeypatch)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("设置项", "Group", patterns=[])]))
    monkeypatch.setattr(td.desktop, "screenshot", lambda *a, **k: (b"\x89PNG", "png", {"width": 1}))
    steps = [{"action": "invoke", "name": "设置项"}, {"action": "invoke", "name": "设置项"}]
    async with Client(build_server(Config())) as client:
        out = (await client.call_tool("ui", {"window": "app", "steps": steps})).structured_content
    assert [s["step"] for s in out["steps"]] == [1] and "step 1 failed" in out["stopped"]
    assert out["steps"][0]["error"].startswith("BACKGROUND_UNAVAILABLE: ")
    assert "no control pattern" in out["steps"][0]["error"]


@pytest.mark.parametrize("in_front", [False, True])
async def test_a_classic_menu_of_a_window_behind_says_why_it_was_refused(monkeypatch, in_front):
    """CI run 48840103109: UI Automation refuses a classic menu of a window that is not in front
    (and sends nothing); in front Windows works it with real input. The refusal says what to do."""
    _fake_window(monkeypatch)
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: pytest.fail("took the foreground"))
    monkeypatch.setattr(td.desktop, "input_action", lambda *a, **k: pytest.fail("used the real mouse"))
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: in_front)
    menu = _control("文件(F)", "MenuItem", patterns=["ExpandCollapse"])
    button = _control("更多", "Button", patterns=["ExpandCollapse"])
    monkeypatch.setattr(uia, "snapshot", _snapshot([menu, button]))

    def refuse(*a, **k):
        raise uia.explain(OSError(-2146233079, "invalid operation"))  # 0x80131509

    monkeypatch.setattr(uia, "act", refuse)
    async with Client(build_server(Config())) as client:

        async def expand(name):
            reply = await client.call_tool("ui", {"window": "app", "action": "expand", "name": name})
            return reply.structured_content["error"]

        on_menu, on_button = await expand("文件(F)"), await expand("更多")
    plain = "UI Automation: the control refused this operation in its current state"
    assert on_button == plain  # only menus are known to need the window in front
    if in_front:
        assert on_menu == plain
    else:
        assert on_menu.startswith("BACKGROUND_UNAVAILABLE: the menu item refused expand")
        assert "its window is not in front" in on_menu and "the likely reason" in on_menu
        assert "Nothing was done" in on_menu and "window(action='focus')" in on_menu and plain in on_menu
        assert "does not offer expand" in on_menu  # the code only says "not in this state"


async def test_click_is_still_the_real_mouse(monkeypatch):
    _fake_window(monkeypatch)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("设置项", "Group", patterns=[])]))
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    focused, clicks = [], []
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: focused.append(a) or {})
    monkeypatch.setattr(td.desktop, "input_action", lambda *a, **k: clicks.append(a) or {})
    front = iter([False, True])  # behind before, in front after
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: next(front))
    async with Client(build_server(Config())) as client:
        done = (
            await client.call_tool(
                "ui", {"window": "app", "action": "click", "name": "设置项", "verify_wait_s": 0}
            )
        ).structured_content
    assert focused == [(11, "focus")] and clicks == [("click", 2, 4)]
    assert done["done"] == "clicked at (2, 4); the window was brought to the front for it"


@pytest.mark.parametrize(
    "refusal",
    [
        desktop.OwnerBusy("owner_active: the person at this computer is using the mouse or keyboard"),
        desktop.OwnerStopped("the person at this computer pressed the stop keys"),
        desktop.DesktopUnavailable("locked"),
    ],
)
async def test_click_does_not_go_on_when_the_window_may_not_come_forward(monkeypatch, refusal):
    """Until 2026-12-12 every failure to bring the window forward was passed over and the click went
    on to wait for the person a second time."""
    _fake_window(monkeypatch)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("设置项", "Group", patterns=[])]))

    def focus(*args, **kwargs):
        raise refusal

    monkeypatch.setattr(td.desktop, "window_action", focus)
    monkeypatch.setattr(td.desktop, "input_action", lambda *a, **k: pytest.fail("clicked all the same"))
    async with Client(build_server(Config())) as client:
        out = (
            await client.call_tool("ui", {"window": "app", "action": "click", "name": "设置项"})
        ).structured_content
    assert out["error"] == str(refusal)


async def test_real_mouse_and_keyboard_steps_are_never_background(monkeypatch):
    window = _fake_window(monkeypatch)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: w is window)
    monkeypatch.setattr(td, "_ui_act", lambda w, action, **kw: {"done": action})
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: {})
    monkeypatch.setattr(td.desktop, "input_action", lambda *a, **k: {"foreground": "app"})
    monkeypatch.setattr(td.desktop, "screenshot", lambda *a, **k: (b"\x89PNG", "png", {"width": 1}))
    asked = []

    @contextlib.contextmanager
    def acting(what, background=False):
        asked.append((what, background))
        yield {}

    monkeypatch.setattr(td.presence, "acting", acting)
    steps = [
        {"action": "invoke", "name": "OK"},
        {"action": "click", "name": "OK"},
        {"action": "keys", "value": "ctrl+s"},
        {"action": "type", "value": "hello"},
        {"action": "set_value", "name": "OK", "value": "x"},
    ]
    async with Client(build_server(Config())) as client:
        await client.call_tool("ui", {"window": "app", "action": "click", "name": "OK"})
        await client.call_tool("ui", {"window": "app", "steps": steps})
    assert asked == [
        ("ui click", False),
        ("ui step 1 invoke", True),
        ("ui step 2 click", False),
        ("ui step 3 keys", False),
        ("ui step 4 type", False),
        ("ui step 5 set_value", True),
    ]


# ------------------------------------------------------------------ bringing a window forward


class _Desk:
    """user32 as _force_foreground uses it. Windows: 5 is in front, 6 the target, 7 a dialog of 6,
    8 a third program's. `after` is what comes to the front at SetForegroundWindow, `switched`
    at SwitchToThisWindow."""

    owners = {7: 6}

    def __init__(self, front=5, after=6, switched=6, iconic=False, between=0):
        self.front, self.after, self.switched, self.iconic = front, after, switched, iconic
        self.between = between  # how often Windows reports no window in front after SetForegroundWindow
        self.calls: list[str] = []
        self.slept: list[float] = []
        self.AttachThreadInput = Mock()
        self.BringWindowToTop = Mock()

    def GetForegroundWindow(self):
        if self.between and self.calls and self.calls[-1] == "set":
            self.between -= 1
            return None  # one window is handing over to another
        return self.front

    def IsIconic(self, hwnd):
        return self.iconic

    def ShowWindow(self, hwnd, how):
        self.calls.append(f"show {how}")

    def GetWindowThreadProcessId(self, hwnd, pid):
        return 100 + int(getattr(hwnd, "value", hwnd))

    def GetAncestor(self, hwnd, flag):
        return self.owners.get(hwnd.value, hwnd.value)

    def SetForegroundWindow(self, hwnd):
        self.calls.append("set")
        self.front = self.after

    def SwitchToThisWindow(self, hwnd, alt_tab):
        self.calls.append("switch")
        self.front = self.switched


@pytest.fixture
def desk(monkeypatch):
    def use(**kwargs):
        fake = _Desk(**kwargs)
        monkeypatch.setattr(desktop, "IS_WINDOWS", True)
        monkeypatch.setattr(desktop, "user32", fake, raising=False)
        monkeypatch.setattr(desktop, "kernel32", Mock(GetCurrentThreadId=Mock(return_value=1)), raising=False)
        now = [0.0]
        clock = types.SimpleNamespace(
            sleep=lambda s: now.__setitem__(0, now[0] + s) or fake.slept.append(s), monotonic=lambda: now[0]
        )
        monkeypatch.setattr(desktop, "time", clock)
        monkeypatch.setattr(desktop, "_unlock_foreground", lambda: fake.calls.append("key"))
        return fake

    return use


@pytest.mark.parametrize("handle", [6, wintypes.HWND(6)])
def test_a_window_that_came_forward_is_reported_so(desk, handle):
    """Until 2026-12-12 the handle object was compared with the number Windows returns: never equal,
    so window focus always switched a second time and then said Windows had refused (23 of 23 calls
    in the owner's logs ended in an error)."""
    fake = desk()
    assert desktop._force_foreground(handle) is True
    assert fake.calls == ["key", "set"]  # no second switch


def test_a_window_already_in_front_gets_no_key(desk):
    fake = desk(front=6)
    assert desktop._force_foreground(wintypes.HWND(6)) is True and fake.calls == []


def test_a_second_switch_only_while_the_same_window_is_still_in_front(desk):
    fake = desk(after=5)  # Windows did not let go of the foreground
    assert desktop._force_foreground(6) is True and fake.calls == ["key", "set", "switch"]
    fake = desk(after=5, switched=5)
    assert desktop._force_foreground(6) is False  # refused twice: the caller says so


def test_a_window_the_person_switched_to_meanwhile_stays_in_front(desk):
    fake = desk(after=8)  # a third window came to the front in those 150 ms
    with pytest.raises(desktop.OwnerBusy, match="^owner_active: another window came to the front"):
        desktop._force_foreground(6)
    assert fake.calls == ["key", "set"] and fake.front == 8  # not forced a second time


def test_the_moment_between_two_windows_is_waited_out(desk):
    """While one window hands over to another Windows reports none in front. Taken for "nobody in
    front" (until 2026-12-12) the target was forced forward over the window the person was
    switching to."""
    fake = desk(after=8, between=3)
    with pytest.raises(desktop.OwnerBusy, match="^owner_active: another window came to the front"):
        desktop._force_foreground(6)
    assert fake.calls == ["key", "set"] and fake.front == 8  # not forced a second time
    fake = desk(after=6, between=2)  # the target itself, a moment later
    assert desktop._force_foreground(6) is True and fake.calls == ["key", "set"]
    fake = desk(after=None)  # still none after the wait: nobody holds the foreground
    assert desktop._force_foreground(6) is True and fake.calls == ["key", "set", "switch"]
    assert 0.25 <= sum(fake.slept) - 0.15 - 0.2 <= 0.35  # waited about 0.3 s for a window to show


def test_the_targets_own_dialog_coming_forward_is_not_the_person(desk):
    fake = desk(after=7, switched=7)  # the target is disabled behind its modal dialog
    assert desktop._force_foreground(6) is False and fake.calls == ["key", "set", "switch"]


def test_a_minimized_window_is_restored_first(desk):
    fake = desk(iconic=True)
    assert desktop._force_foreground(6) is True and fake.calls == ["show 9", "key", "set"]


def test_the_mark_on_winhands_own_key_is_this_process_and_never_zero():
    assert 0 < presence.TAG <= 0xFFFFFFFF and presence.TAG & 1


# ------------------------------------------------------------------ window: move and minimize


class _Shell:
    """user32 as quiet_window_action uses it: 5 is in front, 7 a dialog of 6, 9 topmost."""

    owners = {7: 6}

    def __init__(self, front=5, minimized=(), maximized=(), order=(5, 6, 7, 9)):
        self.front, self.minimized, self.maximized = front, set(minimized), set(maximized)
        self.order = order  # front to back

    def EnumWindows(self, each, _):
        for hwnd in self.order:
            if not each(hwnd, 0):
                return False
        return True

    def GetForegroundWindow(self):
        return self.front

    def GetAncestor(self, hwnd, flag):
        return self.owners.get(hwnd.value, hwnd.value)

    def GetWindowLongPtrW(self, hwnd, index):
        assert index == desktop.GWL_EXSTYLE
        return desktop.WS_EX_TOPMOST | 0x100 if hwnd.value == 9 else 0x100

    def IsIconic(self, hwnd):
        return hwnd.value in self.minimized

    def IsZoomed(self, hwnd):
        return hwnd.value in self.maximized


@pytest.mark.parametrize(
    "hwnd,action,shell,expected",
    [
        (6, "move", {}, True),  # an ordinary window behind the person's
        (6, "minimize", {}, True),
        (6, "minimize", {"maximized": [6]}, True),
        (6, "move", {"front": None}, True),  # nothing in front
        (6, "move", {"order": (6, 5)}, False),  # not topmost, yet above theirs: moved, it would cover it
        (6, "minimize", {"order": (6, 5)}, True),  # taking it away covers nothing
        (6, "move", {"order": (8, 9)}, False),  # neither is among the windows: unknown is not below
        (5, "move", {}, False),  # the window the person is in
        (5, "minimize", {}, False),
        (6, "move", {"front": 7}, False),  # the person is in its dialog
        (7, "minimize", {"front": 6}, False),  # a dialog of the window the person is in
        (9, "move", {}, False),  # topmost: it lies over theirs wherever it goes
        (9, "minimize", {}, False),
        (6, "move", {"minimized": [6]}, False),  # restores it first: goes with restore
        (6, "move", {"maximized": [6]}, False),
        (6, "restore", {}, False),
        (6, "maximize", {}, False),
        (6, "close", {}, False),  # may open a save dialog in front
        (6, "focus", {}, False),
    ],
)
def test_only_moving_or_minimizing_an_ordinary_window_behind_is_quiet(
    monkeypatch, hwnd, action, shell, expected
):
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(desktop, "WNDENUMPROC", lambda fn: fn, raising=False)  # defined on Windows only
    monkeypatch.setattr(desktop, "user32", _Shell(**shell), raising=False)
    assert desktop.quiet_window_action({"hwnd": hwnd}, action) is expected


def test_no_window_action_is_quiet_off_windows(monkeypatch):
    monkeypatch.setattr(desktop, "IS_WINDOWS", False)
    assert desktop.quiet_window_action({"hwnd": 6}, "move") is False


@pytest.mark.parametrize("quiet", [True, False])
def test_window_actions_tell_presence_whether_they_wait(monkeypatch, quiet):
    window = {"hwnd": 6, "title": "app", "process": "app.exe", "pid": 9, "class": "Edit"}
    monkeypatch.setattr(desktop, "_require_windows", lambda: None)
    monkeypatch.setattr(desktop, "find_window", lambda _: window)
    monkeypatch.setattr(desktop, "require_operable", lambda hwnd, what: None)
    monkeypatch.setattr(desktop, "quiet_window_action", lambda w, action: quiet and w is window)
    monkeypatch.setattr(desktop, "_window_act", lambda w, hwnd, action, *box: {"done": action})
    asked = []

    @contextlib.contextmanager
    def acting(what, background=False):
        asked.append((what, background))
        yield {}

    monkeypatch.setattr(presence, "acting", acting)
    assert desktop.window_action("app", "move", left=10) == {"done": "move"}
    assert asked == [("window move", quiet)]
