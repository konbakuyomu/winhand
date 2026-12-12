"""Epic 004 / Issue 004, the fourth review of 2026-12-12: what the fixes of the third one left open.
The window a caller names for its input was compared by whether x and y came with it, not by the
kind of input: keys with a point went by the point, a click without one by nothing, and the pointer
was moved to text another window lay on. Text typed at a point followed its click into whatever
window that click had brought to the front. A guard Windows did not take, let through because its
window was in front, counted as a guard for the next action and when the window had gone behind
another. And the last look before a control is worked came before the program was asked what the
control offers, which can take as long as the program likes: a call that had timed out by then went
on all the same.

The Windows parts are simulated here; test_windows_scenarios.py drives the real thing.
"""

from __future__ import annotations

import threading

import pytest
from test_no_silent_foreground import _typed, clock  # noqa: F401 - the fixture
from test_review_1212_second import window as guarded_window  # noqa: F401 - the fixture
from test_review_1212_third import _Element, _uia_thread, desk  # noqa: F401 - the fixture
from test_review_round4 import _control

from winhand import approvals, desktop, uia
from winhand import tools_desktop as td

# ------------------------------------------------------------------ the window that was named


def _another_comes_forward_once_asked(desk, other):  # noqa: F811
    """The person is asked about the named window, then about the one in front (the same one, so
    far), and when that dialog closes window `other` is in front."""
    asks = []

    def answered(hwnd):
        asks.append(hwnd)
        if len(asks) == 2:
            desk.front = other

    desk.on_ask = answered


@pytest.mark.parametrize("action,more", [("keys", {"keys": "ctrl+s"}), ("hold_key", {"keys": "a"})])
def test_keys_with_a_point_go_by_the_window_in_front(monkeypatch, clock, desk, action, more):  # noqa: F811
    """Keys go to the window in front wherever x and y point. Given with a point, they were compared
    with the window at that point: still the named one, while another had come to the front."""
    _typed(monkeypatch, clock, 30)
    _another_comes_forward_once_asked(desk, 12)
    with pytest.raises(
        desktop.DesktopError, match="another window came to the front before the keys went out"
    ):
        desktop.input_action(action, 5, 6, window="app", **more)
    assert desk.sent == [] and 12 in desk.asked


def test_keys_with_a_point_are_not_held_back_by_what_lies_at_the_point(monkeypatch, clock, desk):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    desk.at = 40  # another program's window lies there: nothing to the keys, the named one is in front
    assert desktop.input_action("keys", 5, 6, keys="ctrl+s", window="app")["action"] == "keys"
    assert desk.sent == [("keys", (5, 6))] and 40 not in desk.asked


@pytest.mark.parametrize("action", ["click", "scroll", "mouse_down"])
def test_a_click_without_a_point_goes_by_the_window_under_the_pointer(monkeypatch, clock, desk, action):  # noqa: F811
    """Without x and y the click lands where the pointer is. With a window named for it that was
    compared with nothing: the window under the pointer, any allowed one, took it."""
    _typed(monkeypatch, clock, 30)
    desk.at = 40
    with pytest.raises(
        desktop.DesktopError, match="^another window is under the mouse pointer now.*nothing was sent"
    ):
        desktop.input_action(action, window="app")
    assert desk.sent == []
    desk.at = 11
    assert desktop.input_action(action, window="app")["action"] == action
    assert desk.sent == [(action, None)]


def test_the_pointer_is_not_moved_to_text_another_window_lies_on_by_now(monkeypatch, clock, desk):  # noqa: F811
    """ocr(action='move') gives the window it read the text in (expect). The look right before the
    input goes out left moves out since the third review: for a window named with pixels, and with
    it for this one."""
    _typed(monkeypatch, clock, 30)
    desk.at = 40
    with pytest.raises(desktop.DesktopError, match="^another window is at \\(5, 6\\) now"):
        desktop.input_action("move", 5, 6, coordinates="screen", expect=11)
    assert desk.sent == []
    desk.at = 11
    desktop.input_action("move", 5, 6, coordinates="screen", expect=11)
    desktop.input_action("move", 5, 6, window="app")  # pixels of a window: the pointer may go anywhere
    assert desk.sent == [("move", (5, 6))] * 2


def test_a_held_windows_key_is_the_shells_too(desk):  # noqa: F811
    assert desktop._check_target("hold_key", None, None, "win") == [1, 11]  # the taskbar, then the front
    assert desktop._receivers("hold_key", None, None, "win") == [1, 11]
    assert desktop._check_target("hold_key", None, None, "shift") == [11]


# ------------------------------------------------------------------ text typed at a point


