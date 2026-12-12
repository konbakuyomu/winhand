"""Epic 004 / Issue 004, the second review of 2026-12-12: what the fixes of the first one left open.
An action judged "background" once, at its start, although the person may be asked to approve it for
40 s in between; a point looked at before the last wait instead of right before the click; a wait
that read a password manager's controls unasked; a menu's input claimed for a step that sent none; a
guard counted before it was on; and a picture taken for steps the person had just stopped.

The Windows parts are simulated here; test_windows_scenarios.py drives the real thing.
"""

from __future__ import annotations

import threading
import types

import pytest
from fastmcp.client import Client
from test_no_silent_foreground import _typed, _typing, clock  # noqa: F401 - the fixture
from test_review_round4 import _control, _fake_window, _snapshot

from winhand import approvals, desktop, ocr, presence, uia
from winhand import tools_desktop as td
from winhand.config import Config
from winhand.server import build_server


async def _ui(client, **arguments):
    return (
        await client.call_tool("ui", {"window": "app", "verify_wait_s": 0, **arguments})
    ).structured_content


# ------------------------------------------------------------------ judged again, not once


def _window_action(monkeypatch, quiet):
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(desktop, "_require_windows", lambda: None)
    monkeypatch.setattr(desktop, "find_window", lambda _: {"hwnd": 6, "title": "app", "process": "app.exe"})
    monkeypatch.setattr(desktop, "quiet_window_action", lambda w, action: quiet[0])
    done = []
    monkeypatch.setattr(desktop, "_window_act", lambda w, hwnd, action, *box: done.append(action) or {})
    return done


def test_a_window_they_switched_to_while_they_were_asked_is_not_minimized_under_them(monkeypatch, clock):  # noqa: F811
    """Minimizing a window behind the person's waits for nobody. It was judged before the approval
    dialog only: by the time they had answered, the window could be the one they work in."""
    quiet = [True]
    done = _window_action(monkeypatch, quiet)
    _typing(monkeypatch, clock)

    def asked(hwnd, what):
        quiet[0] = False  # they clicked "allow" and went on in this very window

    monkeypatch.setattr(desktop, "require_operable", asked)
    with pytest.raises(desktop.OwnerBusy, match="^owner_active: .*nothing was done \\(window minimize\\)"):
        desktop.window_action("app", "minimize")
    assert done == []
    monkeypatch.setattr(desktop, "require_operable", lambda hwnd, what: None)
    quiet[0] = True
    desktop.window_action("app", "minimize")  # still behind theirs: goes on while they type
    assert done == ["minimize"]


@pytest.mark.parametrize(
    "order,below",
    [
        ([9, 5, 6], True),  # the person's window 5, then window 6: below it
        ([6, 9, 5], False),
        ([5, 9], False),  # 6 is not among the windows at all: unknown is not below (it was)
        ([6], False),
        ([], False),
    ],
)
def test_below_means_both_windows_were_seen_in_that_order(monkeypatch, order, below):
    seen = []

    def enum(each, _):
        for hwnd in order:
            seen.append(hwnd)
            if not each(hwnd, 0):
                break

    monkeypatch.setattr(desktop, "WNDENUMPROC", lambda fn: fn, raising=False)  # defined on Windows only
    monkeypatch.setattr(desktop, "user32", types.SimpleNamespace(EnumWindows=enum), raising=False)
    assert desktop._below(6, 5) is below
    assert seen == order[: order.index(6) + 1] if below else True  # stops once both are known


async def test_a_control_is_not_worked_in_the_window_they_switched_to_meanwhile(monkeypatch, clock):  # noqa: F811
    """A background action when it began: the window was behind theirs. They brought it forward
    while its controls were read, and the value was set under their hands (judged once, at the
    start, until the second review)."""
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    behind = [True]
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: behind[0])
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: not behind[0])
    read = _snapshot([_control("姓名", "Edit", patterns=["Value"])])
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    acts = []
    monkeypatch.setattr(uia, "act", lambda *a, **k: acts.append(a[1]) or "value set")
    _typing(monkeypatch, clock)

    def slow(hwnd, timeout=uia.TIMEOUT_S):
        behind[0] = switched[0]
        return read(hwnd)

    monkeypatch.setattr(uia, "snapshot", slow)
    async with Client(build_server(Config())) as client:
        switched = [True]  # they stay where they were: done while they type
        assert (await _ui(client, action="set_value", name="姓名", value="x"))["done"] == "value set"
        switched[0] = False  # they switch to this window while it is read
        busy = await _ui(client, action="set_value", name="姓名", value="y")
    assert busy["error"].startswith("owner_active: ") and acts == ["set_value"]


