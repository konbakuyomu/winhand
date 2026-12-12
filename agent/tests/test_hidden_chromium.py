"""Epic 004 / Issue 004, found at the acceptance on the owner's PC (2026-12-12): a Chromium or
Electron window that is minimized or completely covered takes the foreground by itself as soon as
one of its controls is worked through UI Automation, and UI Automation's SetFocus brings any window
to the front. So a ui action on such a window is refused with BACKGROUND_UNAVAILABLE before
anything is done, and ui focus is a foreground step that says it brought the window forward.

The Windows parts are simulated here.
"""

from __future__ import annotations

import contextlib
import ctypes

import pytest
from fastmcp.client import Client
from test_review_round4 import _control, _fake_window, _snapshot

from winhand import desktop, uia
from winhand import tools_desktop as td
from winhand.config import Config
from winhand.server import build_server

# ------------------------------------------------------------------ what is left in sight


@pytest.mark.parametrize(
    "covers,left",
    [
        ([], [(0, 0, 100, 100)]),
        ([(200, 0, 300, 100)], [(0, 0, 100, 100)]),  # beside it
        ([(100, 0, 200, 100)], [(0, 0, 100, 100)]),  # touching its edge
        ([(-10, -10, 110, 110)], []),  # one window over all of it
        ([(0, 0, 100, 100)], []),  # exactly as large
        ([(-10, -10, 110, 60), (-10, 60, 110, 110)], []),  # two halves
        ([(-10, -10, 60, 110), (40, -10, 110, 110)], []),  # overlapping halves
        ([(-10, -10, 110, 99)], [(0, 99, 100, 100)]),  # one row of pixels in sight
        ([(-10, -10, 88, 110)], [(88, 0, 100, 100)]),  # a strip at the right
        ([(20, 20, 80, 80)], [(0, 0, 100, 20), (0, 80, 100, 100), (0, 20, 20, 80), (80, 20, 100, 80)]),
        ([(20, 20, 80, 80), (0, 0, 100, 20), (0, 80, 100, 100), (0, 20, 20, 80), (80, 20, 100, 80)], []),
    ],
)
def test_what_other_windows_leave_in_sight(covers, left):
    assert desktop._uncovered((0, 0, 100, 100), covers) == left


def test_a_window_without_area_has_nothing_in_sight():
    assert desktop._uncovered((50, 0, 50, 100), []) == []


class _Rect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]  # fmt: skip


class _Desk:
    """user32 as out_of_sight uses it: a screen of 1000 x 800, windows front to back."""

    def __init__(self, windows):
        self.windows = windows  # [(hwnd, rect, {flags})]
        self.by = {h: (rect, flags) for h, rect, flags in windows}

    def _flag(self, hwnd, name):
        return self.by[hwnd.value][1].get(name)

    def IsIconic(self, hwnd):
        return bool(self._flag(hwnd, "minimized"))

    def IsWindowVisible(self, hwnd):
        return not self._flag(hwnd, "hidden")

    def GetWindowRect(self, hwnd, rect):
        r = rect._obj
        r.left, r.top, r.right, r.bottom = self.by[hwnd.value][0]
        return True

    def GetSystemMetrics(self, index):
        return {76: 0, 77: 0, 78: 1000, 79: 800}[index]

    def GetWindowLongPtrW(self, hwnd, index):
        assert index == desktop.GWL_EXSTYLE
        style = 0x100
        if self._flag(hwnd, "click_through"):
            style |= 0x20
        if self._flag(hwnd, "alpha") is not None or self._flag(hwnd, "layered"):
            style |= 0x80000
        return style

    def GetLayeredWindowAttributes(self, hwnd, key, alpha, flags):
        value = self._flag(hwnd, "alpha")
        if value is None:
            return False  # drawn with UpdateLayeredWindow
        alpha._obj.value, flags._obj.value = value, 0x2
        return True

    def EnumWindows(self, each, _):
        for hwnd, _rect, _flags in self.windows:
            if not each(hwnd, 0):
                return False
        return True


def _desk(monkeypatch, windows):
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(desktop, "_dpi_aware", lambda: None)
    monkeypatch.setattr(desktop, "RECT", _Rect, raising=False)  # defined on Windows only
    monkeypatch.setattr(desktop, "WNDENUMPROC", lambda fn: fn, raising=False)
    monkeypatch.setattr(desktop, "user32", _Desk(windows), raising=False)
    cloaked = {h for h, _rect, flags in windows if flags.get("cloaked")}
    monkeypatch.setattr(desktop, "_cloaked", lambda hwnd: hwnd.value in cloaked)


APP = (7, (0, 0, 600, 700), {})


