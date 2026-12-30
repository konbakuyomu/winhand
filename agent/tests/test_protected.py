"""Only synthetic values and an isolated CLI. No phone or shared machine credentials."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from fastmcp import Client

from winhand import config, harmonia, jobs, redact, winenv
from winhand.activity import ActivityHub, ToolActivity
from winhand.server import build_server

# The test CLI constructs the value at run time. No plaintext in the command or activity.
KEY = "wh-only-" + "split-0123456789"
EXTRA = "other-" + "9087654321"
FAKE = """
import os,sys,time,json
from pathlib import Path
root = Path(os.environ["HARMONIA_HOME"])
args=sys.argv[1:]
if args == ["export", "--help"]:
    print("export --vault vault:variable");sys.exit()
with (root / "calls").open("a") as f:
    f.write(json.dumps(args) + "\\n")
if args != ["export","--vault","test-id:WH_ONLY","--format","json"]:sys.exit(125)
mode=(root/"scenario").read_text()
if mode.startswith("delay"):
    time.sleep(float(mode[5:]))
key="wh-only-"+"split-0123456789"
if mode in ("denied","timeout","vault","variable"):
    print(mode + " " + key,file=sys.stderr);sys.exit(125)
if mode=="bad":
    print("oops "+key);sys.exit()
