"""Epic 004 / Issue 004, the fifth review of 2026-12-12: two gaps the fixes of the fourth one left.
Modifiers held for a click are keys, and keys go to the window in front: only the window under the
point had been looked at. And the dialog that asks the person to allow a program, which stays on
top and takes the keyboard, could open while they were typing (an action in the background waits
for nobody) or right after the stop keys (text typed at a point, once its click had brought another
program forward).

The Windows parts are simulated here; test_windows_scenarios.py drives the real thing.
"""

from __future__ import annotations

import contextlib
import threading
import time
from concurrent.futures import Future

import pytest
from test_approvals import fresh  # noqa: F401 - the fixture: nothing allowed or refused yet
from test_no_silent_foreground import _typed, _typing, clock  # noqa: F401 - the fixture
from test_review_1212_second import window as guarded_window  # noqa: F401 - the fixture
from test_review_1212_third import _Element, _uia_thread, desk  # noqa: F401 - the fixture

from winhand import approvals, desktop, presence, secret_prompt, uia
from winhand import tools_desktop as td
from winhand.approvals import App

# ------------------------------------------------------------------ modifiers held for a click


@pytest.fixture
def keys(monkeypatch, desk):  # noqa: F811
    """The desk, with the modifier keys winhand presses and lets go listed in `sent` as well."""
    monkeypatch.setattr(desktop, "_key", lambda code, up=False: ("up" if up else "down", code))
    monkeypatch.setattr(desktop, "_send", lambda *events: desk.sent.append(events))
    return desk


@pytest.mark.parametrize(
    "call,windows",
    [
        (("click", (5, 6), None, None, None, [0x11]), [21, 11]),  # the point, then the window in front
        (("scroll", (5, 6), None, None, None, [0x10, 0x12]), [21, 11]),
        (("drag", (5, 6), (7, 8), None, None, [0x5B]), [21, 21, 1, 11]),  # the Windows key: the shell too
        (("click", (5, 6), None, None, None, []), [21]),
    ],
)
def test_modifiers_held_for_a_click_go_to_the_window_in_front(desk, call, windows):  # noqa: F811
    desk.at = 21
    assert desktop._check_target(*call) == windows == desktop._receivers(*call)
    assert desk.asked == windows


def test_a_click_with_modifiers_is_not_sent_past_a_window_in_front_that_is_not_allowed(
    monkeypatch,
    clock,  # noqa: F811
    keys,
):
    """Window 11 is allowed and shows at the point; window 12 is in front and is not. Ctrl went
    down in 12 before the click went to 11: only the window at the point had been looked at."""
    _typed(monkeypatch, clock, 30)
    keys.front, keys.refused = 12, {12}
    with pytest.raises(approvals.NotOperable):
        desktop.input_action("click", 5, 6, coordinates="screen", modifiers=["ctrl"])
    assert keys.sent == [] and keys.asked == [11, 12]  # neither the key nor the click


def test_a_click_with_modifiers_goes_out_once_the_window_in_front_is_allowed(monkeypatch, clock, keys):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    keys.front = 12
    done = desktop.input_action("click", 5, 6, coordinates="screen", modifiers="ctrl+win")
    assert done["modifiers"] == "ctrl+win" and keys.asked == [11, 1, 12]  # the point, the shell, the front
    assert keys.sent == [
        (("down", 0x11), ("down", 0x5B)),
        ("click", (5, 6)),
        (("up", 0x5B), ("up", 0x11)),
    ]


def test_a_click_with_modifiers_for_a_named_window_still_goes_by_the_window_at_the_point(
    monkeypatch,
    clock,  # noqa: F811
    keys,
):
    _typed(monkeypatch, clock, 30)
    assert desktop.input_action("click", 5, 6, window="app", modifiers="shift")["modifiers"] == "shift"
    keys.at = 40  # another program's window lies there by now
    with pytest.raises(desktop.DesktopError, match="^another window is at \\(5, 6\\) now"):
        desktop.input_action("click", 5, 6, window="app", modifiers="shift")
    assert len(keys.sent) == 3  # the first click with its key down and up, nothing of the second


# ------------------------------------------------------------------ the dialog that asks them


@pytest.fixture
def program(monkeypatch, fresh):  # noqa: F811
    """Window 11 of app.exe, a program the person has not decided about; `program` lists what the
    dialog asked them, and they allow it there."""
    monkeypatch.setattr(desktop, "_root", lambda hwnd: hwnd)
    monkeypatch.setattr(desktop, "refuse_own", lambda root: {"pid": 7, "process": "app.exe", "title": "app"})
    monkeypatch.setattr(desktop, "is_elevated", lambda pid: False)
    monkeypatch.setattr(desktop, "app_of", lambda root: App("app.exe", "App", "app", 7))
    monkeypatch.setattr(desktop, "require_desktop", lambda: None)
    monkeypatch.setattr(approvals, "enabled", lambda: True)
    asked = []
    monkeypatch.setattr(
        secret_prompt,
        "ask_approval",
        lambda name, exe, title, action, warning, timeout_s, on_shown: asked.append(action) or "session",
    )
    return asked


