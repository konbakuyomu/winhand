from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from winhand.session import SessionManager, SessionSpec

FAKE_APP = str(Path(__file__).parent / "fake_app.py")


@pytest.fixture(autouse=True)
def winhand_home(tmp_path, monkeypatch):
    monkeypatch.setenv("WINHAND_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture(autouse=True)
def _no_agent_config_of_this_machine(tmp_path, monkeypatch):
    """context() must not read the Codex and Claude Code settings of the machine running the tests."""
    from winhand import workspace

    for var in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(workspace, "managed_claude_md", lambda: str(tmp_path / "no-managed" / "CLAUDE.md"))


@pytest.fixture(autouse=True)
def _fresh_skill_caches(monkeypatch):
    """The projects-with-skills list is remembered for ten minutes: never from an earlier test."""
    from winhand import skills

    monkeypatch.setattr(skills, "_radar_cache", {})
    monkeypatch.setattr(skills, "_others_cache", {})


@pytest.fixture(autouse=True)
def _no_hooks_of_this_machine(tmp_path, monkeypatch):
    """The machine's own Codex / Claude Code hooks never run in tests; test_hooks.py turns its own on."""
    from winhand import hooks

    monkeypatch.setattr(hooks, "settings", lambda: {"sources": []})
    monkeypatch.setattr(hooks, "codex_system_dir", lambda: str(tmp_path / "no-codex-system"))
    monkeypatch.setattr(hooks, "claude_managed_dir", lambda: str(tmp_path / "no-claude-managed"))
    monkeypatch.setattr(
        hooks,
        "codex_legacy_managed_config",
        lambda: str(tmp_path / "no-codex-system" / "managed_config.toml"),
    )


@pytest.fixture(autouse=True)
def _no_harmonia_of_this_machine(tmp_path, monkeypatch):
    """Harmonia's keys on the machine running the tests are never read; test_harmonia.py fakes it."""
    from winhand import harmonia

    monkeypatch.setenv("HARMONIA_HOME", str(tmp_path / "no-harmonia"))
    monkeypatch.setattr(harmonia, "executable", lambda: None)
    monkeypatch.setattr(harmonia, "_known", harmonia._Known())


@pytest.fixture(autouse=True)
def _nobody_at_this_machine(request, monkeypatch):
    """Simulated desktop tests never read when the mouse and keyboard of the machine running them
    were last used, nor show the frame or register the stop keys there: a test that replaced one
    way into presence and not another was decided by whoever typed while it ran (found in the third
    review of 2026-12-12). Tests that need a person set the time themselves (_typed, _typing);
    test_windows_scenarios.py drives the real desktop and keeps all of it."""
    if request.node.path.name == "test_windows_scenarios.py":
        return
    from winhand import presence

    monkeypatch.setattr(presence, "_last_input_tick", lambda: None)
    monkeypatch.setattr(presence, "_show_border", lambda: None)
    monkeypatch.setattr(presence, "start", lambda: None)


@pytest.fixture
def no_guard(monkeypatch):
    """For a test whose window is only a number. On Windows the real BackgroundGuard tries its
    changes on that number, Windows takes none of them, and since the third review of 2026-12-12 an
    action is refused then instead of going on unguarded: seven such tests failed there, and only
    there (CI run 48913994478). Asked for by the tests that need it: the guard itself is tested
    with a window Windows is simulated for, and on real windows in test_windows_scenarios.py."""
    from winhand import desktop

    monkeypatch.setattr(desktop.BackgroundGuard, "apply", lambda self: None)
    monkeypatch.setattr(desktop.BackgroundGuard, "release", lambda self: None)


@pytest.fixture(autouse=True)
def _no_local_mcp_left_over(monkeypatch):
    """Each test starts without the local MCP servers an earlier test's app registered."""
    from winhand import local_mcp

    monkeypatch.setattr(local_mcp, "active", None)
    monkeypatch.setattr(local_mcp, "_own", None)
    monkeypatch.setattr(local_mcp, "_calls", {})
    monkeypatch.setattr(local_mcp, "_listings", {})
    monkeypatch.setattr(local_mcp, "reload_hook", None)
    monkeypatch.setattr(local_mcp, "_stamp", None)


@pytest.fixture
def manager():
    m = SessionManager()
    yield m
    m.stop_all()


@pytest.fixture
def fake_spec():
    def make(transport: str = "pty", **kw) -> SessionSpec:
        env = {"PYTHONUNBUFFERED": "1"}
        return SessionSpec(
            transport=transport, argv=[sys.executable, "-u", FAKE_APP], prompts=[r"^fake> ?$"], env=env, **kw
        )

    return make


def on_windows() -> bool:
    return os.name == "nt"


async def wait_until_exited(manager, session, total_s: float = 150):
    """Keep calling wait_for like a real client does: one call is capped (MAX_WAIT_S) and a
    timeout only means "call again"."""
    import time

    from winhand.session import wait_for

    deadline = time.monotonic() + total_s
    while True:
        r = await wait_for(manager, [session.id], states=["exited"], timeout_s=45, since={session.id: 0})
        if r.get("hit") or time.monotonic() > deadline:
            return r
