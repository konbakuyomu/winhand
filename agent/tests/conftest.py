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
    from winhand import guard, workspace

    # pytest's default temp root on Windows is often inside a user profile with its own guards.
    load = guard.load

    def test_rules(path, base=None):
        if base and Path(base) in tmp_path.parents:
            return None
        return load(path, base)

    monkeypatch.setattr(guard, "load", test_rules)

    # Without overrides both hosts still load plugins from the user's real home.
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(tmp_path))
    for var in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR"):
        monkeypatch.delenv(var, raising=False)
    # Pytest's temporary directory can itself be below a real profile with .claude/CLAUDE.md.
    levels = workspace._levels
    monkeypatch.setattr(
        workspace,
        "_levels",
        lambda start: (
            [d for d in levels(start) if Path(d) not in tmp_path.parents]
            if Path(start).is_relative_to(tmp_path)
            else levels(start)
        ),
    )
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