# ------------------------------------------------------------------ right before the input goes out


@pytest.fixture
def typing_desk(monkeypatch):
    """desktop.input_action with Windows taken out: what it would send is in `sent`."""
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    for name in ("_require_windows", "_dpi_aware", "require_desktop"):
        monkeypatch.setattr(desktop, name, lambda: None)
    monkeypatch.setattr(desktop, "to_screen", lambda x, y, coordinates: (int(x), int(y)))
    monkeypatch.setattr(desktop, "_check_target", lambda *a: None)
    monkeypatch.setattr(desktop, "_title", lambda hwnd: "app", raising=False)
    monkeypatch.setattr(desktop, "time", types.SimpleNamespace(sleep=lambda s: None))
    monkeypatch.setattr(
        desktop, "user32", types.SimpleNamespace(GetForegroundWindow=lambda: 11), raising=False
    )
    sent = []
    monkeypatch.setattr(desktop, "_act", lambda action, point, *rest: sent.append((action, point)))
    return sent


def test_a_click_is_held_back_when_another_window_lies_there_by_now(monkeypatch, clock, typing_desk):  # noqa: F811
    """The caller looked at the point, then input_action waited for the person and for their
    approval: the click went out on whatever lay there after that."""
    at = [11]
    monkeypatch.setattr(desktop, "belongs_at", lambda x, y, top: at[0] == top)
    _typed(monkeypatch, clock, 30)
    assert desktop.input_action("click", 5, 6, coordinates="screen", expect=11)["action"] == "click"
    monkeypatch.setattr(desktop, "_check_target", lambda *a: at.__setitem__(0, 12))  # meanwhile
    with pytest.raises(desktop.DesktopError, match="^another window is at \\(5, 6\\) now.*nothing was sent"):
        desktop.input_action("click", 5, 6, coordinates="screen", expect=11)
    assert typing_desk == [("click", (5, 6))]
    desktop.input_action("click", 5, 6, coordinates="screen")  # no window named: as before
    assert len(typing_desk) == 2


def test_the_stop_keys_pressed_while_input_was_approved_hold_it_back(monkeypatch, clock, typing_desk):  # noqa: F811
    """input_action checked them once, at its start: pressed while the person was asked to allow
    the program under the pointer, they did not stop the click."""
    _typed(monkeypatch, clock, 30)
    monkeypatch.setattr(desktop, "_check_target", lambda *a: presence.stop_pressed())
    with pytest.raises(desktop.OwnerStopped, match="nothing was sent \\(input click\\)"):
        desktop.input_action("click", 5, 6, coordinates="screen")
    presence.resume()
    monkeypatch.setattr(desktop, "_check_target", lambda *a: _typed(monkeypatch, clock, 0.1))
    with pytest.raises(desktop.OwnerBusy, match="^owner_active: .*nothing was sent \\(input keys\\)"):
        desktop.input_action("keys", keys="ctrl+s")  # back at the keyboard while they were asked
    assert typing_desk == []


async def test_a_ui_click_names_its_window_to_the_last_check(monkeypatch, clock):  # noqa: F811
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    _typed(monkeypatch, clock, 30)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("设置项", "Group", patterns=[])]))
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: {})
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: True)
    clicks = []
    monkeypatch.setattr(td.desktop, "input_action", lambda *a, **k: clicks.append((a, k)) or {})
    async with Client(build_server(Config())) as client:
        assert (await _ui(client, action="click", name="设置项"))["done"] == "clicked at (2, 4)"
    assert clicks == [(("click", 2, 4), {"coordinates": "screen", "expect": 11})]


