"""Point-in-time store.

Every row carries two dates:
  as_of     — the date the fact is *about* (price date, fiscal period end)
  known_at  — the timestamp the system *learned* it (download time, filing acceptance)

Backtests query with `known_before=<date>` so they only see what was knowable.
Storage is parquet per dataset, appended, deduplicated on (key, as_of, known_at).
Queries go through DuckDB so nothing is loaded into RAM that isn't needed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pandas as pd

from .config import PATHS

REQUIRED = {"as_of", "known_at"}


class Store:
    def __init__(self, root: Path = PATHS.store):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, dataset: str) -> Path:
        return self.root / f"{dataset}.parquet"

    def append(self, dataset: str, df: pd.DataFrame, key_cols: list[str]) -> int:
        """Append rows; stamp known_at if missing. Returns rows added.

        Point-in-time means a *revision* is a new row (same key+as_of, new known_at, different
        values). A re-download that says exactly what the store already knows is not a revision:
        it is kept out, otherwise every nightly pull of a full history (FRED sends 80k rows a run)
        multiplies the file and the latest() window query gets slower every day.
        """
        if df.empty:
            return 0
        df = df.copy()
        if "known_at" not in df.columns:
            df["known_at"] = datetime.now(timezone.utc)
        missing = REQUIRED - set(df.columns)
        if missing:
            raise ValueError(f"{dataset}: missing columns {missing}")
        df["as_of"] = pd.to_datetime(df["as_of"]).dt.tz_localize(None)
        df["known_at"] = pd.to_datetime(df["known_at"], utc=True).dt.tz_convert(None)
        path = self._path(dataset)
        ident = list(dict.fromkeys(key_cols + ["as_of"]))
        before = 0
        if path.exists():
            old = pd.read_parquet(path)
            before = len(old)
            df = _drop_unchanged(old, df, ident)
            if df.empty:
                return 0
            df = pd.concat([old, df], ignore_index=True)
        df = df.drop_duplicates(subset=ident + ["known_at"]).sort_values(["as_of", "known_at"])
        df.to_parquet(path, index=False)
        return len(df) - before

    def compact(self, dataset: str, key_cols: list[str]) -> tuple[int, int]:
        """Rewrite a dataset keeping only true revisions (rows, rows_after). Idempotent."""
        path = self._path(dataset)
        if not path.exists():
            return 0, 0
        old = pd.read_parquet(path)
        ident = list(dict.fromkeys(key_cols + ["as_of"]))
        kept = _collapse_revisions(old, ident)
        if len(kept) < len(old):
            kept.to_parquet(path, index=False)
        return len(old), len(kept)

    def query(self, sql: str) -> pd.DataFrame:
        """Run SQL where each dataset is a view named after its file."""
        con = duckdb.connect()
        for p in self.root.glob("*.parquet"):
            con.execute(f"CREATE VIEW {p.stem} AS SELECT * FROM read_parquet('{p.as_posix()}')")
        try:
            return con.execute(sql).df()
        finally:
            con.close()

    def latest(self, dataset: str, key_cols: list[str], known_before: str | None = None) -> pd.DataFrame:
        """Most recent known value per (key, as_of), optionally as of a past knowledge date."""
        if not self._path(dataset).exists():
            return pd.DataFrame()
        keys = ", ".join(key_cols + ["as_of"])
        where = f"WHERE known_at <= TIMESTAMP '{known_before}'" if known_before else ""
        sql = f"""
            SELECT * EXCLUDE (rn) FROM (
              SELECT *, row_number() OVER (PARTITION BY {keys} ORDER BY known_at DESC) AS rn
              FROM {dataset} {where}
            ) WHERE rn = 1 ORDER BY as_of
        """
        return self.query(sql)

    def datasets(self) -> list[str]:
        return sorted(p.stem for p in self.root.glob("*.parquet"))

    def summary(self) -> dict:
        out = {}
        for name in self.datasets():
            df = self.query(f"SELECT count(*) n, min(as_of) lo, max(as_of) hi, max(known_at) last_known FROM {name}")
            out[name] = df.iloc[0].to_dict()
        return out


def _value_cols(df: pd.DataFrame, ident: list[str]) -> list[str]:
    return [c for c in df.columns if c not in ident and c != "known_at"]


def _drop_unchanged(old: pd.DataFrame, new: pd.DataFrame, ident: list[str]) -> pd.DataFrame:
    """Rows of `new` whose values differ from the latest stored version of the same (key, as_of)."""
    vals = _value_cols(new, ident)
    latest = old.sort_values("known_at").drop_duplicates(subset=ident, keep="last")
    cols = ident + vals
    merged = new.merge(latest[cols], on=ident, how="left", suffixes=("", "__old"), indicator=True)
    changed = merged["_merge"] == "left_only"
    for c in vals:
        a, b = merged[c], merged[f"{c}__old"]
        both_na = a.isna() & b.isna()
        changed |= ~both_na & ~(a == b).fillna(False)
    return new.loc[changed.to_numpy()].reset_index(drop=True)


def _collapse_revisions(df: pd.DataFrame, ident: list[str]) -> pd.DataFrame:
    """Keep the first known_at of every run of identical values per (key, as_of)."""
    vals = _value_cols(df, ident)
    df = df.sort_values(ident + ["known_at"]).reset_index(drop=True)
    same_key = (df[ident] == df[ident].shift()).all(axis=1)
    same_val = pd.Series(True, index=df.index)
    for c in vals:
        a, b = df[c], df[c].shift()
        same_val &= ((a == b) | (a.isna() & b.isna())).fillna(False)
    return df[~(same_key & same_val)].sort_values(["as_of", "known_at"]).reset_index(drop=True)
