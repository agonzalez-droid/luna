#!/usr/bin/env python
"""Claude Code hook client for Luna. Standard library only: it runs inside Claude Code's hook shell,
which may not have Luna's venv on PATH.

  python scripts/claude_hooks.py <event>     read the hook JSON on stdin, POST it to Luna, print the reply
  python scripts/claude_hooks.py --install   merge the hook config into ~/.claude/settings.json (backup, idempotent)
  python scripts/claude_hooks.py --print     show the config that --install would merge
  python scripts/claude_hooks.py --install --settings PATH   use another settings file (tests)

Events wired by --install: PreToolUse on Write|Edit (Luna can answer "block" for the quant service,
the signed limits and .env) and Stop (Luna journals the session). Any other event name works too.

If Luna's tools server is down the hook prints nothing and exits 0: Luna being offline must never
stall Claude Code. Set LUNA_HOOK_URL to point at another host.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:8100/hooks/claude"
TIMEOUT = 3.0
MARK = "claude_hooks.py"   # how --install recognises its own entries


def hook_url() -> str:
    return os.environ.get("LUNA_HOOK_URL", DEFAULT_URL)


def forward(event: str, payload: dict, url: str | None = None) -> dict | None:
    """POST one event. Returns Luna's reply, or None when Luna is unreachable or answers badly."""
    body = dict(payload)
    body.setdefault("hook_event_name", event)
    req = urllib.request.Request(url or hook_url(), data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:   # noqa: S310, loopback by default
            out = json.loads(r.read().decode("utf-8") or "{}")
            return out if isinstance(out, dict) else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def hook_config(script_path: str | None = None) -> dict:
    """The `hooks` block for settings.json. Absolute paths: Claude Code runs hooks from any cwd."""
    script = script_path or str(Path(__file__).resolve())
    py = sys.executable or "python"
    cmd = lambda ev: f'"{py}" "{script}" {ev}'   # noqa: E731
    return {"hooks": {
        "PreToolUse": [{"matcher": "Write|Edit", "hooks": [{"type": "command", "command": cmd("PreToolUse")}]}],
        "Stop": [{"hooks": [{"type": "command", "command": cmd("Stop")}]}],
    }}


def _has_ours(entries: list, event: str) -> bool:
    for e in entries:
        for h in (e.get("hooks") or []) if isinstance(e, dict) else []:
            if isinstance(h, dict) and MARK in str(h.get("command", "")) and event in str(h.get("command", "")):
                return True
    return False


def merge(settings: dict, config: dict) -> tuple[dict, bool]:
    """Add our hook entries to a settings dict without touching anything else. Returns (merged, changed)."""
    out = json.loads(json.dumps(settings))   # deep copy; settings.json is small
    hooks = out.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = out["hooks"] = {}
    changed = False
    for event, entries in config["hooks"].items():
        existing = hooks.setdefault(event, [])
        if not isinstance(existing, list):
            existing = hooks[event] = []
        if not _has_ours(existing, event):
            existing.extend(entries)
            changed = True
    return out, changed


def install(settings_path: Path, script_path: str | None = None) -> str:
    settings: dict = {}
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8") or "{}")
        except ValueError as e:
            return f"refusing to touch {settings_path}: not valid JSON ({e})"
        if not isinstance(settings, dict):
            return f"refusing to touch {settings_path}: top level is not an object"
    merged, changed = merge(settings, hook_config(script_path))
    if not changed:
        return f"already installed in {settings_path}"
    if settings_path.exists():
        bak = settings_path.with_name(settings_path.name + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(settings_path, bak)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return f"installed PreToolUse (Write|Edit) and Stop hooks in {settings_path}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("event", nargs="?", help="hook event name (PreToolUse, PostToolUse, Stop, SessionStart, ...)")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--print", dest="show", action="store_true")
    ap.add_argument("--settings", default=str(Path.home() / ".claude" / "settings.json"))
    ap.add_argument("--url", default=None)
    a = ap.parse_args(argv)

    if a.show:
        print(json.dumps(hook_config(), indent=2))
        return 0
    if a.install:
        print(install(Path(a.settings).expanduser()))
        return 0
    if not a.event:
        ap.print_help()
        return 1
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {"raw": payload}
    reply = forward(a.event, payload, a.url)
    # Claude Code reads stdout as JSON on exit 0. Only speak when there is a decision to pass on;
    # a blocked PreToolUse carries "decision": "block" and the reason.
    if reply and reply.get("decision"):
        print(json.dumps(reply))
    return 0


if __name__ == "__main__":
    sys.exit(main())