def test_an_ocr_click_gives_way_before_it_shows_a_minimized_window(monkeypatch, clock):  # noqa: F811
    """Looking for the text shows a minimized window for a moment (desktop.peek). It was looked
    for first, and only then came owner_active."""
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(desktop, "find_window", lambda _: {"hwnd": 11, "title": "app", "process": "a.exe"})
    monkeypatch.setattr(ocr, "find", lambda *a, **k: pytest.fail("showed the window to look for the text"))
    _typing(monkeypatch, clock)
    with pytest.raises(desktop.OwnerBusy, match="^owner_active: .*ocr click"):
        ocr.act("click", "OK", window="app")

    _typed(monkeypatch, clock, 30)
    monkeypatch.setattr(ocr, "find", lambda *a, **k: {"matches": [{"text": "OK", "center": [5, 5]}]})
    monkeypatch.setattr(desktop, "require_operable", lambda hwnd, what: None)
    monkeypatch.setattr(desktop, "window_action", lambda *a, **k: {})
    monkeypatch.setattr(desktop, "root_window_at", lambda x, y: 11)
    clicks = []
    monkeypatch.setattr(desktop, "input_action", lambda *a, **k: clicks.append((a, k)) or {})
    ocr.act("click", "OK", window="app")
    assert clicks == [(("click", 5, 5), {"coordinates": "screen", "expect": 11})]  # and the last check


# ------------------------------------------------------------------ a password manager's controls


def test_the_dialog_for_a_password_manager_says_what_it_is_asked_for(monkeypatch):
    monkeypatch.setattr(approvals, "PROTECTED_EXES", {"keepass.exe"})
    monkeypatch.setattr(
        desktop, "app_of", lambda hwnd: approvals.App("keepass.exe", "KeePass", "db", 1, False)
    )
    monkeypatch.setattr(approvals, "status", lambda exe, console=False: "session")
    asked = []
    monkeypatch.setattr(approvals, "check", lambda app, what: asked.append(what))
    window = {"hwnd": 11, "process": "KeePass.exe"}
    desktop.require_capture(window)
    desktop.require_capture(window, "读取控件（为了 set_value）")
    desktop.require_capture({"hwnd": 12, "process": "notepad.exe"}, "读取控件")  # not asked for others
    assert asked == ["截图", "读取控件（为了 set_value）"]


async def test_waiting_for_a_control_of_a_password_manager_asks_first(monkeypatch, clock):  # noqa: F811
    """ui wait, alone and as a step, read the controls and answered with the one it waited for:
    unasked, where inspect and every action ask."""
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    _typed(monkeypatch, clock, 30)
    asked = []

    def capture(w, what):
        asked.append(what)
        raise approvals.NotOperable("这是密码管理器，要用请让电脑前的人放开一次。")

    monkeypatch.setattr(td.desktop, "require_capture", capture)
    monkeypatch.setattr(uia, "snapshot", lambda *a, **k: pytest.fail("read the controls"))
    monkeypatch.setattr(
        td.desktop, "screenshot", lambda *a, **k: pytest.fail("took a picture after the refusal")
    )
    async with Client(build_server(Config())) as client:
        alone = await _ui(client, action="wait", name="主密码", state="exists", timeout_s=1)
        steps = [{"action": "wait", "name": "主密码"}]
        step = (await client.call_tool("ui", {"window": "app", "steps": steps})).structured_content
    assert alone["error"].startswith("这是密码管理器") and asked == ["读取控件（等待控件状态）"] * 2
    assert step["steps"][0]["error"].startswith("这是密码管理器")
    assert step["screenshot"].startswith("no picture: the steps ended because the person")


def test_a_wait_asks_once_for_a_window_it_keeps_reading(monkeypatch):
    window = {"hwnd": 11, "title": "app", "process": "app.exe"}
    monkeypatch.setattr(td.desktop, "find_window", lambda _: window)
    asked = []
    monkeypatch.setattr(td.desktop, "require_capture", lambda w, what: asked.append(w["hwnd"]))
    readings = iter([[], [], [{"type": "Button", "name": "下一步", "enabled": True}]])
    monkeypatch.setattr(td, "WAIT_POLL_S", 0)
    out = td.wait_control("app", "下一步", None, None, "exists", 5, inspect=lambda hwnd: next(readings))
    assert out["matched"] is True and asked == [11]


# ------------------------------------------------------------------ the menu's input, when there was any


def _menu_window(monkeypatch, act):
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: True)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: False)  # the person's own window
    monkeypatch.setattr(
        uia, "snapshot", _snapshot([_control("文件(F)", "MenuItem", patterns=["ExpandCollapse"])])
    )
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    monkeypatch.setattr(uia, "act", act)


