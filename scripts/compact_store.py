"""Collapse re-download duplicates in the point-in-time store.

    python scripts/compact_store.py            # report + compact every dataset
    python scripts/compact_store.py --dry-run  # report only

Before 2026-10-26 the store kept a new row every time the collector re-pulled a value it
already knew, so FRED alone grew by ~80k rows a run. This keeps true revisions (same
key+as_of, different values) and drops the rest. Safe to run any time; a .bak copy of
each parquet is written next to it first.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from luna.core.store import Store  # noqa: E402

from luna.services.collector import edgar, fred, prices  # noqa: E402

KEYS = {"prices": prices.KEYS, "fred": fred.KEYS,
        "edgar_facts": edgar.FACT_KEYS, "edgar_filings": edgar.FILING_KEYS}


def main(dry: bool) -> int:
    store = Store()
    for ds in store.datasets():
        keys = KEYS.get(ds)
        if keys is None:
            print(f"{ds}: no key definition, skipped")
            continue
        p = store._path(ds)
        if not dry:
            shutil.copy2(p, p.with_suffix(".parquet.bak"))
        if dry:
            import pandas as pd
            from luna.core.store import _collapse_revisions
            df = pd.read_parquet(p)
            n, m = len(df), len(_collapse_revisions(df, list(dict.fromkeys(keys + ["as_of"]))))
        else:
            n, m = store.compact(ds, keys)
        print(f"{ds}: {n:,} -> {m:,} rows ({(1 - m / max(n, 1)):.0%} removed)")
    return 0


if __name__ == "__main__":
    sys.exit(main("--dry-run" in sys.argv))
