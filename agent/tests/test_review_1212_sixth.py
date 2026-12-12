"""Epic 004 / Issue 004, the sixth review of 2026-12-12: what the fifth one's fix for the dialog
that asks the person left open. The look at them and the decision to open the dialog each had a
turn of their own at the lock, so an allowance that ran out, or a dialog that closed, between the
two opened one unasked. And the dialog is another process: the stop keys pressed while it started
did not keep it from coming up.

The Windows parts are simulated here; test_windows_scenarios.py drives the real thing.
"""

from __future__ import annotations

import sys
import types
from concurrent.futures import Future

import pytest
from fastmcp.client import Client
from test_approvals import fresh  # noqa: F401 - the fixture: nothing allowed or refused yet
from test_no_silent_foreground import _typed, _typing, clock  # noqa: F401 - the fixture
from test_review_1212_fifth import _click_brings_forward, program  # noqa: F401 - the fixture
from test_review_1212_third import desk  # noqa: F401 - the fixture
from test_review_round4 import _control, _fake_window, _snapshot

from winhand import approvals, config, desktop, presence, secret_prompt, uia
from winhand import tools_desktop as td
from winhand.approvals import App
from winhand.config import Config
from winhand.server import build_server

APP = App("app.exe", "App", "app", 7)

# ------------------------------------------------------------------ asked where it is decided


def test_the_dialog_is_asked_about_where_it_is_decided(monkeypatch, clock, program):  # noqa: F811
    """A look that came too early saw the program allowed (a password manager's ten minutes, about
    to run out): nothing to give way for. The decision right after it opened the dialog under
    their hands."""
    monkeypatch.setattr(approvals, "status", lambda exe, console=False: "session")  # the early look
    _typing(monkeypatch, clock)
    with presence.acting("ui invoke", background=True):
        with pytest.raises(desktop.OwnerBusy, match="they were not asked to allow app.exe"):
            desktop.require_operable(11, "控件操作：invoke")
    assert program == []


def test_a_dialog_that_closed_meanwhile_is_not_followed_by_one_unasked(monkeypatch, clock, program):  # noqa: F811
    """One was open when the call looked (theirs to answer: no giving way for it) and ended
    unanswered before the call got to wait for it: the next one opened without a look at them."""
    _typing(monkeypatch, clock)
    monkeypatch.setitem(approvals._pending, "app.exe", Future())
    before, seen = desktop._before_asking(APP, "控件操作：invoke"), []

    def looked(new):
        seen.append(new)
        if not new:
            approvals._pending.pop("app.exe")  # nobody answered it: gone
        before(new)

    with pytest.raises(desktop.OwnerBusy, match="they were not asked to allow app.exe"):
        approvals.check(APP, "控件操作：invoke", before=looked)
    assert seen == [False, True] and program == []


def test_the_look_is_taken_once_and_the_dialog_opens_right_after(monkeypatch, clock, program):  # noqa: F811
    _typed(monkeypatch, clock, 30)
    seen = []
    approvals.check(APP, "控件操作：invoke", before=lambda new: seen.append((new, list(program))))
    assert seen == [(True, [])] and program == ["控件操作：invoke"]  # looked first, then asked
    approvals.check(APP, "控件操作：invoke", before=lambda new: pytest.fail("allowed: nothing to ask"))


def test_a_dialog_another_call_opened_meanwhile_is_waited_for(monkeypatch, clock, program):  # noqa: F811
    """While this call looked at the person, another one opened the dialog: this one waits for
    that answer and opens no second dialog."""
    _typed(monkeypatch, clock, 30)
    theirs = Future()

    def looked(new):
        assert new
        approvals._pending["app.exe"] = theirs
        theirs.set_result("session")

    approvals.check(APP, "控件操作：invoke", before=looked)  # allowed by the other call's answer
    approvals._pending.pop("app.exe", None)
    assert program == []


# ------------------------------------------------------------------ the stop keys while it starts


class _Widget:
    def __init__(self, calls):
        self.calls = calls

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append(name)


def _tk(monkeypatch):
    calls: list[str] = []
    widget = lambda *a, **k: _Widget(calls)  # noqa: E731
    monkeypatch.setitem(
        sys.modules, "tkinter", types.SimpleNamespace(Frame=widget, Label=widget, Button=widget)
    )
    return calls


