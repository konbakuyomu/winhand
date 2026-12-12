"""Epic 004 / Issue 004, the third review of 2026-12-12: what the fixes of the second one left open.
The last thing an input action did before it sent was wait for the person, after the windows had
been checked; a focus looked at the front before that wait, and not at all in a window already in
front; nothing looked again between the guard going on and the control being worked; a call that
never started was reported as sent; a wait kept reading a password manager after its approval was
taken back; a guard Windows did not take counted as on; and every step of one call had 2 s of its
own.

The Windows parts are simulated here; test_windows_scenarios.py drives the real thing.
"""

from __future__ import annotations

import contextlib
import threading
import time
import types

import pytest
from fastmcp.client import Client
from test_no_silent_foreground import _typed, _typing, clock  # noqa: F401 - the fixture
from test_review_1212 import _Menus
from test_review_1212_second import _focusable, _ui
from test_review_1212_second import window as guarded_window  # noqa: F401 - the fixture
from test_review_round4 import _control, _fake_window, _snapshot

from winhand import approvals, desktop, presence, uia
from winhand import tools_desktop as td
from winhand.config import Config
from winhand.server import build_server

# ------------------------------------------------------------------ the input goes where it was checked


@pytest.fixture
def desk(monkeypatch):
    """desktop.input_action with Windows taken out: `front` is the window in front and `at` the one
    under the point; `asked` lists the windows the person was asked about, `sent` what went out."""
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    for name in ("_require_windows", "_dpi_aware", "require_desktop"):
        monkeypatch.setattr(desktop, name, lambda: None)
    monkeypatch.setattr(desktop, "to_screen", lambda x, y, coordinates: (int(x), int(y)))
    monkeypatch.setattr(desktop, "in_window", lambda window, x, y: (int(x), int(y)))
    monkeypatch.setattr(desktop, "find_window", lambda _: {"hwnd": 11, "title": "app"})
    monkeypatch.setattr(desktop, "_title", lambda hwnd: "app", raising=False)
    monkeypatch.setattr(desktop, "time", types.SimpleNamespace(sleep=lambda s: None))
    d = types.SimpleNamespace(front=11, at=11, asked=[], sent=[], refused=set(), owners={}, on_ask=None)
    fake = types.SimpleNamespace(
        GetForegroundWindow=lambda: d.front,
        GetWindow=lambda hwnd, which: d.owners.get(getattr(hwnd, "value", hwnd), 0),
        GetCursorPos=lambda here: 1,  # the pointer: at (0, 0), over the window `at`
    )
    monkeypatch.setattr(desktop, "user32", fake, raising=False)
    # No menus open. On Windows the real one went on to user32 calls this desk does not have (CI
    # run 48913994478: AttributeError in the test of a click for a named window), on Linux it
    # answers [] by itself.
    monkeypatch.setattr(desktop, "menus_of", lambda top: [])
    monkeypatch.setattr(desktop, "window_at", lambda x, y: d.at, raising=False)
    monkeypatch.setattr(desktop, "root_window_at", lambda x, y: d.at)
    monkeypatch.setattr(desktop, "in_front", lambda hwnd: d.front == hwnd)
    monkeypatch.setattr(desktop, "_taskbar", lambda: 1, raising=False)

    def operable(hwnd, what):
        d.asked.append(hwnd)
        if d.on_ask:
            d.on_ask(hwnd)
        if hwnd in d.refused:
            raise approvals.NotOperable("这个程序没有放开")

    monkeypatch.setattr(desktop, "require_operable", operable)
    monkeypatch.setattr(desktop, "_act", lambda action, point, *rest: d.sent.append((action, point)))
    return d


def _comes_forward_while_it_waits(monkeypatch, clock, desk, other):  # noqa: F811
    """The person answers the approval dialog for window 11 (their click counts for 0.4 s more: two
    looks a quarter second apart), and while winhand waits that out a program brings window `other`
    to the front by itself."""

    def answered(hwnd):
        if hwnd == 11:
            _typed(monkeypatch, clock, 4.6)

    desk.on_ask = answered
    sleep = presence.time.sleep
    monkeypatch.setattr(presence.time, "sleep", lambda s: setattr(desk, "front", other) or sleep(s))