@pytest.mark.parametrize(
    "above,below,expected",
    [
        ([], [], None),  # nothing over it
        ([(5, (-10, -10, 610, 710), {})], [], "covered"),
        (
            [(5, (100, 100, 300, 300), {})],
            [(8, (0, 0, 900, 900), {})],
            None,
        ),  # a small one over it, a big one below
        # as on the owner's PC: a maximized window and the taskbar together, the app reaching under the taskbar
        ([(4, (0, 690, 1000, 800), {}), (5, (-8, -8, 1008, 698), {})], [], "covered"),
        ([(5, (-10, -10, 480, 710), {})], [], None),  # a strip of it in sight
        ([(5, (-10, -10, 610, 710), {"hidden": True})], [], None),
        ([(5, (-10, -10, 610, 710), {"minimized": True})], [], None),
        ([(5, (-10, -10, 610, 710), {"cloaked": True})], [], None),  # on another virtual desktop
        ([(5, (-10, -10, 610, 710), {"click_through": True})], [], None),  # an overlay
        ([(5, (-10, -10, 610, 710), {"alpha": 200})], [], None),  # translucent
        ([(5, (-10, -10, 610, 710), {"alpha": 255})], [], "covered"),
        ([(5, (-10, -10, 610, 710), {"layered": True})], [], None),  # draws its own shape
        ([], [(8, (-10, -10, 610, 710), {})], None),  # what lies below it covers nothing
    ],
)
def test_a_window_is_out_of_sight_when_those_above_cover_all_of_it(monkeypatch, above, below, expected):
    _desk(monkeypatch, [*above, APP, *below])
    assert desktop.out_of_sight(7) == expected


def test_minimized_off_screen_and_unknown_windows(monkeypatch):
    _desk(monkeypatch, [(7, (0, 0, 600, 700), {"minimized": True})])
    assert desktop.out_of_sight(7) == "minimized"
    _desk(monkeypatch, [(7, (1200, 0, 1800, 700), {})])  # beyond the screen's edge
    assert desktop.out_of_sight(7) == "covered"
    _desk(monkeypatch, [(5, (0, 0, 1000, 800), {}), (7, (0, 0, 600, 700), {})])
    desktop.user32.windows = desktop.user32.windows[:1]  # not among the top-level windows
    assert desktop.out_of_sight(7) == "unknown"  # not "some of it is in sight" (None until 2026-12-12)
    monkeypatch.setattr(desktop, "IS_WINDOWS", False)
    assert desktop.out_of_sight(7) is None


# ------------------------------------------------------------------ ui: refused instead of coming forward


def _chromium(monkeypatch, state, in_front=False, cls="Chrome_WidgetWin_1"):
    window = _fake_window(monkeypatch, **{"class": cls})
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: in_front)
    monkeypatch.setattr(td.desktop, "out_of_sight", lambda hwnd: state)
    monkeypatch.setattr(td.desktop, "window_action", lambda *a, **k: pytest.fail("took the foreground"))
    monkeypatch.setattr(td.desktop, "input_action", lambda *a, **k: pytest.fail("used the real mouse"))
    monkeypatch.setattr(
        uia, "snapshot", _snapshot([_control("切换视图", patterns=["Invoke", "Value", "Toggle"])])
    )
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    return window


@pytest.mark.parametrize(
    "state,said",
    [
        ("covered", "this window is completely covered by other windows"),
        ("minimized", "this window is minimized"),
    ],
)
@pytest.mark.parametrize("action", ["invoke", "toggle", "set_value"])
async def test_a_chromium_window_out_of_sight_is_not_worked_in_the_background(
    monkeypatch, state, said, action
):
    _chromium(monkeypatch, state)
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("worked the control"))
    monkeypatch.setattr(
        td.desktop, "require_operable", lambda *a: pytest.fail("asked the person to approve it")
    )
    async with Client(build_server(Config())) as client:
        refused = (
            await client.call_tool(
                "ui", {"window": "app", "action": action, "name": "切换视图", "value": "x"}
            )
        ).structured_content
    assert refused["error"].startswith(f"BACKGROUND_UNAVAILABLE: {said}, and a Chromium or Electron window")
    assert "nothing was done" in refused["error"] and "window(action='focus')" in refused["error"]
    assert "command line" in refused["error"]


