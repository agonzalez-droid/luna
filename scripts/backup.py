#!/usr/bin/env python3
"""Back up Luna's data/ by hand, or check the last backup.

  python scripts/backup.py                      # tar.gz data/ -> LUNA_BACKUP_DIR (default data/backups), prune, rclone if set
  python scripts/backup.py --dest /mnt/usb/luna # somewhere else (an external drive, per blueprint 6.1)
  python scripts/backup.py --status             # age, size, count; "no backup in 48h" when stale
  python scripts/backup.py --check luna_data_20261029_0330.tgz   # list + validate; never restores

Cron (blueprint 3.3: "cron for backups") if the scheduler is not running:
  30 3 * * * cd /path/to/luna && python scripts/backup.py >> data/logs/backup.cron.log 2>&1
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("LUNA_HOME", str(ROOT))

from luna.skills import backup  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dest", default="", help="backup directory (default LUNA_BACKUP_DIR or data/backups)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--check", default="", metavar="ARCHIVE")
    a = ap.parse_args()
    if a.status:
        out = backup.backup_status(a.dest)
    elif a.check:
        out = backup.restore_check(a.check)
    else:
        out = backup.run_backup(a.dest)
    json.dump(out, sys.stdout, indent=2, default=str)
    print()
    return 0 if out.get("verified", out.get("ok", not out.get("stale", False))) else 1


if __name__ == "__main__":
    sys.exit(main())
