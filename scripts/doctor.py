#!/usr/bin/env python3
"""Luna doctor: a plain-English checklist of what is set up and what is not.

    python scripts/doctor.py

Informational only: always exits 0, never changes anything, never prints a
secret, and runs with no internet. Each line is ✓ (good), ✗ (needs you), or
– (skipped / not applicable). The last section is the to-do list, in the
order SETUP.md gives it.
"""
from __future__ import annotations

import importlib
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OK, BAD, SKIP = "✓", "✗", "–"

# requirement name -> import name, where they differ
IMPORT_NAMES = {"pyyaml": "yaml", "pyportfolioopt": "pypfopt", "pyarrow": "pyarrow", "apscheduler": "apscheduler"}

ENV_KEYS = [  # (key, required, setup step)
    ("ALPACA_API_KEY", False, 3), ("ALPACA_API_SECRET", False, 3),
    ("TELEGRAM_BOT_TOKEN", True, 3), ("TELEGRAM_ALLOWED_USER_ID", True, 3),
    ("EDGAR_USER_AGENT", True, 3), ("LUNA_HALT_TOKEN", True, 3),
    ("ANTHROPIC_API_KEY", False, 3), ("FRED_API_KEY", False, 3),
    # Jarvis layer (2026-10-29): all optional; each desk says what it is missing until these exist.
    ("IMAP_HOST", False, 3), ("IMAP_USER", False, 3), ("IMAP_PASSWORD", False, 3),
    ("DISCORD_BOT_TOKEN", False, 3), ("CANVAS_BASE_URL", False, 3), ("CANVAS_TOKEN", False, 3),
    ("PROPERTY_DB", False, 3), ("LUNA_BACKUP_DIR", False, 3), ("LUNA_BACKUP_RCLONE_REMOTE", False, 3),
]

SITES = {
    "SEC EDGAR": "https://data.sec.gov",
    "FRED": "https://fred.stlouisfed.org",
    "Alpaca paper": "https://paper-api.alpaca.markets",
    "Telegram": "https://api.telegram.org",
}

NET_TIMEOUT = 5.0


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.todo: list[tuple[int, str]] = []   # (setup step, text); step 99 = after setup

    def section(self, title: str) -> None:
        self.lines.append("")
        self.lines.append(title)

    def item(self, mark: str, text: str) -> None:
        self.lines.append(f"  {mark} {text}")

    def fix(self, step: int, text: str) -> None:
        self.todo.append((step, text))

    def render(self) -> str:
        out = ["Luna doctor", "=" * 11] + self.lines
        out += ["", "What to do next", "-" * 15]
        if not self.todo:
            out.append("  Nothing. Run: python -m pytest -q, then bash scripts/start_all.sh")
        for step, text in sorted(self.todo, key=lambda t: t[0]):
            tag = f"step {step}" if step < 99 else "later"
            out.append(f"  [{tag}] {text}")
        return "\n".join(out) + "\n"


