"""Epic 004 / Issue 002: a ui action that runs in the background (desktop.BackgroundGuard, nothing sent to
the foreground) goes on while the person uses the machine; foreground input still gives way."""

from __future__ import annotations

import contextlib
import types

import pytest
from fastmcp.client import Client

from winhand import desktop, presence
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


def _person_typed(monkeypatch, clock, seconds_ago):
    tick = int((clock[0] - seconds_ago) * 1000)
    monkeypatch.setattr(presence, "_last_input_tick", lambda: tick)


def test_a_background_action_goes_on_while_the_person_types(monkeypatch, clock):
    _person_typed(monkeypatch, clock, 0.5)
    began = clock[0]
    with presence.acting("ui invoke", background=True) as said:
        assert said == {} and clock[0] == began
    _person_typed(monkeypatch, clock, 4.0)  # about to be idle: a foreground one still waits for that
    with presence.acting("ui click") as said:
        assert said["waited_for_owner_s"] == pytest.approx(presence.IDLE_S - 4.0, abs=0.3)


def test_every_foreground_step_inside_an_action_gives_way_again(monkeypatch, clock):
    """Until 2026-12-12 a chain of nested actions waited once: the click after the window had been
    brought forward went on although the person had typed in between (the control is looked for and
    the person may be asked to approve between the two, which takes up to 40 s)."""
    _person_typed(monkeypatch, clock, 4.0)
    with presence.acting("ui invoke", background=True) as said:
        assert said == {}
        with presence.acting("window focus") as focus:  # keys or text in steps bring the window forward
            assert focus is said  # one action, one account of what it waited
            assert said["waited_for_owner_s"] == pytest.approx(presence.IDLE_S - 4.0, abs=0.3)
            began = clock[0]
            with presence.acting("input click"):
                assert clock[0] == began  # nobody touched anything since: checked, no second wait
            _person_typed(monkeypatch, clock, 0.5)  # they came back before the click went out
            with pytest.raises(desktop.OwnerBusy, match="owner_active.*input click"):
                with presence.acting("input click"):
                    pass
            # what is left of the action's WAIT_S, not WAIT_S more (each check had its own until the
            # second review of 2026-12-12: four checks could hold a call for 8 s)
            assert clock[0] - began == pytest.approx(presence.WAIT_S - 1.0, abs=0.3)


def test_a_background_step_inside_waits_for_nobody_and_nothing_leaks_out(monkeypatch, clock):
    _person_typed(monkeypatch, clock, 4.5)
    with presence.acting("ui steps", background=True):
        with presence.acting("window focus") as said:  # a foreground step waits
            assert "waited_for_owner_s" in said
            _person_typed(monkeypatch, clock, 0.5)
            began = clock[0]
            with presence.acting("ui set_value", background=True):
                assert clock[0] == began  # a background step inside waits for nobody
    _person_typed(monkeypatch, clock, 4.0)
    with presence.acting("input click") as fresh:  # a new action: its own share, its own account
        assert fresh == {"waited_for_owner_s": pytest.approx(1.0, abs=0.3)}
    presence.again("ui invoke")  # outside any action (a direct call): nothing left over to trip on
    assert presence._local.waited is False and presence._local.said is None
    _person_typed(monkeypatch, clock, 4.0)
    presence.again("ui set_value", background=False)  # waits a second there, and keeps no account of it
    assert presence._local.left == presence.WAIT_S and presence._local.waited is False


def test_what_the_checks_of_an_action_waited_adds_up_in_what_it_says(monkeypatch, clock):
    _person_typed(monkeypatch, clock, 4.5)
    with presence.acting("ui click") as said:
        assert said == {"waited_for_owner_s": pytest.approx(0.5, abs=0.3)}
        first = said["waited_for_owner_s"]
        _person_typed(monkeypatch, clock, 4.5)  # a touch of the mouse while the control was looked for
        presence.again("ui click")
        assert said["waited_for_owner_s"] == pytest.approx(first + 0.5, abs=0.3)


def test_an_action_that_began_in_the_background_waits_once_its_window_is_theirs(monkeypatch, clock):
    """Judged once, at the start, until the second review of 2026-12-12: the person switched to the
    window while its control was looked for, and the value was set under their hands."""
    _person_typed(monkeypatch, clock, 0.5)
    with presence.acting("ui set_value", background=True):
        presence.again("ui set_value", background=True)  # still behind theirs: goes on
        with pytest.raises(desktop.OwnerBusy, match="owner_active.*nothing was done \\(ui set_value\\)"):
            presence.again("ui set_value", background=False)  # it is the one they work in now
    assert presence._local.waited is False
    _person_typed(monkeypatch, clock, 30)
    with presence.acting("ui expand", background=True):
        presence.again("ui expand", background=False)  # in front, nobody at it: goes on, as one that waited
        assert presence._local.waited is True
        began = presence.mark()
        clock[0] += 0.2
        _person_typed(monkeypatch, clock, 0.1)
        presence.own_input(began)  # so the input Windows sends for its menu is winhand's own
    assert presence.owner_input_ago() is None and presence._local.waited is False


