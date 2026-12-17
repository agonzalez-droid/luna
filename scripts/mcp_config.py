#!/usr/bin/env python3
"""Register Luna's tools as an MCP server for Claude Code.

    python scripts/mcp_config.py            # print the JSON snippet
    python scripts/mcp_config.py --write    # merge it into ~/.claude.json (backup first)
    python scripts/mcp_config.py --write --path /some/other/claude.json

The snippet points Claude Code at `python -m luna.tools.server --mcp` with
LUNA_HOME set, using this interpreter (sys.executable) so a Windows venv path
works unchanged. Merging keeps every other key and every other server in the
file; only `mcpServers.luna` is replaced.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER_NAME = "luna"


def snippet(python: str | None = None, home: str | Path | None = None) -> dict:
    # `python -m luna...` only resolves from inside the checkout, and Claude Code starts MCP servers from
    # its own cwd: pin both PYTHONPATH and cwd to the repo so the server starts from anywhere.
    h = str(home or ROOT)
    return {"mcpServers": {SERVER_NAME: {
        "command": str(python or sys.executable),
        "args": ["-m", "luna.tools.server", "--mcp"],
        "env": {"LUNA_HOME": h, "PYTHONPATH": h}, "cwd": h,
    }}}


def merge(existing: dict | None, new: dict) -> dict:
    """Return `existing` with `new["mcpServers"]` entries set; nothing else changes. Never mutates the input."""
    out = json.loads(json.dumps(existing or {}))
    if not isinstance(out, dict):
        raise ValueError("existing config is not a JSON object")
    servers = out.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers.update(new.get("mcpServers", {}))
    out["mcpServers"] = servers
    return out


def install(path: Path, new: dict) -> dict:
    """Merge into `path`, backing up the old file next to it first. Returns {path, backup, servers}."""
    path = Path(path).expanduser()
    existing: dict = {}
    backup = None
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as e:
            raise SystemExit(f"{path} is not valid JSON ({e}); fix or move it first, nothing written") from e
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d%H%M%S')}")
        shutil.copy2(path, backup)
    merged = merge(existing, new)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    tmp.replace(path)
    return {"path": str(path), "backup": str(backup) if backup else None, "servers": sorted(merged["mcpServers"])}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--write", action="store_true", help="merge into the Claude Code config file")
    ap.add_argument("--path", default=str(Path.home() / ".claude.json"), help="config file (default ~/.claude.json)")
    ap.add_argument("--python", default=None, help="interpreter to register (default: this one)")
    ap.add_argument("--home", default=None, help="LUNA_HOME to register (default: this repo)")
    ns = ap.parse_args(argv)
    new = snippet(ns.python, ns.home)
    if not ns.write:
        print(json.dumps(new, indent=2))
        return 0
    res = install(Path(ns.path), new)
    print(f"wrote {res['path']}" + (f" (backup: {res['backup']})" if res["backup"] else "") + f"; servers: {', '.join(res['servers'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