def _load_dotenv(path: Path) -> dict[str, str]:
    """Reads .env without exporting it. Values stay in this dict and are never printed."""
    vals: dict[str, str] = {}
    if not path.exists():
        return vals
    for line in path.read_text(errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


# ---- checks -------------------------------------------------------------------

def check_python(r: Report) -> None:
    r.section("Python")
    v = sys.version_info
    if v >= (3, 10):
        r.item(OK, f"Python {v.major}.{v.minor}.{v.micro}")
    else:
        r.item(BAD, f"Python {v.major}.{v.minor} is too old; Luna needs 3.10+ (3.12 recommended)")
        r.fix(0, "Install Python 3.12 and recreate the virtualenv")


def check_requirements(r: Report) -> None:
    r.section("Packages (requirements.txt)")
    req = ROOT / "requirements.txt"
    if not req.exists():
        r.item(BAD, "requirements.txt missing")
        return
    missing = []
    for line in req.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name = line.split(">=")[0].split("==")[0].split("[")[0].strip()
        mod = IMPORT_NAMES.get(name.lower(), name.lower().replace("-", "_"))
        try:
            importlib.import_module(mod)
            r.item(OK, name)
        except Exception:  # noqa: BLE001  (ImportError or a broken package)
            r.item(BAD, f"{name} (import {mod} failed)")
            missing.append(name)
    if missing:
        r.fix(0, f"pip install -r requirements.txt  (missing: {', '.join(missing)})")


def check_env(r: Report) -> None:
    r.section("Keys (.env)")
    path = ROOT / ".env"
    if not path.exists():
        r.item(BAD, ".env not found (cp .env.example .env)")
        r.fix(3, "cp .env.example .env and fill the keys (SETUP.md step 3)")
        vals: dict[str, str] = {}
    else:
        r.item(OK, ".env exists")
        vals = _load_dotenv(path)
    placeholders = {"", "change-me", "your.email@example.com"}
    for key, required, step in ENV_KEYS:
        v = os.environ.get(key) or vals.get(key, "")
        is_set = v not in placeholders and "example.com" not in v
        if is_set:
            r.item(OK, f"{key} set")
        elif required:
            r.item(BAD, f"{key} not set")
            r.fix(step, f"Set {key} in .env")
        else:
            r.item(SKIP, f"{key} not set (optional)")


def check_limits(r: Report) -> None:
    r.section("Limits file (config/limits.yaml)")
    try:
        from luna.core.config import PATHS
        from luna.core.limits import LimitsError, load_limits
    except Exception as e:  # noqa: BLE001
        r.item(BAD, f"cannot import luna.core ({type(e).__name__}); fix packages first")
        return
    path = PATHS.limits_file
    if not path.exists():
        r.item(BAD, "not present")
        r.fix(5, 'python scripts/sign_limits.py --name "Andres Gonzalez" --mode mock')
        return
    r.item(OK, "present")
    try:
        lim = load_limits(path)
    except LimitsError as e:
        r.item(BAD, f"hash invalid: {e}")
        r.fix(5, "Re-run scripts/sign_limits.py; the file was edited by hand")
        return
    r.item(OK, "hash valid")
    if lim.is_signed:
        r.item(OK, f"signed by {lim.signed_by}; mode={lim.mode}; max drawdown {lim.max_drawdown_pct}%")
    else:
        r.item(BAD, "unsigned (signed_by is empty)")
        r.fix(5, "Sign the limits file with --name")


def _ram_gb() -> float | None:
    try:
        import psutil  # optional
        return psutil.virtual_memory().total / 2**30
    except Exception:  # noqa: BLE001
        pass
    try:
        if Path("/proc/meminfo").exists():
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / 2**20
        if platform.system() == "Windows":
            for cmd in (["wmic", "computersystem", "get", "TotalPhysicalMemory"], ["systeminfo"]):
                try:
                    out = subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
                except Exception:  # noqa: BLE001
                    continue
                for tok in out.replace(",", "").split():
                    if tok.isdigit() and int(tok) > 10**8:
                        return int(tok) / 2**30
                for line in out.splitlines():
                    if "Total Physical Memory" in line:
                        digits = "".join(ch for ch in line if ch.isdigit())
                        if digits:
                            return int(digits) / 1024   # systeminfo reports MB
        if platform.system() == "Darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout
            return int(out.strip()) / 2**30
    except Exception:  # noqa: BLE001
        return None
    return None


def recommend_model(ram_gb: float | None) -> tuple[str, str]:
    """(model, warning). Thresholds: a 7B q4 model wants ~5 GB free on top of the OS and services."""
    if ram_gb is None:
        return "qwen2.5:3b", "RAM unknown; 3b is the safe default"
    if ram_gb >= 16:
        return "qwen2.5:7b", ""
    if ram_gb >= 8:
        return "qwen2.5:3b", ""
    return "llama3.2:1b", "under 8 GB RAM: expect slow, thin answers; consider ANTHROPIC_API_KEY for the brain"


def _model_pulled(want: str, models: list[str]) -> bool:
    """'llama3.2' matches 'llama3.2:latest'; 'qwen2.5:7b' must match exactly."""
    if want in models:
        return True
    if ":" not in want:
        return any(m.split(":")[0] == want for m in models)
    return False


def check_claude(r: Report) -> None:
    """The chat brain. A pasted key that is wrong, has no credit, or is a different vendor's key looks the
    same as 'no key' from the chat page, so say exactly which it is."""
    r.section("Chat backend (Claude API)")
    from luna.core.config import ENV
    backend = ENV.chat_backend.lower()
    key = ENV.anthropic_key
    if backend != "claude":
        r.item(SKIP, f"LUNA_CHAT_BACKEND={backend}: chat uses the local model")
        return
    if not key:
        r.item(SKIP, "LUNA_CHAT_BACKEND=claude but ANTHROPIC_API_KEY is empty: chat falls back to the local model")
        r.fix(2, "paste the key from console.anthropic.com into ANTHROPIC_API_KEY in .env, then restart Luna")
        return
    if not key.startswith("sk-ant-"):
        r.item(BAD, f"ANTHROPIC_API_KEY does not look like an Anthropic key (starts '{key[:6]}', expected 'sk-ant-')")
        r.fix(1, "an OpenAI or other vendor key will not work here; get an Anthropic key at console.anthropic.com")
        return
    if "\r" in key or key != key.strip():
        r.item(BAD, "ANTHROPIC_API_KEY has whitespace or a stray carriage return at the end")
        r.fix(1, "retype the line in .env with no trailing spaces")
        return
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=key)
        m = client.messages.create(model=ENV.claude_chat_model, max_tokens=5, messages=[{"role": "user", "content": "ping"}])
        r.item(OK, f"Claude reachable: {ENV.claude_chat_model} answered ({m.usage.input_tokens} in / {m.usage.output_tokens} out)")
    except ImportError:
        r.item(BAD, "the 'anthropic' package is not installed")
        r.fix(1, "pip install anthropic")
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "authentication" in msg.lower() or "401" in msg:
            r.item(BAD, "key rejected (401): wrong or revoked key")
            r.fix(1, "make a new key at console.anthropic.com and paste it again")
        elif "credit" in msg.lower() or "billing" in msg.lower() or "402" in msg:
            r.item(BAD, "key is valid but the account has no credit")
            r.fix(1, "add $5 at console.anthropic.com -> Billing; Luna's chat costs cents a day")
        elif "not_found" in msg.lower() or "404" in msg:
            r.item(BAD, f"model '{ENV.claude_chat_model}' not found for this key")
            r.fix(1, "set LUNA_CLAUDE_CHAT_MODEL in .env to a model your account can use")
        else:
            r.item(BAD, f"Claude call failed: {type(e).__name__}: {msg[:120]}")
    try:
        from luna.core import llm
        ok, mtd, cap = llm.under_cap()
        r.item(OK if ok else BAD, f"monthly spend ${mtd:.2f} of ${cap:.0f} cap")
    except Exception:  # noqa: BLE001
        pass