def test_an_action_in_the_background_does_not_ask_under_their_hands(monkeypatch, clock, program):  # noqa: F811
    """A ui action on a window behind theirs waits for nobody, and went straight on to the dialog
    for a program not allowed yet: on top of what they were typing, taking the keyboard."""
    _typing(monkeypatch, clock)
    began = clock[0]
    with presence.acting("ui invoke", background=True):
        with pytest.raises(
            desktop.OwnerBusy,
            match="they were not asked to allow app.exe, nothing was done \\(控件操作：invoke\\)",
        ):
            desktop.require_operable(11, "控件操作：invoke")
    assert clock[0] - began == pytest.approx(2.0)  # it waited for them: the action's one share
    assert program == []


def test_an_action_in_the_background_asks_once_they_are_away(monkeypatch, clock, program):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    with presence.acting("ui invoke", background=True) as said:
        desktop.require_operable(11, "控件操作：invoke")
        assert said == {} and not presence.waits()  # it stays an action in the background
    assert program == ["控件操作：invoke"]


def test_nobody_is_asked_after_the_stop_keys(monkeypatch, clock, program):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    with presence.acting("ui invoke", background=True):
        presence.stop_pressed()
        with pytest.raises(desktop.OwnerStopped, match="they were not asked to allow app.exe"):
            desktop.require_operable(11, "控件操作：invoke")
    presence.resume()
    assert program == []


def test_a_program_they_allowed_is_worked_in_the_background_while_they_type(monkeypatch, clock, program):  # noqa: F811
    _typing(monkeypatch, clock)
    approvals.allow_session("app.exe")
    with presence.acting("ui invoke", background=True) as said:
        desktop.require_operable(11, "控件操作：invoke")  # no dialog: nothing to give way for
        assert said == {}
    assert program == []


def test_a_dialog_that_is_open_already_is_waited_for(monkeypatch, clock, program):  # noqa: F811
    """They are on their way to the dialog an earlier call opened: their mouse is no reason to
    refuse the call that waits for the same answer."""
    _typing(monkeypatch, clock)
    before = desktop._before_asking(App("app.exe", "App", "app", 7), "控件操作：invoke")
    before(False)  # one is open: no refusal
    with pytest.raises(desktop.OwnerBusy, match="they were not asked to allow app.exe"):
        before(True)  # a new one would open under their hands
    monkeypatch.setitem(approvals._pending, "app.exe", Future())
    monkeypatch.setattr(approvals, "WAIT_S", 0.05)  # nobody answers this dialog: not the real 40 s
    with presence.acting("ui invoke", background=True):
        with pytest.raises(approvals.NotOperable, match="a dialog is open"):  # waits for it, not for them
            desktop.require_operable(11, "控件操作：invoke")


def test_a_picture_of_a_password_manager_is_not_asked_for_under_their_hands(monkeypatch, clock, program):  # noqa: F811
    monkeypatch.setattr(desktop, "app_of", lambda hwnd: App("keepass.exe", "KeePass", "db", 8))
    _typing(monkeypatch, clock)
    with pytest.raises(desktop.OwnerBusy, match="they were not asked to allow keepass.exe"):
        desktop.require_capture({"hwnd": 12, "process": "KeePass.exe"})
    assert program == []
    _typed(monkeypatch, clock, 30)
    desktop.require_capture({"hwnd": 12, "process": "KeePass.exe"})
    assert program == ["截图"]


def _click_brings_forward(monkeypatch, desk, other, then=lambda: None):  # noqa: F811
    def act(action, point, *rest):
        desk.sent.append((action, point))
        if action == "click":
            desk.front = other
            then()

    monkeypatch.setattr(desktop, "_act", act)


def test_the_stop_keys_after_the_click_keep_the_dialog_for_the_new_window_shut(monkeypatch, clock, desk):  # noqa: F811
    """type at a point: the click brought window 12 forward and the person pressed the stop keys.
    The look at the window in front came first, and asked them about 12."""
    _typed(monkeypatch, clock, 30)
    _click_brings_forward(monkeypatch, desk, 12, then=presence.stop_pressed)
    with pytest.raises(desktop.OwnerStopped, match="the click went out, no text was typed"):
        desktop.input_action("type", 5, 6, text="x", coordinates="screen")
    presence.resume()
    assert desk.sent == [("click", (5, 6))] and desk.asked == [11]  # nobody was asked about 12