def test_keys_are_checked_against_the_window_in_front_when_they_go_out(monkeypatch, clock, desk):  # noqa: F811
    """The window in front was checked, then the action waited for the person: the keys went to
    whatever had come to the front during that wait, a program nobody had allowed included."""
    _typed(monkeypatch, clock, 30)
    _comes_forward_while_it_waits(monkeypatch, clock, desk, 12)
    assert desktop.input_action("keys", keys="ctrl+s")["waited_for_owner_s"] == 0.5
    assert desk.asked == [11, 12] and desk.sent == [("keys", None)]  # asked about 12 before they went


def test_keys_are_not_sent_to_a_window_that_came_forward_and_is_not_allowed(monkeypatch, clock, desk):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    _comes_forward_while_it_waits(monkeypatch, clock, desk, 12)
    desk.refused = {12}
    with pytest.raises(approvals.NotOperable):
        desktop.input_action("type", text="secret")
    assert desk.asked == [11, 12] and desk.sent == []


def test_input_gives_up_when_the_window_it_goes_to_keeps_changing(monkeypatch, clock, desk):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    desk.on_ask = lambda hwnd: setattr(desk, "front", hwnd + 1)  # another one each time it was checked
    with pytest.raises(desktop.DesktopError, match="changed 3 times while it was checked; nothing was sent"):
        desktop.input_action("keys", keys="enter")
    assert desk.asked == [11, 12, 13] and desk.sent == []


@pytest.mark.parametrize(
    "call,windows",
    [
        (("click", (5, 6), None), [21]),
        (("drag", (5, 6), (7, 8)), [21, 21]),
        (("scroll", (5, 6), None), [21]),
        (("keys", None, None, "ctrl+s"), [11]),
        (("keys", None, None, "win+r"), [1, 11]),  # the shell, then the window in front
        (("type", None, None, None, "x"), [11]),
        (("type", (5, 6), None, None, "x"), [21]),  # it clicks there first
        (("hold_key", None, None, "a"), [11]),
        (("move", (5, 6), None), []),
    ],
)
def test_the_windows_that_were_checked_are_the_ones_the_input_goes_to(desk, call, windows):
    desk.at = 21
    assert desktop._check_target(*call) == windows == desktop._receivers(*call)
    assert desk.asked == windows  # _receivers asks nobody


def test_keys_for_a_named_window_are_held_back_when_another_is_in_front_by_then(monkeypatch, clock, desk):  # noqa: F811
    """ui steps type into the window they name: brought forward, then the person was asked about
    the program in front, and when the dialog closed another window was in front, allowed as well.
    The keys went there."""
    _typed(monkeypatch, clock, 30)
    assert desktop.input_action("keys", keys="ctrl+s", window="app")["action"] == "keys"
    asks = []

    def answered(hwnd):  # asked for the named window, then for the one in front: the same one, so far
        asks.append(hwnd)
        if len(asks) == 2:
            desk.front = 12

    desk.on_ask = answered
    with pytest.raises(
        desktop.DesktopError, match="another window came to the front before the keys went out"
    ):
        desktop.input_action("type", text="x", window="app")
    assert desk.sent == [("keys", None)] and 12 in desk.asked


def test_a_click_for_a_named_window_does_not_go_to_another_window_lying_there(monkeypatch, clock, desk):  # noqa: F811
    """window= gives pixels of that window. Any allowed window at the point took the click until the
    third review; now the window itself, its menus and popups, and the dialogs it owns."""
    _typed(monkeypatch, clock, 30)
    desk.owners = {30: 11, 31: 30, 40: 0}  # 30 is a dialog of 11 and 31 one of 30; 40 is another program's
    for there in (11, 30, 31):
        desk.at = there
        assert desktop.input_action("click", 5, 6, window="app")["action"] == "click"
    desk.at = 40
    with pytest.raises(desktop.DesktopError, match="^another window is at \\(5, 6\\) now.*nothing was sent"):
        desktop.input_action("click", 5, 6, window="app")
    assert len(desk.sent) == 3
    desktop.input_action("click", 5, 6, coordinates="screen")  # no window named: whatever is allowed there
    assert len(desk.sent) == 4


class _Forms(_Menus):
    """A Delphi program: its hidden application window 20 owns both forms, 5 and 6, and 7 is a
    dialog of form 6. Menu 40 is open in form 5; 42 is one nothing owns."""

    pids = {5: 1, 6: 1, 7: 1, 20: 1, 40: 1, 42: 1}
    owners = {5: 20, 6: 20, 7: 6, 40: 5}
    classes = {40: "#32768", 42: "#32768"}

    def GetWindowLongW(self, hwnd, index):
        return 0x00C00000  # every window here has a caption: none is a drop-down

    def EnumWindows(self, each, _):
        return all(each(hwnd, 0) for hwnd in (40, 42, 7, 5, 6, 20))