def test_a_refusal_says_what_was_done_before_it(monkeypatch, clock):
    _person_typed(monkeypatch, clock, 30)
    with presence.acting("input click"):
        _person_typed(monkeypatch, clock, 0.2)
        with pytest.raises(
            desktop.OwnerBusy,
            match="ago\\); the window was brought to the front, nothing was sent \\(input click\\)",
        ):
            presence.again("input click", so_far="the window was brought to the front, nothing was sent")
        presence.stop_pressed()
        with pytest.raises(desktop.OwnerStopped, match="actions; nothing was sent \\(input click\\)"):
            presence.again("input click", so_far="nothing was sent")
    presence.resume()


def test_the_stop_keys_end_a_nested_foreground_step(monkeypatch, clock):
    """The stop keys pressed while an action looked for its control: the step that would bring the
    window forward is refused (it went on until 2026-12-12)."""
    monkeypatch.setattr(presence, "_last_input_tick", lambda: None)
    with presence.acting("ui click"):
        presence.stop_pressed()
        with pytest.raises(desktop.OwnerStopped, match="Ctrl\\+Alt\\+Shift\\+Backspace"):
            with presence.acting("window focus"):
                pass
    presence.resume()


def test_again_checks_the_person_only_in_an_action_that_waited(monkeypatch, clock):
    _person_typed(monkeypatch, clock, 10.0)
    with presence.acting("ui set_value"):  # the window is in front: a foreground action
        presence.again("ui set_value")  # nobody there: goes on
        _person_typed(monkeypatch, clock, 0.5)  # they typed while the control was looked for
        with pytest.raises(desktop.OwnerBusy, match="owner_active"):
            presence.again("ui set_value")
    with presence.acting("ui invoke", background=True):
        presence.again("ui invoke")  # a background action lands in nothing of theirs
        presence.stop_pressed()
        with pytest.raises(desktop.OwnerStopped):
            presence.again("ui invoke")  # the stop keys hold for it too
    presence.resume()


def test_the_stop_keys_refuse_background_actions_too(monkeypatch, clock):
    monkeypatch.setattr(presence, "_last_input_tick", lambda: None)
    presence.stop_pressed()
    with pytest.raises(desktop.OwnerStopped, match="Ctrl\\+Alt\\+Shift\\+Backspace"):
        with presence.acting("ui invoke", background=True):
            pass
    presence.resume()


class _User32:
    """Windows 5 and 6 belong to one program; 7 is a dialog of 6."""

    owners = {7: 6}

    def __init__(self, front):
        self.front = front

    def GetForegroundWindow(self):
        return self.front

    def GetAncestor(self, hwnd, flag):
        assert flag == 3  # GA_ROOTOWNER
        return self.owners.get(hwnd.value, hwnd.value)


@pytest.mark.parametrize(
    "window,front,expected",
    [
        ({"class": "Edit", "hwnd": 9}, 5, True),  # the person works in another program
        ({"class": "Edit", "hwnd": 5}, 5, False),  # the person works in this window
        ({"class": "Edit", "hwnd": 6}, 5, True),  # in another window of the same program: not this one
        ({"class": "Edit", "hwnd": 6}, 7, False),  # in this window's dialog
        ({"class": "#32770", "hwnd": 7}, 6, False),  # in the window this dialog belongs to
        ({"class": "HwndWrapper[app;;1]", "hwnd": 9}, 5, False),  # WPF takes the focus itself
        ({"class": "ApplicationFrameWindow", "hwnd": 9}, 5, True),
        ({"class": "Edit", "hwnd": 9}, None, True),  # nothing in front
    ],
)
def test_background_is_judged_by_window_and_owner_chain(monkeypatch, window, front, expected):
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(desktop, "user32", _User32(front), raising=False)
    assert desktop.background_ok(window) is expected


def test_never_background_off_windows(monkeypatch):
    monkeypatch.setattr(desktop, "IS_WINDOWS", False)
    assert desktop.background_ok({"class": "Edit", "hwnd": 9}) is False


async def test_the_ui_tool_asks_presence_for_a_background_action(monkeypatch):
    window = {"hwnd": 11, "title": "app", "process": "app.exe", "pid": 9, "class": "Edit"}
    monkeypatch.setattr(td.desktop, "find_window", lambda _: window)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: w is window)
    monkeypatch.setattr(td, "_ui_act", lambda w, action, **kw: {"done": "invoked"})
    asked = []

    @contextlib.contextmanager
    def acting(what, background=False):
        asked.append((what, background))
        yield {}

    monkeypatch.setattr(td.presence, "acting", acting)
    async with Client(build_server(Config())) as client:
        done = (
            await client.call_tool("ui", {"window": "app", "action": "invoke", "name": "OK"})
        ).structured_content
    assert done["done"] == "invoked" and asked == [("ui invoke", True)]
