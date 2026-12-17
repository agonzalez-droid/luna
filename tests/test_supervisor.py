"""Supervisor tests. Nothing here spawns Luna: children are `python -c` sleepers."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from luna import supervisor as sv

PY = sys.executable


# ------------------------------------------------------------------ table

def test_build_procs_base_table_and_order():
    procs = sv.build_procs(env={}, py="py")
    assert list(procs) == ["collector", "valuation", "risk", "quant", "property", "code", "deals",
                           "tools", "scheduler", "telegram"]
    assert procs["deals"] == ["py", "-m", "luna.services.deals.service", "--serve"]
    assert procs["risk"] == ["py", "-m", "luna.services.quant.risk_api"]
    assert list(procs).index("risk") < list(procs).index("quant")   # Risk Officer first
    assert "discord" not in procs and "voice" not in procs
    assert procs["valuation"][-2:] == ["luna.services.valuation.service", "--serve"]   # binds ENV.bind_host itself


def test_build_procs_env_flags():
    procs = sv.build_procs(env={"DISCORD_BOT_TOKEN": "x", "LUNA_VOICE": "1", "LUNA_BIND": "0.0.0.0"}, py="py")
    assert procs["discord"] == ["py", "-m", "luna.tools.discord_bot"]
    assert procs["voice"] == ["py", "-m", "luna.tools.voice"]
    assert "--serve" in procs["valuation"]
    assert "voice" not in sv.build_procs(env={"LUNA_VOICE": "0"}, py="py")
    assert "voice" in sv.build_procs(env={"LUNA_VOICE": "true"}, py="py")


def test_select_only_and_except():
    procs = sv.build_procs(env={}, py="py")
    assert list(sv.select_procs(procs, only="quant,risk")) == ["risk", "quant"]   # table order kept
    out = sv.select_procs(procs, exclude="telegram, scheduler")
    assert "telegram" not in out and "scheduler" not in out and "risk" in out
    assert list(sv.select_procs(procs, only="risk,quant,tools", exclude="tools")) == ["risk", "quant"]
    with pytest.raises(ValueError):
        sv.select_procs(procs, only="nope")
    with pytest.raises(ValueError):
        sv.select_procs(procs, exclude="nope")


def test_load_dotenv_does_not_override(tmp_path: Path):
    f = tmp_path / ".env"
    f.write_text("# comment\nA=1\nB='quoted'\nC=x=y\nBROKEN\n")
    env = {"A": "keep"}
    sv.load_dotenv(f, env)
    assert env == {"A": "keep", "B": "quoted", "C": "x=y"}
    assert sv.load_dotenv(tmp_path / "missing", {"Z": "1"}) == {"Z": "1"}


def test_cli_list_and_unknown(capsys):
    assert sv.main(["--list", "--only", "risk"]) == 0
    assert "luna.services.quant.risk_api" in capsys.readouterr().out
    assert sv.main(["--only", "nope", "--list"]) == 2


# --------------------------------------------------------------- rotation

def test_rotate_if_needed_caps_and_keeps(tmp_path: Path):
    log = tmp_path / "proc_x.log"
    assert sv.rotate_if_needed(log, cap=100, keep=3) is False     # missing file: nothing to do
    plog = sv.ProcLog(log, cap=100, keep=3)
    for i in range(10):
        plog.write(f"gen{i}:" + "x" * 95 + "\n")                 # each write pushes it past the cap
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["proc_x.log", "proc_x.log.1", "proc_x.log.2", "proc_x.log.3"]
    assert log.stat().st_size < 100 + 110                          # one record after the rotation
    assert (tmp_path / "proc_x.log.1").read_text().startswith("gen8")   # .1 is the newest copy
    assert (tmp_path / "proc_x.log.3").read_text().startswith("gen6")   # .3 the oldest kept; gen0-5 gone


# ------------------------------------------------------------- lifecycle

def _sleeper(seconds: float, rc: int = 0) -> list[str]:
    return [PY, "-c", f"import sys,time; print('up', flush=True); time.sleep({seconds}); sys.exit({rc})"]


def _wait(cond, timeout: float = 10.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_restart_with_backoff_and_logs(tmp_path: Path):
    procs = {"crashy": _sleeper(0.1, rc=3), "steady": _sleeper(30)}
    sup = sv.Supervisor(procs, root=tmp_path, backoff_start=0.2, backoff_max=1.0, healthy_after=1000)
    try:
        sup.start_all()
        assert _wait(lambda: sup.children["crashy"].poll() is not None)
        t0 = time.time()
        assert sup.tick(now=t0) == []                      # exit noticed, restart scheduled 0.2s out
        assert sup.backoff["crashy"] == 0.4                # doubled for next time
        assert sup.tick(now=t0 + 0.1) == []                # not yet
        assert sup.tick(now=t0 + 0.3) == ["crashy"]        # restarted
        assert sup.restarts == {"crashy": 1, "steady": 0}
        assert sup.children["steady"].poll() is None       # untouched
        assert _wait(lambda: (tmp_path / "data/logs/proc_crashy.log").exists()
                     and "up" in (tmp_path / "data/logs/proc_crashy.log").read_text())
        text = (tmp_path / "data/logs/proc_crashy.log").read_text()
        assert "exited rc=3" in text and text.count("start crashy") == 2
        assert (tmp_path / "data/run/supervisor.json").exists()
    finally:
        sup.stop_all(grace=3)
    assert all(p.poll() is not None for p in sup.children.values())


def test_backoff_resets_after_healthy_run(tmp_path: Path):
    sup = sv.Supervisor({"s": _sleeper(30)}, root=tmp_path, backoff_start=0.5, healthy_after=0.0)
    try:
        sup.start_all()
        sup.backoff["s"] = 8.0
        sup.tick(now=time.time() + 1)
        assert sup.backoff["s"] == 0.5
    finally:
        sup.stop_all(grace=3)


def test_stop_all_terminates_children(tmp_path: Path):
    sup = sv.Supervisor({"a": _sleeper(60), "b": _sleeper(60)}, root=tmp_path)
    sup.start_all()
    pids = [p.pid for p in sup.children.values()]
    sup.stop_all(grace=5)
    assert all(p.poll() is not None for p in sup.children.values())
    if os.name != "nt":   # os.kill(pid, 0) is not a liveness probe on Windows; poll() above is the proof there
        for pid in pids:
            with pytest.raises((ProcessLookupError, PermissionError, OSError)):
                os.kill(pid, 0)
    assert sup.stopping and sup.tick() == []              # no restarts after stop


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM delivery differs on Windows")
def test_sigterm_stops_supervisor_and_children(tmp_path: Path):
    # Run a real supervisor as a subprocess with one sleeper child, then SIGTERM it.
    code = (
        "import sys, time; sys.path.insert(0, %r)\n"
        "from luna import supervisor as sv\n"
        "from pathlib import Path\n"
        "procs = {'kid': [sys.executable, '-c', 'import time; time.sleep(60)']}\n"
        "sys.exit(sv.Supervisor(procs, root=Path(%r)).run(poll=0.2))\n"
    ) % (str(sv.ROOT), str(tmp_path))
    p = subprocess.Popen([PY, "-c", code])
    state = tmp_path / "data/run/supervisor.json"
    assert _wait(state.exists)
    import json
    kid_pid = json.loads(state.read_text())["children"]["kid"]["pid"]
    p.send_signal(__import__("signal").SIGTERM)
    assert p.wait(timeout=15) == 0
    assert _wait(lambda: not _alive(kid_pid))
    assert "terminate kid" in (tmp_path / "data/logs/proc_kid.log").read_text()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # Still a zombie? On POSIX, reaping is the parent's job; the parent is gone, so init reaps.
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def test_proclog_keeps_draining_when_rotation_fails(tmp_path, monkeypatch):
    from luna import supervisor as sv
    log = sv.ProcLog(tmp_path / "proc_x.log", cap=10, keep=2)
    log.write("0123456789abc\n")                       # over cap: next write wants to rotate

    def boom(*a, **k):
        raise PermissionError("held open by a viewer")
    monkeypatch.setattr(sv, "rotate_if_needed", boom)
    log.write("still here\n")                          # must not raise
    log.write("and here\n")
    text = (tmp_path / "proc_x.log").read_text()
    assert "still here" in text and "and here" in text
    assert text.count("log rotation skipped") == 1     # warned once, not per line