@pytest.mark.parametrize(
    "front,top,active,expected",
    [
        (5, 5, 5, [40, 42]),
        # The other form: the root owner they share (20) made 40 and 42 its menus as well, and the
        # form "the one in front".
        (5, 6, 5, []),
        (6, 6, 6, [42]),
        (7, 6, 7, [42]),  # its dialog is in front, and the menu's thread active there: the family's
        (7, 5, 7, [40]),  # only the menu that is provably its own
    ],
)
def test_forms_that_share_a_hidden_owner_do_not_share_their_menus(monkeypatch, front, top, active, expected):
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(desktop, "WNDENUMPROC", lambda fn: fn, raising=False)  # defined on Windows only
    monkeypatch.setattr(desktop, "user32", _Forms(front), raising=False)
    monkeypatch.setattr(desktop, "_class", lambda hwnd: _Forms.classes.get(hwnd, "TForm"))
    monkeypatch.setattr(desktop, "_thread_active", lambda hwnd: active)
    assert desktop.menus_of(top) == expected


# ------------------------------------------------------------------ ui focus


async def test_the_stop_keys_hold_the_focus_back_in_a_window_already_in_front(monkeypatch, clock):  # noqa: F811
    """Looked at again only when the window had been brought forward: in one already in front the
    stop keys pressed meanwhile did not keep the focus from moving."""
    front = [True]
    _focusable(monkeypatch, front)
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: presence.stop_pressed() or {})
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("moved the focus after the stop keys"))
    _typed(monkeypatch, clock, 30)
    async with Client(build_server(Config())) as client:
        stopped = await _ui(client, action="focus", name="姓名")
    presence.resume()
    assert "to stop desktop actions; nothing was done (ui focus)" in stopped["error"]


async def test_a_window_that_left_the_front_while_it_waited_is_not_focused_into(monkeypatch, clock):  # noqa: F811
    """The front was looked at, then the person waited for: by the end of that wait another window
    had come forward, and setting the focus pulled this one over it again."""
    front = [False]
    _focusable(monkeypatch, front)

    def forward(*a, **k):
        front[0] = True
        _typed(monkeypatch, clock, 4.6)  # they touched the mouse: the next look waits 0.4 s
        return {}

    monkeypatch.setattr(td.desktop, "window_action", forward)
    sleep = presence.time.sleep
    monkeypatch.setattr(presence.time, "sleep", lambda s: front.__setitem__(0, False) or sleep(s))
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("focused into a window that is not in front"))
    _typed(monkeypatch, clock, 30)
    async with Client(build_server(Config())) as client:
        busy = await _ui(client, action="focus", name="姓名")
    assert busy["error"].startswith("owner_active: another window came to the front")


# ------------------------------------------------------------------ the last look before the control


def _waits_then_acts(acts, meanwhile):
    """uia.act as far as the last look goes: `meanwhile` is what happens while the guard goes on and
    the call waits for its turn on the UI Automation thread."""

    def act(element, verb, value=None, timeout=None, hwnd=None, check=None):
        meanwhile()
        if check is not None:
            check()
        acts.append(verb)
        return "value set"

    return act


def _a_window_behind_theirs(monkeypatch, behind):
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: behind[0])
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: not behind[0])
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("姓名", "Edit", patterns=["Value"])]))
    monkeypatch.setattr(uia, "refresh", lambda e: None)


async def test_a_control_is_not_worked_in_the_window_they_took_while_the_call_waited(monkeypatch, clock):  # noqa: F811
    """Judged again right before the guard goes on; that can wait 5 s for another action on the
    window, and the call for its turn on the UI Automation thread. Nothing looked after that."""
    behind = [True]
    _a_window_behind_theirs(monkeypatch, behind)
    acts = []
    monkeypatch.setattr(uia, "act", _waits_then_acts(acts, lambda: behind.__setitem__(0, stays[0])))
    _typing(monkeypatch, clock)
    async with Client(build_server(Config())) as client:
        stays = [True]  # they stay in their own window: done while they type
        assert (await _ui(client, action="set_value", name="姓名", value="x"))["done"] == "value set"
        stays[0] = False  # they switch to this one while the call waits
        busy = await _ui(client, action="set_value", name="姓名", value="y")
    assert busy["error"].startswith("owner_active: ") and "nothing was done (ui set_value)" in busy["error"]
    assert acts == ["set_value"]