def _click_brings_forward(monkeypatch, desk, other):  # noqa: F811
    def act(action, point, *rest):
        desk.sent.append((action, point))
        if action == "click":
            desk.front = other

    monkeypatch.setattr(desktop, "_act", act)


def test_text_typed_at_a_point_follows_its_click(monkeypatch, clock, desk):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    done = desktop.input_action("type", 5, 6, text="x", coordinates="screen")
    assert done["action"] == "type" and desk.sent == [("click", (5, 6)), ("type", None)]


def test_text_is_not_typed_into_a_window_the_click_brought_forward_that_is_not_allowed(
    monkeypatch,
    clock,  # noqa: F811
    desk,  # noqa: F811
):
    """type at a point clicks there, and 100 ms later the text went out: to whoever was in front by
    then. A click on a link or a launcher brings another program forward, one nobody allowed."""
    _typed(monkeypatch, clock, 30)
    _click_brings_forward(monkeypatch, desk, 12)
    desk.refused = {12}
    with pytest.raises(approvals.NotOperable):
        desktop.input_action("type", 5, 6, text="secret", coordinates="screen")
    assert desk.sent == [("click", (5, 6))] and desk.asked == [11, 12]


def test_text_goes_to_a_window_the_click_brought_forward_once_it_is_allowed(monkeypatch, clock, desk):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    _click_brings_forward(monkeypatch, desk, 12)
    desktop.input_action("type", 5, 6, text="x", coordinates="screen")
    assert desk.sent == [("click", (5, 6)), ("type", None)]
    assert desk.asked == [11, 12]  # asked about 12 before the text went there


def test_text_for_a_named_window_stays_out_of_one_its_click_brought_forward(monkeypatch, clock, desk):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    _click_brings_forward(monkeypatch, desk, 12)
    with pytest.raises(
        desktop.DesktopError,
        match="another window came to the front before the keys went out.*the click went out, no text was typed",
    ):
        desktop.input_action("type", 5, 6, text="x", window="app")
    assert desk.sent == [("click", (5, 6))]


def test_text_is_not_typed_when_the_click_left_no_window_in_front(monkeypatch, clock, desk):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    _click_brings_forward(monkeypatch, desk, 0)
    with pytest.raises(
        desktop.DesktopError, match="no window is in front after the click.*no text was typed"
    ):
        desktop.input_action("type", 5, 6, text="x", coordinates="screen")
    assert desk.sent == [("click", (5, 6))]


# ------------------------------------------------------------------ a guard Windows did not take


def test_a_guard_windows_did_not_take_is_no_guard_for_the_next_action(guarded_window, monkeypatch):  # noqa: F811
    """Let through because its window was in front, it was counted like one that is on: the next
    action on the window, behind another by then, added itself to it and went on unguarded."""
    guarded_window.SetWindowLongPtrW = lambda hwnd, index, style: None  # Windows ignores the change
    front = [True]
    monkeypatch.setattr(desktop, "in_front", lambda hwnd: front[0])
    first = desktop.BackgroundGuard(11)
    first.apply()  # in front: nothing to take, the action may go on
    assert desktop._held[22].count == 1 and first.holds()
    front[0] = False  # they switched to another window while the first action still waits
    assert not first.holds()
    with pytest.raises(desktop.BackgroundUnavailable, match="^BACKGROUND_UNAVAILABLE: Windows did not take"):
        desktop.BackgroundGuard(11).apply()
    assert desktop._held[22].count == 1  # the refused one was not counted
    first.release()
    assert desktop._held[22].count == 0


def test_a_guard_that_is_on_is_shared_and_holds_behind_another_window(guarded_window, monkeypatch):  # noqa: F811
    monkeypatch.setattr(desktop, "in_front", lambda hwnd: False)
    first, second = desktop.BackgroundGuard(11), desktop.BackgroundGuard(11)
    first.apply()
    second.apply()
    assert desktop._held[22].count == 2 and first.holds() and second.holds()
    first.release()
    assert guarded_window.style & desktop.WS_EX_NOACTIVATE and second.holds()  # the last one takes it off
    second.release()
    assert guarded_window.style == 0x100 and not guarded_window.disabled


def test_a_control_is_not_worked_once_the_window_went_behind_with_a_guard_that_is_not_on(
    guarded_window,  # noqa: F811
    monkeypatch,
):
    """The guard did not take and the window was in front when the action began. The call waited
    for its turn on the UI Automation thread, they switched to another window, and the control was
    worked behind it with nothing to keep the window from coming forward."""
    guarded_window.SetWindowLongPtrW = lambda hwnd, index, style: None
    front = [True]
    monkeypatch.setattr(desktop, "in_front", lambda hwnd: front[0])
    _uia_thread(monkeypatch)
    order = []
    switched = _Element(order, asking=lambda: front.__setitem__(0, False))
    with pytest.raises(desktop.BackgroundUnavailable, match="^BACKGROUND_UNAVAILABLE: Windows did not take"):
        uia.act(switched, "invoke", hwnd=11)
    assert order == ["asked"] and desktop._held[22].count == 0  # not worked, and the guard given back
    front[0] = True
    assert uia.act(_Element(order), "invoke", hwnd=11) == "invoked"


