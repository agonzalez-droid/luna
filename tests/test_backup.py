"""Backup tests. Offline; conftest's temp LUNA_HOME is PATHS.data's root, backups go to tmp_path."""
from __future__ import annotations

import os
import tarfile
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

from luna.core import audit
from luna.core.config import PATHS
from luna.skills import backup


@pytest.fixture
def seeded():
    PATHS.ensure()
    (PATHS.records / "proposal_test1.json").write_text("{}")
    (PATHS.logs / "luna.jsonl").write_text("log line\n")
    (PATHS.store / "prices.parquet").write_bytes(b"PAR1")
    (PATHS.store / "prices.parquet.bak").write_bytes(b"OLD")
    (PATHS.data / "redteam_sandbox").mkdir(exist_ok=True)
    (PATHS.data / "redteam_sandbox" / "x").write_text("x")
    yield
    for p in (PATHS.records / "proposal_test1.json", PATHS.logs / "luna.jsonl", PATHS.store / "prices.parquet",
              PATHS.store / "prices.parquet.bak", PATHS.data / "redteam_sandbox" / "x"):
        if p.exists():
            try:
                p.unlink()
            except PermissionError:   # Windows: a logging handler may still hold luna.jsonl
                pass


def test_run_backup_excludes_logs_and_bak_and_verifies(seeded, tmp_path, monkeypatch):
    monkeypatch.delenv("LUNA_BACKUP_RCLONE_REMOTE", raising=False)
    out = backup.run_backup(str(tmp_path / "bk"))
    p = Path(out["archive"])
    assert p.exists() and p.name.startswith("luna_data_") and p.suffix == ".tgz"
    assert out["verified"] and out["members"] > 0 and out["bytes"] > 0
    assert out["offbox"] == "local only" and out["pruned"] == [] and out["kept"] == 1
    with tarfile.open(p) as t:
        names = t.getnames()
    assert "data/records/proposal_test1.json" in names
    assert "data/store/prices.parquet" in names
    assert not any("/logs" in n or n.endswith(".bak") or "redteam_sandbox" in n for n in names)
    assert not list((tmp_path / "bk").glob("*.part"))
    row = next(r for r in audit.recent(5) if r["action"] == "run_backup")
    assert row["tier"] == 1


def test_default_dir_inside_data_is_not_archived_into_itself(seeded, monkeypatch):
    monkeypatch.delenv("LUNA_BACKUP_DIR", raising=False)
    monkeypatch.delenv("LUNA_BACKUP_RCLONE_REMOTE", raising=False)
    first = backup.run_backup()
    second = backup.run_backup()
    assert Path(first["archive"]).parent == PATHS.data / "backups"
    with tarfile.open(second["archive"]) as t:
        names = t.getnames()
    assert not any("backups" in n for n in names)
    for f in (PATHS.data / "backups").glob("*.tgz"):
        f.unlink()


def _touch(d: Path, day: date, hhmm: str = "0330") -> Path:
    p = d / f"luna_data_{day.strftime('%Y%m%d')}_{hhmm}.tgz"
    p.write_bytes(b"x")
    return p


def test_plan_prune_keeps_7_daily_plus_4_weekly(tmp_path):
    today = date(2026, 10, 29)   # a Thursday
    arcs = [_touch(tmp_path, today - timedelta(days=i)) for i in range(60)]
    arcs.append(_touch(tmp_path, today, "1200"))   # a second one today: newest of the day wins
    keep, prune = backup.plan_prune(arcs, today)
    names = sorted(p.name for p in keep)
    daily = [f"luna_data_{(today - timedelta(days=i)).strftime('%Y%m%d')}" for i in range(7)]
    for d in daily:
        assert any(n.startswith(d) for n in names), d
    assert "luna_data_20261029_1200.tgz" in names and "luna_data_20261029_0330.tgz" not in names
    # weekly: the newest archive of each of the last 4 ISO weeks; the current week's is already a daily
    weeks = {backup._stamp(p).isocalendar()[:2] for p in keep}
    assert len(weeks) == 4
    assert len(keep) <= 7 + 4 and len(prune) == len(arcs) - len(keep)
    assert set(keep).isdisjoint(prune) and set(keep) | set(prune) == set(arcs)