async def test_the_stop_keys_pressed_while_the_call_waited_leave_the_control_alone(monkeypatch, clock):  # noqa: F811
    behind = [True]
    _a_window_behind_theirs(monkeypatch, behind)
    acts = []
    monkeypatch.setattr(uia, "act", _waits_then_acts(acts, presence.stop_pressed))
    _typing(monkeypatch, clock)
    async with Client(build_server(Config())) as client:
        stopped = await _ui(client, action="set_value", name="姓名", value="x")
    presence.resume()
    assert "to stop desktop actions; nothing was done (ui set_value)" in stopped["error"] and acts == []


class _Element:
    """A control as UI Automation hands it out, offering every pattern: `order` gets what was asked
    of it, and `asking` runs while the program is asked what the control offers."""

    def __init__(self, order, asking=lambda: None):
        self.order, self.asking = order, asking
        self.patterns: list[tuple] = []  # (pattern asked for, interface taken from it)

    def GetCurrentPattern(self, pattern_id):
        self.order.append("asked")
        self.patterns.append((pattern_id, None))
        self.asking()
        return self

    def QueryInterface(self, interface):
        self.patterns[-1] = (self.patterns[-1][0], interface)
        return self

    def GetCurrentPropertyValue(self, property_id):
        return None

    def __getattr__(self, method):  # Invoke, Toggle, SetValue, SetFocus, ScrollIntoView ...
        return lambda *args: self.order.append(method)


def _uia_thread(monkeypatch):
    """winhand's UI Automation thread with Windows' own part taken out: uia._act and
    uia._scroll_into_view run as they are, on a control like _Element."""
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(uia, "_enter_apartment", lambda: None)
    monkeypatch.setattr(uia, "_worker", None)
    names = ("Invoke", "Toggle", "SelectionItem", "ExpandCollapse", "Value", "ScrollItem")
    module = types.SimpleNamespace(
        UIA_BoundingRectanglePropertyId=0,
        **{f"UIA_{name}PatternId": name for name in names},
        **{f"IUIAutomation{name}Pattern": name for name in names},
    )
    monkeypatch.setattr(uia, "_automation", lambda: (module, None))


def test_the_last_look_is_taken_on_the_ui_automation_thread_before_the_element(monkeypatch):
    _uia_thread(monkeypatch)
    order = []
    look = lambda: order.append(threading.current_thread().name)  # noqa: E731
    assert uia.act(_Element(order), "invoke", check=look) == "invoked"
    assert order == ["asked", "winhand-uia", "Invoke"]
    order.clear()

    def stopped():
        raise desktop.OwnerStopped("the person at this computer pressed the stop keys")

    with pytest.raises(desktop.OwnerStopped):
        uia.act(_Element(order), "invoke", check=stopped)
    assert order == ["asked"]  # the element was not worked


def test_every_way_to_work_a_control_looks_first_with_the_guard_on(monkeypatch):
    order = []

    @contextlib.contextmanager
    def guard(hwnd):
        order.append("guard on")
        try:
            yield
        finally:
            order.append("guard off")

    monkeypatch.setattr(td.desktop, "background", guard)
    monkeypatch.setattr(
        td.desktop, "native_act", lambda target, action, value: order.append("posted") or "clicked"
    )
    monkeypatch.setattr(td, "_run_uia", lambda hwnd, **k: order.append("powershell") or {"done": "invoked"})
    posted = {"native": True, "type": "Button", "patterns": []}
    scripted = {"uia_index": 3, "_expect": "保存", "patterns": ["Invoke"], "type": "Button"}
    look = lambda: order.append("look")  # noqa: E731
    assert td._act_in_place(11, posted, "invoke", None, check=look) == "clicked"
    assert td._act_in_place(11, scripted, "invoke", None, check=look) == "invoked"
    assert order == ["guard on", "look", "posted", "guard off", "guard on", "look", "powershell", "guard off"]
    order.clear()

    def stopped():
        raise desktop.OwnerStopped("the person at this computer pressed the stop keys")

    for target in (posted, scripted):
        with pytest.raises(desktop.OwnerStopped):
            td._act_in_place(11, target, "invoke", None, check=stopped)
    assert order == ["guard on", "guard off"] * 2


# ------------------------------------------------------------------ a call that never started


