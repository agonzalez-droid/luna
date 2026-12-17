"""Luna's process supervisor. One table of processes, one restart loop, every platform.

    python -m luna.supervisor                 # start everything (Ctrl-C / SIGTERM stops all)
    python -m luna.supervisor --only risk,quant
    python -m luna.supervisor --except telegram,discord
    python -m luna.supervisor --list          # print the process table and exit

`scripts/start_all.py` (Windows) and `deploy/systemd/luna.service` (Linux) both end up
here, so the process table lives in exactly one place. The bash supervisor
(`scripts/start_all.sh`) keeps its own copy for WSL2; keep the two in step.

Why a Python supervisor and not N systemd units: the Risk Officer / Trader split is a
process boundary that matters (CLAUDE.md), and this table is where that boundary is
written down. One unit, one table, one log directory.

Logs: each child's stdout+stderr is pumped into `data/logs/proc_<name>.log`, capped at
LOG_CAP bytes with LOG_KEEP rotated copies (`.log.1` is the newest). The child never
holds the file handle, so rotation works on Windows too.

## Integration
- No tools. No scheduler jobs. Dashboard may read `data/run/supervisor.json` (pid, started,
  children with pid/restarts) if the integrator wants a process row.
- Env flags honoured when building the table: `DISCORD_BOT_TOKEN` (adds discord),
  `LUNA_VOICE=1` (adds voice), `LUNA_REMOTE=1` (adds the remote MCP face), `LUNA_BIND` (valuation's uvicorn host).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO

ROOT = Path(__file__).resolve().parents[1]

LOG_CAP = 5 * 1024 * 1024   # bytes per proc log before rotation
LOG_KEEP = 3                 # rotated copies kept
BACKOFF_START = 5.0
BACKOFF_MAX = 300.0
HEALTHY_AFTER = 60.0         # a child alive this long resets its backoff
POLL_SECONDS = 3.0
STOP_GRACE = 10.0            # seconds between SIGTERM and SIGKILL on shutdown


# ------------------------------------------------------------------ env + table

def load_dotenv(path: Path, env: dict[str, str] | None = None) -> dict[str, str]:
    """Reads KEY=VALUE lines into `env` (default os.environ) without overriding what is set.

    systemd already loads .env through EnvironmentFile; doing it here too keeps the
    Windows path identical and is harmless because setdefault never clobbers.
    """
    env = os.environ if env is None else env
    if not path.exists():
        return env
    for line in path.read_text(errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        env.setdefault(k.strip(), v)
    return env


def build_procs(env: dict[str, str] | None = None, py: str | None = None) -> dict[str, list[str]]:
    """The process table. Pure: depends only on `env` so tests can build it under any flags."""
    env = os.environ if env is None else env
    py = py or sys.executable
    procs: dict[str, list[str]] = {
        "collector": [py, "-m", "luna.services.collector.run", "--serve"],
        "valuation": [py, "-m", "luna.services.valuation.service", "--serve"],
        # Risk Officer before the Trader: it is the only process allowed to hold broker keys,
        # and the Trader's first cycle expects 127.0.0.1:8104 to answer.
        "risk": [py, "-m", "luna.services.quant.risk_api"],
        "quant": [py, "-m", "luna.services.quant.run", "serve", "--no-risk"],
        "property": [py, "-m", "luna.services.property.service", "--serve"],
        "code": [py, "-m", "luna.services.code.service", "--serve"],
        "deals": [py, "-m", "luna.services.deals.service", "--serve"],
        "tools": [py, "-m", "luna.tools.server", "--http"],
        "scheduler": [py, "-m", "luna.tools.scheduler"],
        "telegram": [py, "-m", "luna.tools.telegram"],
    }
    if env.get("DISCORD_BOT_TOKEN"):
        procs["discord"] = [py, "-m", "luna.tools.discord_bot"]
    if env.get("LUNA_VOICE", "").strip().lower() in {"1", "true", "yes", "on"}:
        procs["voice"] = [py, "-m", "luna.tools.voice"]
    if env.get("LUNA_REMOTE", "").strip().lower() in {"1", "true", "yes", "on"}:
        procs["remote"] = [py, "-m", "luna.tools.remote"]     # Tier 0 MCP over HTTP behind a tunnel (docs/REMOTE.md)
    return procs


def select_procs(procs: dict[str, list[str]], only: str | None = None,
                 exclude: str | None = None) -> dict[str, list[str]]:
    """Apply `--only a,b` / `--except c`. Unknown names are an error, not a silent no-op."""
    def names(s: str | None) -> list[str]:
        return [n.strip() for n in (s or "").split(",") if n.strip()]
    keep = dict(procs)
    if only:
        wanted = names(only)
        unknown = sorted(set(wanted) - set(procs))
        if unknown:
            raise ValueError(f"unknown process(es) in --only: {', '.join(unknown)}")
        keep = {n: procs[n] for n in procs if n in wanted}
    if exclude:
        dropped = names(exclude)
        unknown = sorted(set(dropped) - set(procs))
        if unknown:
            raise ValueError(f"unknown process(es) in --except: {', '.join(unknown)}")
        keep = {n: c for n, c in keep.items() if n not in dropped}
    return keep


# --------------------------------------------------------------------- logging

def rotate_if_needed(path: Path, cap: int = LOG_CAP, keep: int = LOG_KEEP) -> bool:
    """Shift path -> path.1 -> ... -> path.<keep> when path is at least `cap` bytes.

    Returns True when a rotation happened. Nothing holds `path` open across this call
    (the pump closes between writes), so the rename is safe on Windows.
    """
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if size < cap:
        return False
    for i in range(keep, 0, -1):
        src = path if i == 1 else path.with_name(f"{path.name}.{i - 1}")
        dst = path.with_name(f"{path.name}.{i}")
        if src.exists():
            if dst.exists():
                dst.unlink()
            src.replace(dst)
    return True


class ProcLog:
    """Append-only log for one child, rotated at `cap` bytes."""

    def __init__(self, path: Path, cap: int = LOG_CAP, keep: int = LOG_KEEP) -> None:
        self.path, self.cap, self.keep = path, cap, keep
        self._lock = threading.Lock()
        self._rotate_warned = False
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, text: str) -> None:
        """Never raises. On Windows a viewer holding proc_<name>.log open makes the rotation's replace()
        fail with PermissionError; if that propagated, the pump thread would die, the child's stdout pipe
        would fill, and the child would block on its next print while poll() still said "alive"."""
        with self._lock:
            try:
                rotate_if_needed(self.path, self.cap, self.keep)
            except OSError as e:
                if not self._rotate_warned:
                    self._rotate_warned = True
                    self._append(f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] supervisor: log rotation skipped ({type(e).__name__}); will retry\n")
            else:
                self._rotate_warned = False
            self._append(text)

    def _append(self, text: str) -> None:
        try:
            with self.path.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(text)
        except OSError:
            pass   # drop the line rather than stop draining the child

    def event(self, msg: str) -> None:
        self.write(f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] supervisor: {msg}\n")


def _pump(stream: IO[bytes], log: ProcLog) -> None:
    # Runs in a daemon thread per child; ends when the child closes its stdout.
    try:
        for raw in iter(stream.readline, b""):
            try:
                log.write(raw.decode("utf-8", errors="replace"))
            except Exception:  # noqa: BLE001 — keep draining whatever happens to the log file
                pass
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ supervisor

class Supervisor:
    def __init__(self, procs: dict[str, list[str]], root: Path = ROOT, *,
                 log_dir: Path | None = None, env: dict[str, str] | None = None,
                 backoff_start: float = BACKOFF_START, backoff_max: float = BACKOFF_MAX,
                 healthy_after: float = HEALTHY_AFTER, log_cap: int = LOG_CAP, log_keep: int = LOG_KEEP) -> None:
        self.procs = procs
        self.root = root
        self.env = dict(os.environ if env is None else env)
        self.log_dir = log_dir or (root / "data" / "logs")
        self.run_dir = root / "data" / "run"
        self.backoff_start, self.backoff_max, self.healthy_after = backoff_start, backoff_max, healthy_after
        self.logs = {n: ProcLog(self.log_dir / f"proc_{n}.log", log_cap, log_keep) for n in procs}
        self.children: dict[str, subprocess.Popen] = {}
        self.started_at: dict[str, float] = {}
        self.backoff: dict[str, float] = {n: backoff_start for n in procs}
        self.next_start: dict[str, float] = {n: 0.0 for n in procs}
        self.restarts: dict[str, int] = {n: 0 for n in procs}
        self.stopping = False

    # -- lifecycle

    def start(self, name: str) -> subprocess.Popen:
        log = self.logs[name]
        log.event(f"start {name}: {' '.join(self.procs[name])}")
        kw: dict = {}
        if os.name == "nt":
            # Own process group so Ctrl-C in the console does not also kill the children
            # before we get to terminate them in order.
            kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        p = subprocess.Popen(self.procs[name], cwd=str(self.root), env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
        threading.Thread(target=_pump, args=(p.stdout, log), daemon=True, name=f"log-{name}").start()
        self.children[name] = p
        self.started_at[name] = time.time()
        return p

    def start_all(self) -> None:
        for n in self.procs:
            self.start(n)
        self._write_state()

    def tick(self, now: float | None = None) -> list[str]:
        """One pass of the restart loop. Returns the names restarted. Safe to call from tests."""
        now = time.time() if now is None else now
        restarted: list[str] = []
        for n, p in list(self.children.items()):
            rc = p.poll()
            if rc is None:
                if now - self.started_at[n] > self.healthy_after:
                    self.backoff[n] = self.backoff_start   # ran long enough: forgive earlier crashes
                continue
            if n not in self.procs or self.stopping:
                continue
            if self.next_start[n] == 0.0:
                # First time we notice this exit: schedule the restart.
                delay = self.backoff[n]
                self.logs[n].event(f"{n} exited rc={rc}; restart in {int(delay)}s")
                self.next_start[n] = now + delay
                self.backoff[n] = min(self.backoff[n] * 2, self.backoff_max)
            if now >= self.next_start[n]:
                self.next_start[n] = 0.0
                self.restarts[n] += 1
                self.start(n)
                restarted.append(n)
        if restarted:
            self._write_state()
        return restarted

    def stop_all(self, grace: float = STOP_GRACE) -> None:
        """SIGTERM every child, wait up to `grace`, then SIGKILL stragglers."""
        self.stopping = True
        for n, p in self.children.items():
            if p.poll() is None:
                self.logs[n].event(f"terminate {n}")
                try:
                    p.terminate()
                except Exception:  # noqa: BLE001
                    pass
        deadline = time.time() + grace
        for n, p in self.children.items():
            try:
                p.wait(timeout=max(0.0, deadline - time.time()))
            except subprocess.TimeoutExpired:
                self.logs[n].event(f"kill {n} (did not exit in {int(grace)}s)")
                p.kill()
                p.wait(timeout=5)
        self._write_state()

    def run(self, poll: float = POLL_SECONDS) -> int:
        """Foreground loop until SIGTERM/SIGINT. Returns 0 on a clean stop."""
        stop = threading.Event()

        def _on_signal(signum, _frame):  # noqa: ANN001
            stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, _on_signal)
        self.start_all()
        try:
            while not stop.is_set():
                self.tick()
                stop.wait(poll)
        finally:
            self.stop_all()
        return 0

    # -- state for the dashboard / --status

    def state(self) -> dict:
        return {
            "pid": os.getpid(),
            "root": str(self.root),
            "children": {n: {"pid": p.pid, "alive": p.poll() is None, "rc": p.poll(),
                             "restarts": self.restarts[n], "started": self.started_at.get(n)}
                         for n, p in self.children.items()},
        }

    def _write_state(self) -> None:
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.run_dir / f"supervisor.json.{os.getpid()}.tmp"
            tmp.write_text(json.dumps(self.state(), indent=1))
            tmp.replace(self.run_dir / "supervisor.json")
        except Exception:  # noqa: BLE001 — state is a convenience, never a reason to stop supervising
            pass


# ------------------------------------------------------------------------- cli

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="luna.supervisor", description="Start every Luna process under one restart loop.")
    ap.add_argument("--only", help="comma-separated names to run (default: all)")
    ap.add_argument("--except", dest="exclude", help="comma-separated names to skip")
    ap.add_argument("--list", action="store_true", help="print the process table and exit")
    args = ap.parse_args(argv)

    os.chdir(ROOT)
    os.environ.setdefault("LUNA_HOME", str(ROOT))
    load_dotenv(ROOT / ".env")
    try:
        procs = select_procs(build_procs(), args.only, args.exclude)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.list:
        for n, cmd in procs.items():
            print(f"{n:10s} {' '.join(cmd)}")
        return 0
    if not procs:
        print("error: nothing to run", file=sys.stderr)
        return 2
    print(f"Luna supervisor (pid {os.getpid()}): {', '.join(procs)}. Ctrl-C or SIGTERM stops all.")
    return Supervisor(procs).run()


if __name__ == "__main__":
    sys.exit(main())
