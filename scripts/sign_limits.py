#!/usr/bin/env python3
"""Human-only. Writes and signs config/limits.yaml.

Usage:
  python scripts/sign_limits.py                       # defaults, mode=mock, unsigned name prompt
  python scripts/sign_limits.py --name "Andres Gonzalez" --mode paper --max-drawdown 20
  python scripts/sign_limits.py --show

Every agent verifies the hash this writes. Editing the YAML by hand without
re-running this script puts the system into HALT, which is the point.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from luna.core.limits import DEFAULT_LIMITS, load_limits, write_limits  # noqa: E402
from luna.core.config import PATHS  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", help="your name; the signature")
    ap.add_argument("--mode", choices=["mock", "paper", "live"], default=None)
    ap.add_argument("--max-drawdown", type=float, dest="max_drawdown_pct")
    ap.add_argument("--daily-loss", type=float, dest="daily_loss_pct")
    ap.add_argument("--single-name", type=float, dest="single_name_pct")
    ap.add_argument("--api-cap", type=float, dest="api_cost_cap_usd_month")
    ap.add_argument("--show", action="store_true")
    a = ap.parse_args()

    if a.show:
        try:
            lim = load_limits()
            for k, v in lim.raw.items():
                print(f"{k:32} {v}")
            print(f"{'sha256':32} {lim.sha256[:16]}...  signed={lim.is_signed}")
        except Exception as e:  # noqa: BLE001
            print(f"cannot load limits: {e}")
        return

    current = {}
    if PATHS.limits_file.exists():
        try:
            current = load_limits().raw
        except Exception:  # noqa: BLE001
            print("existing limits file is invalid; starting from defaults")
    values = {**DEFAULT_LIMITS, **current}
    for k in ("mode", "max_drawdown_pct", "daily_loss_pct", "single_name_pct", "api_cost_cap_usd_month"):
        v = getattr(a, k)
        if v is not None:
            values[k] = v
    if a.name:
        values["signed_by"] = a.name
    if not values.get("signed_by"):
        values["signed_by"] = input("Your name (this is the signature): ").strip()
    if values["mode"] == "live":
        confirm = input("mode=live means REAL MONEY. Type 'I understand' to continue: ")
        if confirm.strip() != "I understand":
            print("aborted"); return
    lim = write_limits(values)
    print(f"wrote {PATHS.limits_file}  mode={lim.mode}  signed_by={lim.signed_by}  sha256={lim.sha256[:16]}...")


if __name__ == "__main__":
    main()