# ------------------------------------------------------------------ the look right before the control is worked


@pytest.mark.parametrize(
    "verb,method",
    [
        ("invoke", "Invoke"),
        ("toggle", "Toggle"),
        ("select", "Select"),
        ("expand", "Expand"),
        ("collapse", "Collapse"),
        ("set_value", "SetValue"),
        ("focus", "SetFocus"),
    ],
)
def test_the_last_look_comes_after_the_program_said_what_the_control_offers(monkeypatch, verb, method):
    """Asking for the pattern goes to the program and takes as long as it takes to answer. The look
    came before it: the stop keys pressed while the program was busy did not hold the control back."""
    _uia_thread(monkeypatch)
    order = []
    worked = _Element(order)
    assert uia.act(worked, verb, "x", check=lambda: order.append("look"))
    assert order == (["asked"] if verb != "focus" else []) + ["look", method]
    # the pattern that has the method, and its own interface: the control here offers any
    offers = {
        "Select": "SelectionItem",
        "Expand": "ExpandCollapse",
        "Collapse": "ExpandCollapse",
        "SetValue": "Value",
    }
    assert worked.patterns == ([(offers.get(method, method),) * 2] if verb != "focus" else [])
    order.clear()
    pressed = []

    def look():
        if pressed:
            raise desktop.OwnerStopped("the person at this computer pressed the stop keys")

    element = _Element(order, asking=lambda: pressed.append(True))  # pressed while the program was asked
    if verb == "focus":
        pressed.append(True)
    with pytest.raises(desktop.OwnerStopped):
        uia.act(element, verb, "x", check=look)
    assert method not in order


def test_scrolling_a_row_into_view_looks_first_too(monkeypatch):
    _uia_thread(monkeypatch)
    order = []
    uia.scroll_into_view(_Element(order), check=lambda: order.append("look"))
    assert order == ["asked", "look", "ScrollIntoView"]
    order.clear()

    def stopped():
        raise desktop.OwnerStopped("the person at this computer pressed the stop keys")

    with pytest.raises(desktop.OwnerStopped):
        uia.scroll_into_view(_Element(order), check=stopped)
    assert order == ["asked"]


def test_a_call_that_timed_out_before_the_control_was_reached_is_called_off(monkeypatch):
    """The program did not answer when it was asked for the pattern, the caller was told after its
    time was up, and when the program answered at last the control was worked all the same: after
    whatever the person had done since, the stop keys included."""
    _uia_thread(monkeypatch)
    assert uia.call(lambda: "up", timeout=5) == "up"  # the thread is there before the time runs
    order = []
    asked, answer = threading.Event(), threading.Event()
    busy = _Element(order, asking=lambda: (asked.set(), answer.wait(5)))
    with pytest.raises(
        uia.NoAnswer, match="called off before the control was worked: nothing was done"
    ) as late:
        uia.act(busy, "invoke", timeout=0.5)
    assert asked.is_set() and late.value.started is False
    answer.set()  # the program answers now
    with pytest.raises(uia.NoAnswer):
        late.value.future.result(timeout=5)  # on its thread, the call ends here
    assert order == ["asked"]  # Invoke never ran


def test_a_call_that_reached_the_control_may_have_taken_effect(monkeypatch):
    """The other side of it: the control's own method is what does not come back (a dialog it
    opened). That one is still told as it was."""
    _uia_thread(monkeypatch)
    assert uia.call(lambda: "up", timeout=5) == "up"  # the thread is there before the time runs
    began, let_go = threading.Event(), threading.Event()

    class Modal(_Element):
        def Invoke(self):
            began.set()
            let_go.wait(5)

    with pytest.raises(uia.NoAnswer, match="an action may still have taken effect") as slow:
        uia.act(Modal([]), "invoke", timeout=0.5)
    assert began.is_set() and getattr(slow.value, "started", True) is True
    let_go.set()
    slow.value.future.result(timeout=5)


def test_sent_is_not_said_of_a_call_that_was_called_off(monkeypatch):
    def act(*a, **k):
        exc = uia.NoAnswer(uia.CALLED_OFF)
        exc.started = False
        raise exc

    monkeypatch.setattr(uia, "act", act)
    with pytest.raises(uia.NoAnswer, match="nothing was done"):
        td._act_in_place(11, _control("保存"), "invoke", None)