def test_prune_runs_on_backup(tmp_path, monkeypatch, seeded):
    monkeypatch.delenv("LUNA_BACKUP_RCLONE_REMOTE", raising=False)
    d = tmp_path / "bk"
    d.mkdir()
    today = date.today()
    for i in range(1, 40):
        _touch(d, today - timedelta(days=i))
    out = backup.run_backup(str(d))
    assert len(out["pruned"]) > 0
    assert out["kept"] == len(backup._archives(d)) <= 11
    assert Path(out["archive"]).exists()


def test_backup_status_flags_48h(tmp_path):
    d = tmp_path / "bk"
    d.mkdir()
    s = backup.backup_status(str(d))
    assert s["count"] == 0 and s["stale"] and "no backup yet" in s["note"]
    old = _touch(d, date.today() - timedelta(days=5))
    os.utime(old, (time.time() - 3 * 86400, time.time() - 3 * 86400))
    s = backup.backup_status(str(d))
    assert s["count"] == 1 and s["stale"] and "no backup in 48h" in s["note"] and s["last"] == old.name
    fresh = _touch(d, date.today())
    s = backup.backup_status(str(d))
    assert s["count"] == 2 and not s["stale"] and s["last"] == fresh.name


def test_restore_check_lists_and_validates(seeded, tmp_path, monkeypatch):
    monkeypatch.delenv("LUNA_BACKUP_RCLONE_REMOTE", raising=False)
    out = backup.run_backup(str(tmp_path / "bk"))
    chk = backup.restore_check(out["archive"], dest=str(tmp_path / "bk"))
    assert chk["ok"] and chk["members"] == out["members"] and "records" in chk["top_level"]
    assert "NOT restore" in backup.restore_check.__doc__ and "restore by hand" in chk["note"]
    assert (PATHS.records / "proposal_test1.json").exists()   # nothing was touched
    # a truncated archive fails validation instead of passing a listing
    bad = tmp_path / "bk" / "luna_data_20200101_0000.tgz"
    bad.write_bytes(Path(out["archive"]).read_bytes()[:200])
    chk = backup.restore_check(bad.name, dest=str(tmp_path / "bk"))
    assert not chk["ok"] and chk["error"]
    assert backup.restore_check("nope.tgz", dest=str(tmp_path / "bk"))["error"] == "no such archive"
    assert "inside the backup directory" in backup.restore_check(str(tmp_path / "elsewhere.tgz"), dest=str(tmp_path / "bk"))["error"]
    assert "inside the backup directory" in backup.restore_check("../../etc/passwd", dest=str(tmp_path / "bk"))["error"]


def test_rclone_offbox_copy(seeded, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setenv("LUNA_BACKUP_RCLONE_REMOTE", "remote:luna")
    monkeypatch.setattr(backup.shutil, "which", lambda n: "/usr/bin/rclone" if n == "rclone" else None)

    class R:
        returncode = 0
        stdout = stderr = ""
    monkeypatch.setattr(backup.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)) or R())
    out = backup.run_backup(str(tmp_path / "bk"))
    assert out["offbox"] == "copied to remote:luna"
    cmd, kw = calls[0]
    assert cmd[:2] == ["/usr/bin/rclone", "copy"] and cmd[2] == out["archive"] and cmd[3] == "remote:luna"
    assert kw["timeout"] == 600


def test_rclone_missing_binary_is_local_only(seeded, tmp_path, monkeypatch):
    monkeypatch.setenv("LUNA_BACKUP_RCLONE_REMOTE", "remote:luna")
    monkeypatch.setattr(backup.shutil, "which", lambda n: None)
    out = backup.run_backup(str(tmp_path / "bk"))
    assert out["offbox"].startswith("local only") and "rclone not on PATH" in out["offbox"]


def test_cli_script_imports(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("backup_cli", Path(__file__).parents[1] / "scripts" / "backup.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr("sys.argv", ["backup.py", "--status", "--dest", str(tmp_path / "bk")])
    assert mod.main() == 1   # no backup yet -> stale -> non-zero, so cron notices