@pytest.mark.parametrize(
    "state,in_front,cls",
    [
        (None, False, "Chrome_WidgetWin_1"),  # part of it in sight: measured, it stays behind
        ("covered", True, "Chrome_WidgetWin_1"),  # in front already (under a topmost window, say)
        ("covered", False, "WindowsForms10.Window.8.app"),  # only Chromium parks what nobody sees
        ("minimized", False, "ApplicationFrameWindow"),
    ],
)
async def test_other_windows_and_chromium_in_sight_are_worked_as_before(monkeypatch, state, in_front, cls):
    _chromium(monkeypatch, state, in_front=in_front, cls=cls)
    worked = []
    monkeypatch.setattr(
        uia, "act", lambda element, verb, *a, **k: worked.append((verb, k.get("hwnd"))) or "invoked"
    )
    async with Client(build_server(Config())) as client:
        done = (
            await client.call_tool(
                "ui", {"window": "app", "action": "invoke", "name": "切换视图", "verify_wait_s": 0}
            )
        ).structured_content
    assert done["done"] == "invoked" and worked == [("invoke", 11)]  # under BackgroundGuard for window 11


async def test_steps_stop_at_a_chromium_window_out_of_sight(monkeypatch):
    _chromium(monkeypatch, "covered")
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("worked the control"))
    monkeypatch.setattr(td.desktop, "screenshot", lambda *a, **k: (b"\x89PNG", "png", {"width": 1}))
    steps = [{"action": "invoke", "name": "切换视图"}, {"action": "invoke", "name": "切换视图"}]
    async with Client(build_server(Config())) as client:
        out = (await client.call_tool("ui", {"window": "app", "steps": steps})).structured_content
    assert [s["step"] for s in out["steps"]] == [1] and "step 1 failed" in out["stopped"]
    assert out["steps"][0]["error"].startswith("BACKGROUND_UNAVAILABLE: this window is completely covered")


# ------------------------------------------------------------------ ui focus is a foreground step


@pytest.mark.parametrize("behind", [True, False])
async def test_focus_brings_the_window_forward_first_and_says_so(monkeypatch, behind):
    """2026-12-12 on the owner's PC: SetFocus brought a WinForms window, a Store app and Obsidian to
    the front every time (8 of 8), under BackgroundGuard too. It was called a background action."""
    _fake_window(monkeypatch)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("姓名", "Edit", patterns=["Value"])]))
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    front = [not behind]
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: front[0])
    order = []

    def window_action(*a, **k):
        order.append(("window", *a))
        front[0] = True
        return {}

    monkeypatch.setattr(td.desktop, "window_action", window_action)
    monkeypatch.setattr(
        uia, "act", lambda element, verb, *a, **k: order.append((verb, k.get("hwnd"))) or "focused"
    )
    asked = []

    @contextlib.contextmanager
    def acting(what, background=False):
        asked.append((what, background))
        yield {}

    monkeypatch.setattr(td.desktop, "background_ok", lambda w: True)
    monkeypatch.setattr(td.presence, "acting", acting)
    async with Client(build_server(Config())) as client:
        done = (
            await client.call_tool(
                "ui", {"window": "app", "action": "focus", "name": "姓名", "verify_wait_s": 0}
            )
        ).structured_content
    assert asked == [("ui focus", False)]  # waits for the person, however far behind the window is
    assert order == [
        ("window", 11, "focus"),
        ("focus", None),
    ]  # in front first; no guard to keep the focus out
    assert done["done"] == ("focused; the window was brought to the front for it" if behind else "focused")


async def test_focus_does_nothing_when_the_window_may_not_come_forward(monkeypatch):
    _fake_window(monkeypatch)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("姓名", "Edit", patterns=["Value"])]))
    busy = desktop.OwnerBusy("owner_active: the person at this computer is using the mouse or keyboard")

    def focus(*args, **kwargs):
        raise busy

    monkeypatch.setattr(td.desktop, "window_action", focus)
    monkeypatch.setattr(uia, "act", lambda *a, **k: pytest.fail("set the focus all the same"))
    async with Client(build_server(Config())) as client:
        out = (
            await client.call_tool("ui", {"window": "app", "action": "focus", "name": "姓名"})
        ).structured_content
    assert out["error"] == str(busy)


async def test_a_focus_step_is_never_background(monkeypatch):
    window = _fake_window(monkeypatch)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: w is window)
    monkeypatch.setattr(td, "_ui_act", lambda w, action, **kw: {"done": action})
    monkeypatch.setattr(td.desktop, "screenshot", lambda *a, **k: (b"\x89PNG", "png", {"width": 1}))
    asked = []

    @contextlib.contextmanager
    def acting(what, background=False):
        asked.append((what, background))
        yield {}

    monkeypatch.setattr(td.presence, "acting", acting)
    steps = [{"action": "set_value", "name": "OK", "value": "x"}, {"action": "focus", "name": "OK"}]
    async with Client(build_server(Config())) as client:
        await client.call_tool("ui", {"window": "app", "steps": steps})
    assert asked == [("ui step 1 set_value", True), ("ui step 2 focus", False)]