def check_ollama(r: Report) -> None:
    r.section("Local model (Ollama)")
    ram = _ram_gb()
    rec, warn = recommend_model(ram)
    r.item(OK if ram else SKIP, f"RAM: {ram:.1f} GB" if ram else "RAM: could not determine")
    r.item(OK, f"recommended model for this machine: {rec}" + (f"  ({warn})" if warn else ""))
    try:
        from luna.core.config import ENV
        url, want = ENV.ollama_url, ENV.ollama_model
    except Exception:  # noqa: BLE001
        url, want = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"), os.environ.get("OLLAMA_MODEL", "llama3.2")
    try:
        import httpx
        resp = httpx.get(f"{url}/api/tags", timeout=NET_TIMEOUT)
        resp.raise_for_status()
        models = [m.get("name", "") for m in resp.json().get("models", [])]
    except Exception as e:  # noqa: BLE001
        r.item(BAD, f"Ollama not reachable at {url} ({type(e).__name__})")
        r.fix(6, f"Install Ollama, then: ollama pull {rec}   (and set OLLAMA_MODEL={rec} in .env)")
        return
    r.item(OK, f"Ollama reachable at {url}; models pulled: {', '.join(models) or 'none'}")
    if _model_pulled(want, models):
        r.item(OK, f"OLLAMA_MODEL={want} is pulled")
    else:
        r.item(BAD, f"OLLAMA_MODEL={want} is not pulled")
        r.fix(6, f"ollama pull {want}" + (f"   (or switch to {rec}: ollama pull {rec}; OLLAMA_MODEL={rec})" if rec != want else ""))