def test_a_refusal_after_the_click_says_that_the_click_went_out(monkeypatch, clock, desk):  # noqa: F811
    """The refusal comes from the approval, which knows nothing of the click and says "nothing was
    sent": the caller would click again to type."""
    _typed(monkeypatch, clock, 30)
    _click_brings_forward(monkeypatch, desk, 12)
    desk.refused = {12}
    with pytest.raises(approvals.NotOperable) as refused:
        desktop.input_action("type", 5, 6, text="x", coordinates="screen")
    assert str(refused.value) == (
        "这个程序没有放开 [Before this, the click at (5, 6) went out; no text was typed. "
        "Look before clicking there again.]"
    )


# ------------------------------------------------------------------ a guard that does not hold


def test_every_other_way_to_work_a_control_asks_the_guard_too(monkeypatch):
    """Only the UI Automation way asked whether the guard still holds: a posted click, the
    PowerShell way and a window message went on with one Windows had not taken."""
    holds, order = [True], []

    @contextlib.contextmanager
    def guard(hwnd):
        yield type("Guard", (), {"holds": lambda self: holds[0]})()

    monkeypatch.setattr(td.desktop, "background", guard)
    monkeypatch.setattr(
        td.desktop, "native_act", lambda target, action, value: order.append("posted") or "clicked"
    )
    monkeypatch.setattr(td, "_run_uia", lambda hwnd, **k: order.append("powershell") or {"done": "invoked"})
    posted = {"native": True, "type": "Button", "patterns": []}
    scripted = {"uia_index": 3, "_expect": "保存", "patterns": ["Invoke"], "type": "Button"}
    message = {"native": True, "type": "ListItem", "patterns": []}
    for target in (posted, scripted, message):
        assert td._act_in_place(11, target, "invoke", None, check=lambda: order.append("look"))
    assert order == ["look", "posted", "look", "powershell", "look", "posted"]
    order.clear()
    holds[0] = False  # the window went behind another one, and Windows had not taken the change
    for target in (posted, scripted, message):
        with pytest.raises(
            desktop.BackgroundUnavailable, match="^BACKGROUND_UNAVAILABLE: Windows did not take"
        ):
            td._act_in_place(11, target, "invoke", None, check=lambda: order.append("look"))
    assert order == ["look"] * 3  # looked, and nothing worked


def test_the_guard_is_asked_after_the_callers_look(guarded_window, monkeypatch):  # noqa: F811
    """The look reads settings and windows, which takes a moment: a window that went behind another
    one during it was worked with a guard Windows had not taken (the guard was asked first)."""
    guarded_window.SetWindowLongPtrW = lambda hwnd, index, style: None
    front = [True]
    monkeypatch.setattr(desktop, "in_front", lambda hwnd: front[0])
    _uia_thread(monkeypatch)
    order = []
    with pytest.raises(desktop.BackgroundUnavailable, match="^BACKGROUND_UNAVAILABLE: Windows did not take"):
        uia.act(_Element(order), "invoke", hwnd=11, check=lambda: front.__setitem__(0, False))
    assert order == ["asked"] and desktop._held[22].count == 0


def test_a_called_off_call_keeps_its_guard_while_inside_the_program(guarded_window, monkeypatch):  # noqa: F811
    """Taking the guard off sends to the window, and the call's thread is still inside the program:
    it stays on until that call ends. An action that comes meanwhile shares it and gives only its
    own share back."""
    monkeypatch.setattr(desktop, "in_front", lambda hwnd: False)
    _uia_thread(monkeypatch)
    assert uia.call(lambda: "up", timeout=5) == "up"  # the thread is there before the time runs
    asked, answer = threading.Event(), threading.Event()
    busy = _Element([], asking=lambda: (asked.set(), answer.wait(5)))
    with pytest.raises(uia.NoAnswer, match="called off before the control was worked") as late:
        uia.act(busy, "invoke", timeout=0.5, hwnd=11)
    held = desktop._held[22]
    assert asked.is_set() and held.count == 1 and guarded_window.style & desktop.WS_EX_NOACTIVATE
    order = []
    assert uia.act(_Element(order), "invoke", hwnd=11) == "invoked"  # on a new thread, under the same guard
    assert held.count == 1 and guarded_window.style & desktop.WS_EX_NOACTIVATE and guarded_window.disabled
    answer.set()  # the program answers: the first call ends, without working its control
    with pytest.raises(uia.NoAnswer):
        late.value.future.result(timeout=5)
    until = time.monotonic() + 5
    while held.count and time.monotonic() < until:
        time.sleep(0.01)
    with held.lock:  # the count goes to zero before the window is put back, both under this lock
        assert held.count == 0 and guarded_window.style == 0x100 and not guarded_window.disabled
    assert busy.order == ["asked"]