def test_a_call_that_never_started_is_told_from_one_the_program_still_handles(monkeypatch):
    """Two tool calls at once share the UI Automation thread. The second waited behind the first
    until its time was up and was cancelled: it never ran, and was reported like one the program had
    not answered, "an action may still have taken effect"."""
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(uia, "_enter_apartment", lambda: None)
    monkeypatch.setattr(uia, "_worker", None)
    began, let_go, ran = threading.Event(), threading.Event(), []
    first = threading.Thread(target=lambda: uia.call(lambda: (began.set(), let_go.wait(5)), timeout=5))
    first.start()
    assert began.wait(2)
    with pytest.raises(uia.NoAnswer, match="never started and nothing was done") as queued:
        uia.call(ran.append, 1, timeout=0.05)
    let_go.set()
    first.join(2)
    assert queued.value.started is False and ran == []
    # The call above left a new thread to be made. It is made and has answered once before the slow
    # call goes in: given 50 ms from nothing, a busy machine could cancel that one unstarted too.
    assert uia.call(lambda: "up", timeout=5) == "up"
    with pytest.raises(uia.NoAnswer, match="an action may still have taken effect") as slow:
        uia.call(time.sleep, 0.6, timeout=0.2)
    assert slow.value.started is True


@pytest.mark.parametrize("started", [True, False])
def test_sent_is_only_said_of_a_call_that_started(monkeypatch, started):
    def act(*a, **k):
        exc = uia.NoAnswer(uia.NO_ANSWER if started else uia.NOT_STARTED)
        exc.started = started
        raise exc

    monkeypatch.setattr(uia, "act", act)
    if started:
        assert td._act_in_place(11, _control("保存"), "invoke", None).startswith("sent; the program has not")
    else:
        with pytest.raises(uia.NoAnswer, match="never started and nothing was done"):
            td._act_in_place(11, _control("保存"), "invoke", None)


def test_a_call_that_never_started_gives_its_guard_back_at_once(monkeypatch):
    calls = []

    class Guard:
        def __init__(self, hwnd):
            pass

        def apply(self):
            calls.append("apply")

        def release(self):
            calls.append("release")

    def call(fn, *args, timeout):
        exc = uia.NoAnswer(uia.NOT_STARTED)
        exc.started, exc.future = False, None
        raise exc

    monkeypatch.setattr(desktop, "BackgroundGuard", Guard)
    monkeypatch.setattr(uia, "call", call)
    with pytest.raises(uia.NoAnswer):
        uia.act(object(), "invoke", hwnd=11)
    assert calls == ["apply", "release"]


# ------------------------------------------------------------------ a wait asks before every reading


def test_a_wait_asks_before_every_reading_and_ends_when_that_is_taken_back(monkeypatch):
    """Asked once per window, a wait went on reading a password manager's controls for up to 40 s
    after the 10 minutes the person had allowed were over, or after they took it back."""
    found = {"hwnd": 11, "title": "app", "process": "app.exe"}
    monkeypatch.setattr(td.desktop, "find_window", lambda _: found)
    monkeypatch.setattr(td, "WAIT_POLL_S", 0)
    asked, read = [], []

    def capture(w, what):
        asked.append(w["hwnd"])
        if len(asked) == 3:
            raise approvals.NotOperable("这是密码管理器，要用请让电脑前的人放开一次。")

    monkeypatch.setattr(td.desktop, "require_capture", capture)
    with pytest.raises(approvals.NotOperable):
        td.wait_control(
            "app", "下一步", None, None, "exists", 5, inspect=lambda hwnd: read.append(hwnd) or []
        )
    assert asked == [11, 11, 11] and read == [11, 11]  # nothing was read after they took it back


# ------------------------------------------------------------------ a guard Windows did not take


@pytest.mark.parametrize("ignored", ["the style", "the disabling"])
def test_a_guard_windows_did_not_take_is_refused_behind(guarded_window, monkeypatch, ignored):  # noqa: F811
    """A change that did not take was only not undone later: the action went on with nothing to
    keep the window from coming to the front."""
    if ignored == "the style":
        guarded_window.SetWindowLongPtrW = lambda hwnd, index, style: None
    else:
        guarded_window.EnableWindow = lambda hwnd, enabled: False
    front = [False]
    monkeypatch.setattr(desktop, "in_front", lambda hwnd: front[0])
    guard = desktop.BackgroundGuard(11)
    with pytest.raises(desktop.BackgroundUnavailable, match="^BACKGROUND_UNAVAILABLE: Windows did not take"):
        guard.apply()
    assert desktop._held[22].count == 0 and guarded_window.style == 0x100 and not guarded_window.disabled
    guard.release()  # nothing to take off, and no harm
    front[0] = True  # in front it has no foreground to take
    guard = desktop.BackgroundGuard(11)
    guard.apply()
    assert desktop._held[22].count == 1
    guard.release()
    assert desktop._held[22].count == 0 and guarded_window.style == 0x100 and not guarded_window.disabled