out={"WH_ONLY":key}
if mode=="extra":out["WH_OTHER"]="other-"+"9087654321"
if mode=="missing":out={}
print(json.dumps(out))
"""
CHILD = """
import sys,os,time
from pathlib import Path
with Path("started").open("a") as f:f.write("1")
v=os.environ["WH_ONLY"]
print("present",len(v),"other","WH_OTHER" in os.environ,flush=True)
sys.stdout.write(v[:8]);sys.stdout.flush()
sys.stderr.write(v[:8]);sys.stderr.flush()
time.sleep(.35)
sys.stdout.write(v[8:]+"\\n");sys.stdout.flush()
sys.stderr.write(v[8:]+"\\n");sys.stderr.flush()
raise RuntimeError(v)
"""


def setup_cli(root: Path, python: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.json").write_text('{"deviceId":"isolated"}')
    (root / "cache.json").write_text('{"vaults":[{"name":"Test","id":"test-id"}]}')
    (root / "scenario").write_text("ok")
    (root / "fixture.py").write_text(FAKE, encoding="utf-8")
    if os.name == "nt":
        cli = root / "harmonia.cmd"
        cli.write_text('@echo off\n"%WH_FIXTURE_PYTHON%" "%~dp0fixture.py" %*\n', encoding="utf8")
    else:
        cli = root / "harmonia"
        cli.write_text(f"#!{python}\n" + FAKE, encoding="utf8")
        cli.chmod(0o700)
    return cli


@pytest.fixture
def machine(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    cli = setup_cli(root, sys.executable)
    monkeypatch.setenv("WH_FIXTURE_PYTHON", sys.executable)
    monkeypatch.setenv("HARMONIA_HOME", str(root))
    monkeypatch.setenv("PATH", str(root) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("WH_OTHER", EXTRA)
    monkeypatch.setattr(harmonia, "executable", lambda: str(cli))
    config.save(config.Config(context={"skills": [], "rules": []}, hooks={"sources": []}))
    (tmp_path / "target.py").write_text(CHILD, encoding="utf8")
    return root


def params(folder):
    return dict(command=sys.executable, args=["target.py"], cwd=str(folder), harmonia=["Test/WH_ONLY"])


def test_default_env_cannot_restore_ambient_credentials(monkeypatch):
    monkeypatch.setattr(winenv, "IS_WINDOWS", True)
    monkeypatch.setattr(winenv, "user_default_environment", lambda: {"WH_TEST_TOKEN": KEY})
    monkeypatch.setenv("WH_OTHER_API_KEY", EXTRA)
    clean = winenv.build_env()
    assert "WH_TEST_TOKEN" not in clean and "WH_OTHER_API_KEY" not in clean
    assert winenv.build_env({"WH_TEST_TOKEN": "explicit"})["WH_TEST_TOKEN"] == "explicit"
    assert redact.current().text("cfut_" + "X" * 48)[1] == 1


@pytest.mark.parametrize(
    "bad",
    [[], ["Test"], ["Test,Prod/WH_ONLY"], ["Test/WH_ONLY", "Prod/wh_only"], ["--all/WH_ONLY"], ["Test/*"]],
)
def test_no_wildcards_or_ambiguous_names(machine, bad):
    with pytest.raises(harmonia.HarmoniaError):
        harmonia.acquire(bad)
    assert not (machine / "calls").exists()


async def test_idle_metadata_is_not_approval(machine, tmp_path):
    async with Client(build_server()) as c:
        await c.list_tools()
        for _ in range(2):
            await c.call_tool("help", {})
            out = (await c.call_tool("context", {})).structured_content
            assert out["harmonia"]["vaults"] == ["Test"] and out["harmonia"]["protection"] == "on_request"
        for tool in ("run", "job_start"):
            conflict = await c.call_tool(tool, {**params(tmp_path), "secrets": ["WH_ONLY"]})
            assert "error" in conflict.structured_content
        denied = await c.call_tool(
            "run", {"command": "harmonia", "args": ["exec", "--all", "--", "test"]}, raise_on_error=False
        )
        assert denied.is_error
    assert not (machine / "calls").exists()


@pytest.mark.parametrize("tool", ["job_start", "run"])
async def test_named_approval_masks_before_disk_and_every_cursor(machine, tmp_path, winhand_home, tool):
    (machine / "scenario").write_text("delay3.4" if tool == "run" else "ok")
    server = build_server()
    hub = ActivityHub(winhand_home / "activity")
    server.middleware.insert(0, ToolActivity(hub))
    async with Client(server) as c:
        status = (await c.call_tool(tool, params(tmp_path))).structured_content
        assert status["state"] == "running"
        job = status["id"]
        if tool == "run":
            assert status["still_running"]
        samples = [status]
        for wait in (0, 0, 12):
            samples.append((await c.call_tool("job_status", {"id": job, "wait_s": wait})).structured_content)
        result = samples[-1]
        assert result["state"] == "finished" and result["exit_code"] == 1, result
        assert f"present {len(KEY)} other False" in result["output"] and "RuntimeError" in result["stderr"]
        samples.append((await c.call_tool("history", {})).structured_content)
        plain = (
            await c.call_tool(
                "run", {"command": sys.executable, "args": ["-c", "import os;print('WH_ONLY' in os.environ)"]}
            )
        ).structured_content
        assert plain["stdout"].strip() == "False"
    redact.reset()
    samples.extend([hub.snapshot(), jobs.status(job), jobs.status(job, since=10)])
    saved = b"\n".join(p.read_bytes() for p in winhand_home.rglob("*") if p.is_file())
    for part in (KEY, KEY[:8], KEY[8:], EXTRA):
        assert part not in json.dumps(samples) and part.encode() not in saved
    assert (tmp_path / "started").read_text() == "1"
    assert len((machine / "calls").read_text().splitlines()) == 1


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("denied", "denied"),
        ("timeout", "timed out"),
        ("vault", "vault"),
        ("variable", "variable"),
        ("extra", "scope"),
        ("missing", "missing"),
        ("bad", "invalid"),
        ("disabled", "disabled"),
        ("broken", "invalid_cache"),
    ],
)
async def test_no_program_or_fallback_on_failure(machine, tmp_path, winhand_home, mode, reason):
    (machine / "scenario").write_text(mode)
    if mode == "disabled":
        config.save(config.Config(redact={"harmonia": False}))
    if mode == "broken":
        (machine / "cache.json").write_text("!")
    (winhand_home / "secrets.env").write_text("WH_ONLY=local-fallback-never-used\n")
    async with Client(build_server()) as c:
        start = (await c.call_tool("job_start", params(tmp_path))).structured_content
        result = (await c.call_tool("job_status", {"id": start["id"], "wait_s": 15})).structured_content
    assert reason in result["error"] and result["exit_code"] == 125, result
    assert KEY not in json.dumps(result)
    assert not (tmp_path / "started").exists()
    assert (winhand_home / "secrets.env").read_text() == "WH_ONLY=local-fallback-never-used\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows background jobs")
async def test_legacy_store_background_output_masked_on_disk(machine, winhand_home, tmp_path):
    (winhand_home / "secrets.env").write_text("WH_ONLY=" + KEY + "\n")
    payload = params(tmp_path)
    payload.pop("harmonia")
    async with Client(build_server()) as c:
        result = (await c.call_tool("job_start", {**payload, "secrets": ["WH_ONLY"]})).structured_content
        result = (await c.call_tool("job_status", {"id": result["id"], "wait_s": 15})).structured_content
    assert result["exit_code"] == 1 and "present" in result["output"]
    for file in (winhand_home / "jobs" / result["id"]).iterdir():
        assert KEY.encode() not in file.read_bytes()
    assert KEY not in json.dumps(result) and not (machine / "calls").exists()