def check_internet(r: Report) -> None:
    r.section("Internet (5 s timeout each)")
    reached = 0
    try:
        import httpx
    except ImportError:
        r.item(SKIP, "httpx not installed; skipping")
        return
    for name, url in SITES.items():
        try:
            resp = httpx.get(url, timeout=NET_TIMEOUT, follow_redirects=True,
                             headers={"User-Agent": "Luna doctor (setup check)"})
            # any HTTP answer, even 403, means the host is reachable
            r.item(OK, f"{name} reachable (HTTP {resp.status_code})")
            reached += 1
        except Exception as e:  # noqa: BLE001
            r.item(BAD, f"{name} unreachable ({type(e).__name__})")
    if reached == 0:
        r.item(SKIP, "nothing reachable: offline, or a sandbox or proxy may block outbound HTTPS")
        r.fix(99, "Get online before the first collector run (python -m luna.services.collector.run --once)")


def check_power(r: Report) -> None:
    r.section("Power settings")
    if platform.system() != "Windows":
        r.item(SKIP, f"not Windows ({platform.system()}); skipped")
        return
    try:
        out = subprocess.run(["powercfg", "/query", "SCHEME_CURRENT", "SUB_SLEEP", "STANDBYIDLE"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception as e:  # noqa: BLE001
        r.item(SKIP, f"powercfg failed ({type(e).__name__})")
        return
    ac = None
    for line in out.splitlines():
        if "AC Power Setting Index" in line:
            try:
                ac = int(line.split(":")[-1].strip(), 16)
            except ValueError:
                pass
    if ac == 0:
        r.item(OK, "standby on AC power is disabled (laptop stays awake)")
    elif ac is None:
        r.item(SKIP, "could not read the AC standby timeout")
    else:
        r.item(BAD, f"standby on AC power after {ac} s; Luna will stop when the laptop sleeps")
        r.fix(4, "Run scripts/install_windows.ps1 as Administrator (sets no-sleep-on-AC)")


def check_disk(r: Report) -> None:
    r.section("Disk")
    try:
        from luna.core.config import PATHS
        home = PATHS.home
    except Exception:  # noqa: BLE001
        home = ROOT
    try:
        free_gb = shutil.disk_usage(home).free / 2**30
    except OSError as e:
        r.item(SKIP, f"disk_usage failed ({e})")
        return
    mark = OK if free_gb >= 10 else BAD
    r.item(mark, f"{free_gb:.1f} GB free at {home}")
    if free_gb < 10:
        r.fix(99, "Free up disk: the store, logs, and a 7B model want ~10 GB headroom")


def check_health_files(r: Report) -> None:
    r.section("Service health files")
    try:
        from luna.core.logging import read_all_health, stale
    except Exception:  # noqa: BLE001
        r.item(SKIP, "luna.core not importable")
        return
    entries = read_all_health()
    if not entries:
        r.item(SKIP, "none yet (services write one on first run)")
        return
    for h in entries:
        name = h.get("service", "?")
        if h.get("error"):
            r.item(BAD, f"{name}: error: {str(h['error'])[:70]}")
        elif stale(h):
            r.item(BAD, f"{name}: stale (heartbeat {h.get('heartbeat', 'never')})")
        else:
            r.item(OK, f"{name}: ok (heartbeat {h.get('heartbeat')})")


def check_desks(r: Report) -> None:
    """What each Jarvis desk needs on disk. SKIP is normal; a desk without its file just says so."""
    r.section("Desks (data files)")
    from luna.core.config import PATHS
    data = PATHS.data
    items = [
        ("data/upkeep.yaml", data / "upkeep.yaml", "copy data/upkeep.example.yaml and fill in the Pilot (vehicle & home maintenance)"),
        ("data/bills/*.csv", data / "bills", "drop bank/card CSV exports in data/bills/ (bills & subscriptions)"),
        ("data/calendar/*.ics or data/calendar.ics", data / "calendar", "export your calendar to data/calendar/ (day plan, collisions)"),
        ("data/knowledge syllabi", PATHS.knowledge if hasattr(PATHS, "knowledge") else data / "knowledge", "syllabi as .md/.txt for syllabus_deadlines"),
        ("data/backups", data / "backups", "first backup runs at 03:30; or set LUNA_BACKUP_DIR to an external drive"),
    ]
    for label, path, fix in items:
        present = path.exists() and (not path.is_dir() or any(path.iterdir()))
        if not present and label.startswith("data/calendar"):
            present = (data / "calendar.ics").exists()
        r.item(OK if present else SKIP, f"{label}: {'present' if present else 'not yet'}")
        if not present:
            r.fix(99, fix)
    try:
        from luna.skills.backup import backup_status
        b = backup_status()
        r.item(SKIP if b["stale"] else OK, f"backup: {b['note']}")
    except Exception as e:  # noqa: BLE001
        r.item(SKIP, f"backup status unavailable ({type(e).__name__})")
    try:
        from luna.skills.redteam_chat import latest
        rt = latest()
        if rt:
            sm = rt["summary"]
            r.item(OK if sm["fail"] == 0 else BAD, f"chat red team: {sm['pass']}/{sm['total']} pass ({rt['id']})")
        else:
            r.item(SKIP, "chat red team: never run (Sunday 07:45, or ask Luna 'run the red team')")
    except Exception as e:  # noqa: BLE001
        r.item(SKIP, f"chat red team unavailable ({type(e).__name__})")


def check_claude_code(r: Report) -> None:
    """The Code desk needs the `claude` CLI on PATH (or CLAUDE_BIN). Absent is normal: the desk just says so."""
    r.section("Code desk (Claude Code CLI)")
    exe = os.environ.get("CLAUDE_BIN") or shutil.which("claude")
    if not exe:
        r.item(SKIP, "claude CLI not found on PATH: code_task will report 'claude CLI not found'")
        r.fix(99, "npm install -g @anthropic-ai/claude-code   (then: python scripts/mcp_config.py --write to give it Luna's tools)")
        return
    try:
        v = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15)
        ver = (v.stdout or v.stderr).strip().splitlines()[0] if (v.stdout or v.stderr).strip() else "unknown version"
        r.item(OK if v.returncode == 0 else BAD, f"claude CLI: {ver} ({exe})")
    except Exception as e:  # noqa: BLE001
        r.item(BAD, f"claude CLI at {exe} did not run ({type(e).__name__})")
    from luna.core.config import ENV
    if ENV.code_auth == "subscription":
        r.item(OK, "Code desk signs in with Claude Code's own login (your Claude.ai plan); not billed to the API cap")
        r.fix(3, "run `claude` once in a terminal and finish the login if the desk reports auth errors; set LUNA_CODE_AUTH=key to bill the API key instead")
    else:
        r.item(OK, "Code desk uses ANTHROPIC_API_KEY (billed to the monthly cap); set LUNA_CODE_AUTH=subscription to use your Claude.ai plan")


def check_store(r: Report) -> None:
    r.section("Data store")
    try:
        from luna.core.store import Store
        s = Store()
        names = s.datasets()
    except Exception as e:  # noqa: BLE001
        r.item(SKIP, f"store not readable ({type(e).__name__})")
        return
    if not names:
        r.item(SKIP, "empty (no datasets yet)")
        r.fix(99, "First data pull: python -m luna.services.collector.run --once")
        return
    for n in names:
        try:
            cnt = int(s.query(f"SELECT count(*) AS n FROM {n}").iloc[0, 0])
            r.item(OK, f"{n}: {cnt} rows")
        except Exception as e:  # noqa: BLE001
            r.item(BAD, f"{n}: unreadable ({type(e).__name__})")


CHECKS = [check_python, check_requirements, check_env, check_limits, check_ollama,
          check_internet, check_power, check_disk, check_health_files, check_store, check_desks, check_claude,
          check_claude_code]


def run() -> Report:
    r = Report()
    for chk in CHECKS:
        try:
            chk(r)
        except Exception as e:  # noqa: BLE001  the doctor must never crash on a sick patient
            r.item(SKIP, f"{chk.__name__} crashed: {type(e).__name__}: {e}")
    return r


def main() -> int:
    t0 = time.time()
    rep = run()
    text = rep.render()
    try:
        print(text)
    except UnicodeEncodeError:   # old Windows consoles
        print(text.replace(OK, "[ok]").replace(BAD, "[x]").replace(SKIP, "[-]"))
    print(f"({time.time() - t0:.1f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