# ------------------------------------------------------------------ one call, two seconds


def test_the_actions_of_one_call_share_its_two_seconds(monkeypatch, clock):  # noqa: F811
    """ui steps entered a new action for every step, and each waited 2 s of its own: twenty steps
    could hold a call for 40 s."""
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    began = clock[0]
    with presence.one_call():
        _typed(monkeypatch, clock, 3.5)  # away in 1.5 s
        with presence.acting("ui step 1 click") as said:
            assert said == {"waited_for_owner_s": 1.5}
        _typing(monkeypatch, clock)
        with pytest.raises(desktop.OwnerBusy), presence.acting("ui step 2 click"):
            pass
        assert clock[0] - began == pytest.approx(2.0)
        still = clock[0]
        with pytest.raises(desktop.OwnerBusy), presence.acting("ui step 3 click"):
            pass
        assert clock[0] == still  # nothing left: refused at once
    with pytest.raises(desktop.OwnerBusy), presence.acting("input click"):  # the next call has its own
        pass
    assert clock[0] - still == pytest.approx(2.0)


def test_a_wait_ends_when_its_time_is_up_not_a_poll_later(monkeypatch, clock):  # noqa: F811
    _typing(monkeypatch, clock)
    began = clock[0]
    with pytest.raises(desktop.OwnerBusy):
        presence.before("input click", budget_s=0.6)
    assert clock[0] - began == pytest.approx(0.6)  # 0.75 until the third review
    began = clock[0]
    with pytest.raises(desktop.OwnerBusy):
        presence.before("ui invoke", budget_s=0)  # a look: no waiting at all
    assert clock[0] == began


def test_what_was_waited_is_counted_as_it_was(monkeypatch, clock):  # noqa: F811
    """The rounded figure that is shown was what came off the action's share: three waits of a
    quarter second counted as 0.6 s."""
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    _typed(monkeypatch, clock, 30)
    with presence.acting("ui click") as said:
        for _ in range(3):
            _typed(monkeypatch, clock, 4.9)  # away after the next look
            presence.again("ui click")
        assert said == {"waited_for_owner_s": 0.8} and presence._local.left == pytest.approx(1.25)


def test_the_stop_keys_pressed_during_the_last_wait_are_seen(monkeypatch, clock):  # noqa: F811
    """Looked at only while the person was still busy: with a short owner_idle_s they had gone idle
    by the next look, and the stop keys pressed in between did not hold the action back."""
    monkeypatch.setattr(presence, "settings", lambda: {"yield": True, "idle_s": 0.2})
    _typed(monkeypatch, clock, 0)
    sleep = presence.time.sleep
    monkeypatch.setattr(presence.time, "sleep", lambda s: presence.stop_pressed() or sleep(s))
    with pytest.raises(desktop.OwnerStopped, match="nothing was done \\(input click\\)"):
        presence.before("input click")
    presence.resume()


async def test_a_step_says_how_long_it_waited_and_the_next_has_what_is_left(monkeypatch, clock):  # noqa: F811
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: False)  # the window they work in
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: True)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("姓名", "Edit", patterns=["Value"])]))
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    monkeypatch.setattr(uia, "act", lambda *a, **k: _typing(monkeypatch, clock) or "value set")  # back at it
    monkeypatch.setattr(td.desktop, "screenshot", lambda *a, **k: pytest.fail("took a picture"))
    _typed(monkeypatch, clock, 3.5)
    began = clock[0]
    steps = [{"action": "set_value", "name": "姓名", "value": v} for v in ("a", "b")]
    async with Client(build_server(Config())) as client:
        out = (
            await client.call_tool("ui", {"window": "app", "steps": steps, "verify_wait_s": 0})
        ).structured_content
    assert out["steps"][0]["waited_for_owner_s"] == 1.5
    assert out["steps"][1]["error"].startswith("owner_active: ")
    assert clock[0] - began == pytest.approx(2.0)  # 3.5 until the third review: 1.5 s, then 2 s more