@pytest.mark.parametrize("outcome", ["refused", "no way"])
async def test_a_menu_step_that_did_nothing_claims_no_input(monkeypatch, clock, outcome):  # noqa: F811
    """Windows' own input for a menu is winhand's. The step claimed whatever arrived during it also
    when the menu was refused or offered no way: nothing was sent then, so that key was the
    person's, and the next action went on over them."""

    def act(element, verb, *a, **k):
        clock[0] += 0.2
        _typed(monkeypatch, clock, 0.1)  # a key during the step
        if outcome == "refused":
            raise uia.Refused("UI Automation: not in this state")
        return None

    _menu_window(monkeypatch, act)
    _typed(monkeypatch, clock, 30)
    async with Client(build_server(Config())) as client:
        failed = await _ui(client, action="expand", name="文件(F)")
        assert "error" in failed
        clock[0] += 0.2
        assert presence.owner_input_ago() == pytest.approx(0.3)  # theirs
        busy = await _ui(client, action="expand", name="文件(F)")
    assert busy["error"].startswith("owner_active: ")


@pytest.mark.parametrize(
    "step_s,typed_after_start_s,own",
    [
        (5.0, 2.999, True),  # a long step (the item opened a dialog): its first OWN_INPUT_MS
        (5.0, 3.001, False),  # not 3.5 s: the 500 ms tail is inside the cap (it came on top)
        (0.2, 0.699, True),  # a short one: until OURS_MS after it ended
        (0.2, 0.701, False),
    ],
)
def test_how_long_a_menu_steps_input_is_winhands(monkeypatch, clock, step_s, typed_after_start_s, own):  # noqa: F811
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    assert (presence.OWN_INPUT_MS, presence.OURS_MS) == (3000, 500)
    _typed(monkeypatch, clock, 30)
    with presence.acting("ui expand"):
        began = presence.mark()
        start = clock[0]
        clock[0] += step_s
        presence.own_input(began)
    clock[0] = max(clock[0], start + typed_after_start_s)
    _typed(monkeypatch, clock, clock[0] - (start + typed_after_start_s))
    assert (presence.owner_input_ago() is None) is own


# ------------------------------------------------------------------ the guard that never went on


class _Window:
    def __init__(self):
        self.style, self.disabled, self.fail = 0x100, False, False

    def GetAncestor(self, hwnd, flag):
        return 22

    def GetClassNameW(self, hwnd, buffer, size):
        buffer.value = "Chrome_WidgetWin_1"
        return 18

    def GetWindowLongPtrW(self, hwnd, index):
        return self.style

    def SetWindowLongPtrW(self, hwnd, index, style):
        self.style = style

    def EnableWindow(self, hwnd, enabled):
        if self.fail and not enabled:
            raise OSError("the window went away")
        previous, self.disabled = self.disabled, not enabled
        return previous


@pytest.fixture
def window(monkeypatch):
    fake = _Window()
    monkeypatch.setattr(desktop, "user32", fake, raising=False)
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(desktop, "_on_current_desktop", lambda hwnd: True)
    monkeypatch.setattr(desktop, "_held", {})
    return fake


def test_a_guard_that_failed_to_go_on_is_not_counted(window):
    """Counted before its changes were made: one that failed there was never released, and every
    later guard on the window took the count for a guard still on and did nothing at all."""
    window.fail = True
    broken = desktop.BackgroundGuard(11)
    with pytest.raises(OSError):
        broken.apply()
    assert window.style == 0x100 and not window.disabled  # what it had put on came off again
    assert desktop._held[22].count == 0
    broken.release()  # nothing to take off, and no harm
    window.fail = False
    guard = desktop.BackgroundGuard(11)
    guard.apply()
    assert window.style & desktop.WS_EX_NOACTIVATE and window.disabled  # the next one does go on
    guard.release()
    assert window.style == 0x100 and not window.disabled and desktop._held[22].count == 0


def test_the_ui_automation_call_releases_a_guard_that_failed(window, monkeypatch):
    window.fail = True
    monkeypatch.setattr(uia, "call", lambda *a, **k: pytest.fail("worked the control unguarded"))
    with pytest.raises(OSError):
        uia.act(object(), "invoke", hwnd=11)
    assert desktop._held[22].count == 0


