"""Bills and subscriptions from CSV exports Andres drops in data/bills/.

Never credentials, never bank logins. Luna reads the CSVs a bank or card site exports,
normalizes them into one table, and reports what repeats: upcoming renewals, charges that
got more expensive, and recurring charges that stopped showing up.

Input: any *.csv in data/bills/. Columns are detected by name, case-insensitive:
  date         "transaction date" | "trans date" | "date" | "posting date" | "post date"
  description  "description" | "merchant" | "payee" | "name" | "memo" | "narrative" | "details"
  amount       a single signed "amount" column, OR a "debit"/"withdrawal" + "credit"/"deposit" pair
Sign convention is normalized so that a charge is POSITIVE and a payment/refund is negative.
For a single signed column the file's majority sign is taken to be the charge sign (card exports
write purchases as negatives; most checking exports write them as positives). For a debit/credit
pair, amount = |debit| - |credit|.

Output: data/bills/transactions.parquet (transactions.csv if pyarrow is missing), deduped on
(date, description, amount), with a `merchant` key derived from the description: digits, store
numbers, phone numbers and filler words removed, first two words kept ("NETFLIX.COM 866-579-7172 CA"
-> "netflix", "LA FITNESS 0123 DALLAS TX" -> "la fitness").

Recurring detection: same merchant key, >= 60% of consecutive gaps near one cadence (monthly 24-38 d,
quarterly 80-100 d, yearly 330-400 d), >= 60% of amounts within +/-15% of the median. A single charge
whose description says "renew"/"annual"/"yearly" counts as yearly (one data point is all a domain
renewal ever gives you in a year of statements). Nothing is invented: rows that fail to parse are
counted and reported, never guessed.

## Integration
Tool functions: import_statements, recurring, renewals, price_creep, missing_charges, bills_summary
Scheduler jobs: import_statements nightly (22:10, after collector_full); bills_summary feeds the
  Sunday weekly review and the daily brief when renewals(7) is non-empty.
Dashboard lines: "Bills: N recurring, ~$X/mo; next renewal <merchant> <date>".
TOOL_GROUPS keywords: "bill", "bills", "subscription", "renewal", "renew", "recurring", "price went up",
  "price creep", "charged", "statement", "netflix" -> (import_statements, recurring, renewals,
  price_creep, missing_charges)
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from statistics import mean, median

import pandas as pd

from ..core.audit import Gate
from ..core.config import PATHS
from ._common import today

BILLS_DIR = PATHS.data / "bills"
NORMALIZED_STEM = "transactions"

_DATE_COLS = ("transaction date", "trans date", "date", "posting date", "post date", "posted date", "transaction_date")
_DESC_COLS = ("description", "merchant", "payee", "name", "memo", "narrative", "details")
_AMOUNT_COLS = ("amount", "transaction amount", "amt")
_DEBIT_COLS = ("debit", "withdrawal", "withdrawals", "debit amount", "money out")
_CREDIT_COLS = ("credit", "deposit", "deposits", "credit amount", "money in")

# Filler that appears in merchant strings but says nothing about who was paid.
_NOISE = {"com", "inc", "llc", "www", "the", "co", "corp", "ltd", "usa", "net", "org", "payment", "purchase",
          "pos", "debit", "card", "visa", "online", "recurring", "autopay", "ach", "web", "id", "ref",
          "checkcard", "sq", "tst", "pp", "paypal", "of", "and"}
_YEARLY_WORDS = ("renew", "annual", "yearly", "12 month", "1 year", "1yr")
AMOUNT_TOLERANCE = 0.15
CREEP_THRESHOLD = 0.10
_CADENCES = {"monthly": (24, 38, 30), "quarterly": (80, 100, 91), "yearly": (330, 400, 365)}


# ---- storage ----------------------------------------------------------------------

def _store_path(folder: Path) -> Path:
    """Parquet when pyarrow is importable, CSV otherwise. Whichever already exists wins."""
    pq, csv = folder / f"{NORMALIZED_STEM}.parquet", folder / f"{NORMALIZED_STEM}.csv"
    if pq.exists():
        return pq
    if csv.exists():
        return csv
    try:
        import pyarrow  # noqa: F401
        return pq
    except ImportError:
        return csv


def _load(folder: Path | None = None) -> pd.DataFrame:
    folder = folder or BILLS_DIR
    p = _store_path(folder)
    cols = ["date", "description", "merchant", "amount", "source"]
    if not p.exists():
        return pd.DataFrame(columns=cols)
    df = pd.read_parquet(p) if p.suffix == ".parquet" else pd.read_csv(p)
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
    return df[cols]


def _save(df: pd.DataFrame, folder: Path) -> Path:
    p = _store_path(folder)
    out = df.copy()
    out["date"] = out["date"].astype(str)
    if p.suffix == ".parquet":
        out.to_parquet(p, index=False)
    else:
        out.to_csv(p, index=False)
    return p


# ---- parsing ----------------------------------------------------------------------

def merchant_key(description: str) -> str:
    """Stable key for 'the same merchant' across months of slightly different descriptions."""
    tokens = re.split(r"[^A-Za-z0-9]+", str(description))
    words = [t.lower() for t in tokens if t and not any(c.isdigit() for c in t)]
    words = [w for w in words if w not in _NOISE and len(w) > 1]
    # Two-letter words after the first are almost always state codes ("... DALLAS TX", "... CA").
    words = words[:1] + [w for w in words[1:] if len(w) > 2]
    return " ".join(words[:2]) or "unknown"


def _pick(cols: list[str], candidates: tuple[str, ...]) -> str | None:
    for c in candidates:
        if c in cols:
            return c
    return None


def _to_amount(v) -> float | None:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v).strip().replace("$", "").replace(",", "")
    if not s or s.lower() == "nan":
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        x = float(s)
    except ValueError:
        return None
    return -x if neg else x


def _parse_file(path: Path) -> tuple[pd.DataFrame, dict, str]:
    """One CSV -> normalized rows. Returns (rows, skipped-by-reason, error)."""
    skipped: dict[str, int] = {}
    try:
        raw = pd.read_csv(path, dtype=str, skip_blank_lines=True)
    except Exception as e:  # noqa: BLE001 - any unreadable file is reported, not raised
        return pd.DataFrame(), skipped, f"unreadable ({type(e).__name__})"
    raw.columns = [str(c).strip().lower() for c in raw.columns]
    cols = list(raw.columns)
    dcol, tcol = _pick(cols, _DATE_COLS), _pick(cols, _DESC_COLS)
    acol = _pick(cols, _AMOUNT_COLS)
    debit, credit = _pick(cols, _DEBIT_COLS), _pick(cols, _CREDIT_COLS)
    if not dcol or not tcol or not (acol or debit or credit):
        return pd.DataFrame(), skipped, f"columns not recognized: {cols}"

    rows = []
    for _, r in raw.iterrows():
        d = pd.to_datetime(r.get(dcol), errors="coerce")
        if pd.isna(d):
            skipped["bad date"] = skipped.get("bad date", 0) + 1
            continue
        desc = str(r.get(tcol) or "").strip()
        if not desc or desc.lower() == "nan":
            skipped["no description"] = skipped.get("no description", 0) + 1
            continue
        if acol:
            amt = _to_amount(r.get(acol))
        else:
            de, cr = _to_amount(r.get(debit)) if debit else None, _to_amount(r.get(credit)) if credit else None
            amt = None if de is None and cr is None else abs(de or 0.0) - abs(cr or 0.0)
        if amt is None:
            skipped["no amount"] = skipped.get("no amount", 0) + 1
            continue
        rows.append({"date": d.date(), "description": desc, "amount": round(amt, 2)})
    df = pd.DataFrame(rows)
    if df.empty:
        return df, skipped, ""
    if acol:
        # Card exports write purchases as negatives; checking exports usually as positives.
        # The majority sign in the file is the charge sign.
        nz = df["amount"][df["amount"] != 0]
        if len(nz) and (nz < 0).sum() > len(nz) / 2:
            df["amount"] = -df["amount"]
    df["merchant"] = df["description"].map(merchant_key)
    df["source"] = path.name
    return df, skipped, ""


def import_statements(folder: str = "") -> dict:
    """Read every CSV export in data/bills/ into one deduped transactions table. Counts what was skipped and why."""
    root = _under_data(folder) if folder else BILLS_DIR
    root.mkdir(parents=True, exist_ok=True)
    existing = _load(root)
    files, errors, skipped_total, frames = [], {}, {}, []
    for p in sorted(root.glob("*.csv")):
        if p.stem == NORMALIZED_STEM:
            continue
        df, skipped, err = _parse_file(p)
        files.append(p.name)
        for k, v in skipped.items():
            skipped_total[k] = skipped_total.get(k, 0) + v
        if err:
            errors[p.name] = err
        elif not df.empty:
            frames.append(df)
    read = sum(len(f) for f in frames)
    if frames:
        new = pd.concat([existing] + frames, ignore_index=True)
    else:
        new = existing
    before = len(existing)
    new = new.drop_duplicates(subset=["date", "description", "amount"], keep="first").sort_values(["date", "description"])
    new = new.reset_index(drop=True)
    added = len(new) - before
    path = _save(new, root) if frames or before else None
    Gate().check(1, "import_statements", {"files": files, "added": added, "skipped": skipped_total})
    return {"files": files, "rows_read": read, "rows_added": added, "duplicates": max(read - added, 0),
            "skipped": skipped_total, "errors": errors, "total": len(new), "path": str(path) if path else ""}


def _under_data(rel: str) -> Path:
    """A caller-supplied folder is only ever a subfolder of data/: an agent-reachable path argument
    must not read or write anywhere else on the disk."""
    p = (PATHS.data / rel).resolve()
    if PATHS.data.resolve() not in p.parents and p != PATHS.data.resolve():
        raise ValueError(f"folder must be under data/: {rel}")
    return p


# ---- analysis ---------------------------------------------------------------------

def _cadence(dates: list[date], descriptions: list[str]) -> tuple[str, int] | None:
    gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
    for name, (lo, hi, default) in _CADENCES.items():
        need = 2 if name == "yearly" else 3     # two visits 90 days apart are not a quarterly subscription
        if len(dates) >= need and gaps and sum(lo <= g <= hi for g in gaps) / len(gaps) >= 0.6:
            return name, int(round(median(gaps)))
    if len(dates) == 1 and any(w in descriptions[-1].lower() for w in _YEARLY_WORDS):
        return "yearly", 365
    return None


def recurring(months: int = 6) -> dict:
    """Recurring charges: merchant, cadence, last and average amount, next expected date. Average over the last N months."""
    df = _load()
    charges = df[df["amount"] > 0]
    if charges.empty:
        return {"count": 0, "items": [], "note": "no transactions imported yet; drop CSV exports in data/bills/"}
    t = today()
    window_start = t - timedelta(days=30 * int(months))
    items = []
    for merchant, g in charges.groupby("merchant"):
        g = g.sort_values("date")
        dates, amounts = list(g["date"]), list(g["amount"])
        med = median(amounts)
        close = sum(abs(a - med) <= AMOUNT_TOLERANCE * med for a in amounts) / len(amounts)
        if close < 0.6:
            continue
        cad = _cadence(dates, list(g["description"]))
        if not cad:
            continue
        name, gap = cad
        recent = [a for d, a in zip(dates, amounts) if d >= window_start] or amounts
        items.append({
            "merchant": merchant, "description": g["description"].iloc[-1], "cadence": name, "cadence_days": gap,
            "count": len(dates), "last_date": dates[-1].isoformat(), "last_amount": round(amounts[-1], 2),
            "avg_amount": round(mean(recent), 2), "next_expected": (dates[-1] + timedelta(days=gap)).isoformat(),
            "amounts": [round(a, 2) for a in amounts], "dates": [d.isoformat() for d in dates],
        })
    items.sort(key=lambda i: i["next_expected"])
    monthly_cost = sum(i["avg_amount"] for i in items if i["cadence"] == "monthly")
    monthly_cost += sum(i["avg_amount"] / 3 for i in items if i["cadence"] == "quarterly")
    monthly_cost += sum(i["avg_amount"] / 12 for i in items if i["cadence"] == "yearly")
    return {"count": len(items), "items": items, "monthly_equivalent": round(monthly_cost, 2)}


def renewals(days: int = 30) -> dict:
    """Recurring charges expected in the next N days. Annual ones come first and are flagged."""
    t = today()
    end = t + timedelta(days=int(days))
    up = []
    for i in recurring()["items"]:
        nx = date.fromisoformat(i["next_expected"])
        if t <= nx <= end:
            up.append({"merchant": i["merchant"], "cadence": i["cadence"], "expected": nx.isoformat(),
                       "in_days": (nx - t).days, "amount": i["last_amount"], "annual": i["cadence"] == "yearly"})
    up.sort(key=lambda u: (not u["annual"], u["expected"]))
    return {"days": int(days), "count": len(up), "annual": [u for u in up if u["annual"]], "upcoming": up,
            "total": round(sum(u["amount"] for u in up), 2)}


def price_creep() -> dict:
    """Recurring merchants whose latest charge is more than 10% above their 6-month average (latest excluded)."""
    t = today()
    cutoff = t - timedelta(days=180)
    out = []
    for i in recurring()["items"]:
        pairs = list(zip(i["dates"], i["amounts"]))[:-1]
        prior = [a for d, a in pairs if date.fromisoformat(d) >= cutoff] or [a for _, a in pairs]
        if len(prior) < 2:
            continue
        avg = mean(prior)
        if avg > 0 and i["last_amount"] > avg * (1 + CREEP_THRESHOLD):
            out.append({"merchant": i["merchant"], "last_amount": i["last_amount"], "avg_amount": round(avg, 2),
                        "pct": round((i["last_amount"] / avg - 1) * 100, 1), "since": i["last_date"]})
    out.sort(key=lambda o: -o["pct"])
    return {"count": len(out), "items": out}


def missing_charges() -> dict:
    """Recurring charges overdue by more than one cadence: a cancelled service or a missed bill."""
    t = today()
    out = []
    for i in recurring()["items"]:
        nx = date.fromisoformat(i["next_expected"])
        overdue = (t - nx).days
        if overdue > i["cadence_days"]:
            out.append({"merchant": i["merchant"], "cadence": i["cadence"], "last_date": i["last_date"],
                        "last_amount": i["last_amount"], "expected": nx.isoformat(), "days_overdue": overdue})
    out.sort(key=lambda o: -o["days_overdue"])
    return {"count": len(out), "items": out}


def bills_summary() -> str:
    """Short plain-text block on bills for the brief and the weekly review."""
    rec = recurring()
    if not rec["count"]:
        return "Bills: nothing recurring found. Drop bank or card CSV exports in data/bills/."
    kinds = {}
    for i in rec["items"]:
        kinds[i["cadence"]] = kinds.get(i["cadence"], 0) + 1
    parts = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items()))
    lines = [f"Bills: {rec['count']} recurring ({parts}), about ${rec['monthly_equivalent']:.0f}/mo."]
    up = renewals(30)
    for u in up["upcoming"][:6]:
        tag = "ANNUAL " if u["annual"] else ""
        lines.append(f"  {tag}{u['merchant']} ${u['amount']:.2f} on {u['expected']} ({u['in_days']}d)")
    for c in price_creep()["items"][:4]:
        lines.append(f"  up: {c['merchant']} ${c['avg_amount']:.2f} -> ${c['last_amount']:.2f} (+{c['pct']:.0f}%)")
    for m in missing_charges()["items"][:4]:
        lines.append(f"  stopped: {m['merchant']} last seen {m['last_date']} ({m['days_overdue']}d overdue)")
    return "\n".join(lines)
