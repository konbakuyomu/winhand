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
    with presence.acting("ui invoke", background=True) as outer:
        assert outer == {}
        with presence.acting("window focus") as focus:  # keys or text in steps bring the window forward
            assert focus["waited_for_owner_s"] == pytest.approx(presence.IDLE_S - 4.0, abs=0.3)
            with presence.acting("input click") as click:
                assert click == {}  # nobody touched anything since: checked, no second wait
            _person_typed(monkeypatch, clock, 0.5)  # they came back before the click went out
            began = clock[0]
            with pytest.raises(desktop.OwnerBusy, match="owner_active.*input click"):
                with presence.acting("input click"):
                    pass
            assert clock[0] - began == pytest.approx(presence.WAIT_S, abs=0.3)
        _person_typed(monkeypatch, clock, 4.0)
        with presence.acting("window focus") as again:  # a second foreground step waits again
            assert "waited_for_owner_s" in again
            with presence.acting("ui set_value", background=True) as inner:
                assert inner == {}  # a background step inside waits for nobody
    _person_typed(monkeypatch, clock, 4.0)
    with presence.acting("input click") as fresh:  # nesting state does not leak out
        assert "waited_for_owner_s" in fresh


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