def test_a_guard_does_not_wait_without_end_behind_a_window_that_hangs(window, monkeypatch):
    """The first guard's changes are sent to the window; one that hangs holds it there. The next
    action is told so."""
    monkeypatch.setattr(desktop, "GUARD_WAIT_S", 0.05)
    first = desktop.BackgroundGuard(11)
    first.apply()
    held = desktop._held[22]
    hung, let_go = threading.Event(), threading.Event()

    def hang():  # as a release whose EnableWindow never comes back
        with held.lock:
            hung.set()
            let_go.wait(5)

    thread = threading.Thread(target=hang)
    thread.start()
    assert hung.wait(5)
    with pytest.raises(desktop.DesktopError, match="^the window does not answer: .*nothing was done"):
        desktop.BackgroundGuard(11).apply()
    let_go.set()
    thread.join(5)
    assert held.count == 1
    first.release()
    assert held.count == 0 and window.style == 0x100


# ------------------------------------------------------------------ no picture after a refusal


@pytest.mark.parametrize(
    "refusal",
    [
        desktop.OwnerStopped("the person at this computer pressed the stop keys"),
        desktop.OwnerBusy("owner_active: the person at this computer is using the mouse"),
        approvals.NotOperable("这个程序没有放开"),
    ],
)
async def test_steps_the_person_ended_take_no_picture(monkeypatch, clock, refusal):  # noqa: F811
    """After the stop keys the picture was still taken: of a window in sight, and for a password
    manager's that meant a dialog asking the person who had just said stop."""
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    _typed(monkeypatch, clock, 30)

    def refuse(*a, **k):
        raise refusal

    monkeypatch.setattr(td, "_ui_act", refuse)
    monkeypatch.setattr(td.desktop, "screenshot", lambda *a, **k: pytest.fail("took a picture"))
    steps = [{"action": "invoke", "name": "保存"}, {"action": "invoke", "name": "关闭"}]
    async with Client(build_server(Config())) as client:
        out = (await client.call_tool("ui", {"window": "app", "steps": steps})).structured_content
    assert out["done"] == 0 and len(out["steps"]) == 1
    assert out["screenshot"].startswith("no picture: the steps ended because the person")


async def test_steps_that_failed_for_another_reason_still_end_with_a_picture(monkeypatch, clock):  # noqa: F811
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    _typed(monkeypatch, clock, 30)
    monkeypatch.setattr(uia, "snapshot", _snapshot([]))
    shots = []

    def shot(hwnd, *a, **k):
        shots.append(hwnd)
        raise desktop.DesktopError("no screen here")

    monkeypatch.setattr(td.desktop, "screenshot", shot)
    steps = [{"action": "invoke", "name": "保存"}]
    async with Client(build_server(Config())) as client:
        out = (await client.call_tool("ui", {"window": "app", "steps": steps})).structured_content
    assert out["steps"][0]["error"].startswith("no control matches") and shots == [11]
    assert out["screenshot"] == "no picture: no screen here"


# ------------------------------------------------------------------ ui focus


def _focusable(monkeypatch, front):
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: False)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("姓名", "Edit", patterns=["Value"])]))
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: front[0])


async def test_the_stop_keys_while_the_window_came_forward_leave_the_focus(monkeypatch, clock):  # noqa: F811
    front = [False]
    _focusable(monkeypatch, front)

    def forward(*a, **k):
        front[0] = True
        presence.stop_pressed()  # while it was brought forward
        return {}

    monkeypatch.setattr(td.desktop, "window_action", forward)
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("moved the focus after the stop keys"))
    _typed(monkeypatch, clock, 30)
    async with Client(build_server(Config())) as client:
        stopped = await _ui(client, action="focus", name="姓名")
    presence.resume()
    assert "the window was brought to the front, the control was not focused (ui focus)" in stopped["error"]


async def test_a_failed_focus_says_the_window_stays_in_front_only_while_it_does(monkeypatch, clock):  # noqa: F811
    front = [False]
    _focusable(monkeypatch, front)
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: front.__setitem__(0, True) or {})

    def act(*a, **k):
        front[0] = False  # the person took another window while the focus was tried
        raise desktop.DesktopError("UI Automation: the control cannot take the keyboard focus")

    monkeypatch.setattr(uia, "act", act)
    _typed(monkeypatch, clock, 30)
    async with Client(build_server(Config())) as client:
        failed = await _ui(client, action="focus", name="姓名")
    said = "UI Automation: the control cannot take the keyboard focus"
    assert failed["error"] == f"{said}; the window was brought to the front for it"