def test_the_dialog_does_not_show_itself_after_the_stop_keys(monkeypatch):
    """Its process takes a moment to start; the caller looked at the stop keys before that."""
    calls = _tk(monkeypatch)
    monkeypatch.setattr(secret_prompt, "_stop_keys_hold", lambda: True)
    assert secret_prompt._approval_dialog(_Widget(calls), {"name": "App", "exe": "app.exe"}) == "stopped"
    assert not {"deiconify", "lift", "focus_set", "mainloop"} & set(calls)
    monkeypatch.setattr(secret_prompt, "_stop_keys_hold", lambda: False)
    assert secret_prompt._approval_dialog(_Widget(calls), {"name": "App", "exe": "app.exe"}) == "deny"
    assert calls[-4:] == ["deiconify", "lift", "focus_set", "mainloop"]  # shown; nobody chose


def test_the_dialogs_process_reads_the_stop_keys_pressed_in_another():
    config.home().mkdir(parents=True, exist_ok=True)
    assert not secret_prompt._stop_keys_hold()
    try:
        presence.stop_pressed()  # where the stop keys are held: it writes the moment to a file
        presence._stopped = None  # this process never saw them itself
        assert secret_prompt._stop_keys_hold()
    finally:
        presence.resume()
    assert not secret_prompt._stop_keys_hold()


def test_its_word_for_the_stop_keys_is_not_taken_for_a_refusal(monkeypatch):
    monkeypatch.setattr(secret_prompt, "_run_dialog", lambda payload, timeout_s, on_shown=None: "stopped")
    assert secret_prompt.ask_approval("App", "app.exe", "app", "x") == "stopped"
    monkeypatch.setattr(secret_prompt, "_run_dialog", lambda payload, timeout_s, on_shown=None: "what")
    assert secret_prompt.ask_approval("App", "app.exe", "app", "x") == "deny"


def test_a_dialog_the_stop_keys_kept_shut_says_so_and_refuses_nothing(monkeypatch, clock, program):  # noqa: F811
    monkeypatch.setattr(secret_prompt, "ask_approval", lambda *a, **k: "stopped")
    _typed(monkeypatch, clock, 30)
    with pytest.raises(desktop.OwnerStopped, match="it was not shown, they were not asked, nothing was sent"):
        desktop.require_operable(11, "控件操作：invoke")
    assert approvals.status("app.exe") == "ask" and "app.exe" not in approvals._pending  # not a refusal


# ------------------------------------------------------------------ what the review suggested


def test_a_real_refusal_after_the_click_does_not_say_nothing_was_sent(monkeypatch, clock, desk):  # noqa: F811
    """The approval's own words are "Nothing was sent." (approvals.check); the note about the click
    came after them and contradicted them."""
    _typed(monkeypatch, clock, 30)
    _click_brings_forward(monkeypatch, desk, 12)
    operable = desktop.require_operable

    def refused(hwnd, *a, **k):
        if hwnd == 12:
            raise approvals.NotOperable(
                "The person refused to let the AI operate App. Nothing was sent. Ask them."
            )
        return operable(hwnd, *a, **k)

    monkeypatch.setattr(desktop, "require_operable", refused)
    with pytest.raises(approvals.NotOperable) as said:
        desktop.input_action("type", 5, 6, text="x", coordinates="screen")
    assert str(said.value) == (
        "The person refused to let the AI operate App. No text was sent. Ask them. [Before this, the "
        "click at (5, 6) went out; no text was typed. Look before clicking there again.]"
    )


async def test_the_closing_picture_of_steps_has_what_the_steps_left(monkeypatch, clock):  # noqa: F811
    """It can ask about a password manager's window, which waits for the person: with a 2 s of its
    own, after the steps had used theirs."""
    _fake_window(monkeypatch)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(td.desktop, "background_ok", lambda w: False)  # the window they work in
    monkeypatch.setattr(td.desktop, "in_front", lambda hwnd: True)
    monkeypatch.setattr(uia, "snapshot", _snapshot([_control("姓名", "Edit", patterns=["Value"])]))
    monkeypatch.setattr(uia, "refresh", lambda e: None)
    monkeypatch.setattr(uia, "act", lambda *a, **k: "value set")
    seen = {}

    def picture(*a, **k):
        seen.update(call=getattr(presence._local, "call", False), left=presence._local.left)
        raise desktop.DesktopError("none here")

    monkeypatch.setattr(td.desktop, "screenshot", picture)
    _typed(monkeypatch, clock, 3.5)
    steps = [{"action": "set_value", "name": "姓名", "value": "a"}]
    async with Client(build_server(Config())) as client:
        out = (
            await client.call_tool("ui", {"window": "app", "steps": steps, "verify_wait_s": 0})
        ).structured_content
    assert out["steps"][0]["waited_for_owner_s"] == 1.5 and out["screenshot"] == "no picture: none here"
    assert seen == {"call": True, "left": pytest.approx(0.5)}
