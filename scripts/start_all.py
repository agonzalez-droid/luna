#!/usr/bin/env python3
"""Windows entry point. Thin shim: the process table and restart loop live in luna/supervisor.py.

    python scripts\\start_all.py                 # everything
    python scripts\\start_all.py --only risk,quant
    python scripts\\start_all.py --except telegram

Kept so the Scheduled Task registered by install_windows.ps1 keeps working unchanged.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from luna.supervisor import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
