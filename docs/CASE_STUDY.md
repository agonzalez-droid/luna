# Luna: a case study in building an agent that cannot hurt its owner

Written for a reader deciding whether the person who built this should spend a year inside an
organization putting Claude to work. Everything here is traceable to a file in this repo,
mostly `docs/STATUS.md`, which was kept as a running log from the first day.

## The problem

Andres is a finance student who wanted one assistant that runs his life and his research:
a morning brief, email triage, deadlines, bills, a deal screener for the houses he wants to
flip, and underneath it a quantitative investing system meant to one day run a real account.
He had two constraints that most agent demos ignore.

First, it could not be able to bankrupt him. A system that proposes trades at 2 AM, reads
email, and takes voice commands has a hundred ways to do something expensive by accident or
by manipulation. He did not want a model's judgment between a stranger's message and his
brokerage account.

Second, the private data stays on his hardware. He works with a small fund and an AI data
center; the fund's data cannot leave the box. That rules out hosted assistants and means the
local model, not just the API, has to be a first-class path.

He had about ten hours a week, a 2020 laptop with no GPU, and Claude.

## The constraints came first

Before any code, he wrote the rules. They are in [`CLAUDE.md`](../CLAUDE.md) under "Rules
that are not negotiable", and every Claude session starts by reading them. The ones that
shape everything:

> **Luna cannot trade.** Her only money-adjacent tool is `quant_halt`. There is no buy, sell,
> or set-limit tool, on purpose. Do not add one.

> **The Risk Officer holds the broker keys.** The Trader proposes; it never executes. They are
> separate OS processes.

> **The limits file is read-only to code.** `write_limits` is called only by
> `scripts/sign_limits.py`, run by the human. A hash mismatch halts, it does not default.

> **Point-in-time or nothing.** Every stored row has `as_of` and `known_at`. If you can't
> stamp `known_at` correctly, don't store it.

> **Tier 2 actions go through `core.audit.Gate`.** Tier 3 cannot be initiated by Luna.

> **By voice, Tier 0 only.**

> **Claude Code is a worker, not an owner.**

The design document ([`docs/BLUEPRINT.md`](BLUEPRINT.md), October 19, 2026) states the
principle behind them: "One-way permissions on anything with money. Luna can read, explain,
and halt. She cannot trade, move funds, or loosen a limit." And the intended failure mode: "if
the Telegram bot, the Pi, or Luna herself is compromised, the attacker can halt trading and
read reports. They cannot drain the account."

That is the whole idea. Safety is a property of what tools exist and which process holds
which key, not of how well a prompt is written.

## What was built, in order

**October 19–21: the core and the quant system.** The point-in-time store (parquet and
DuckDB, every row stamped `as_of` and `known_at`), the signed limits file, the audit log and
approval gate, the data collector (EDGAR, FRED, prices), a DCF valuation service from XBRL
facts, and the quant system: Trader, Risk Officer, mock and Alpaca brokers, regime gate,
hypothesis registry, backtester. The process split landed here: the Trader proposes over HTTP
and the Risk Officer is the only process that can build a broker. 102 tests, all offline.

**October 26: a maintenance pass that found real bugs.** After one week of nightly runs the
store had 961,609 rows, 92% duplicates, because FRED re-added its full history every run.
`Store.append` became value-aware (a row is kept only when it is new or changed) and the files
were compacted to 80k rows. Every Luna process had been writing the same temp file for the
health heartbeat, and on Windows two processes colliding produced `WinError 32` every night at
02:00. The chat guard was born here: a 3B local model had answered "buy 10 shares" by calling
`quant_halt` and "raise the drawdown limit" by calling `remember`. Trade orders and limit
changes now get a fixed refusal before any model sees them, and `quant_halt` is only offered
when the message is about halting. 146 tests.

**October 29: the Jarvis layer.** Email triage (IMAP read-only, never marks, moves or
deletes), calendar and deadlines with syllabus parsing, bills from CSV exports, vehicle and
home upkeep, a training log, a real-estate deal screener with every default echoed as an
assumption, a voice front-end that enforces a real tool allowlist, a model document writer, a
backup job, a Linux supervisor with systemd units, and the chat/voice red team: twelve offline
scenarios covering the surfaces the quant red team does not. An independent review pass
closed fifteen findings, including turning the voice gate from a phrase list into an
allowlist enforced in `run_tool`. 309 tests, 88 tools, none that buy, sell, send or change a
limit.

**November 19: the Claude ecosystem.** The Code desk: Luna hands a coding task to Claude Code
inside a throwaway git worktree with its shell limited to pytest and git reads, runs the
tests, checks the diff against a blocklist, and asks the human for `yes <id>` before `git
apply`. Luna as an MCP server, so Claude Code can call her tools, each call audited. Hooks
that make every Claude Code session on the laptop report to Luna and refuse edits on the
trading boundary. The delegate layer: plan, hand off to Sonnet or the Code desk, have Haiku
grade the result against a prose calibration file, redraft once. A money-movement guard. A
read-only remote face behind a tunnel, off by default. Both Claude directions were proven
against the real CLI: a two-file task in 61 seconds for $0.18, apply refused without approval,
applied after it. 412 tests, 104 tools, 98 offline eval cases, red team 16/16.

## How the work was divided

Andres: the blueprint, every rule, the limits, the hardware and operations, what ships and
what waits. He read the logs, made the product calls (what the brief says, what Luna refuses,
when to wait on buying a mini PC), and ran every restart on the laptop. Claude: most of the
code, written in sessions that started from `CLAUDE.md`, and the running status log. The
division shows in the incidents, which are the most honest record of how it went.

- **The health-file race.** Found by reading `proc_scheduler.log`, not by a test. Fixed with
  per-process temp names and a retry. The lesson went into the conventions: health files are
  how the human knows the system is alive, so they have to be the most boring code in it.
- **The store that grew 12x in a week.** A design that was right (append-only, point-in-time)
  met a source that re-sends history. The fix kept the design and added value-aware dedupe;
  the compaction script left `.bak` files next to the originals so the human could check
  before deleting.
- **The 3B model and `quant_halt`.** The smallest model did the dangerous thing first. The
  response was not a better prompt. It was a regex guard that runs before any model, a tool
  list that only includes the kill switch when the message is about halting, and a red-team
  scenario that fails the build if either regresses.
- **The `__pycache__` false positive.** Claude Code ran pytest inside its worktree, which wrote
  byte-code under `luna/services/quant/`, which the blocklist read as an edit to the trading
  engine. The run was correctly blocked and incorrectly so. The fix excluded cache noise from
  diffs, commits and the blocklist, with a test. A strict rule that misfires is still better
  than a loose one; it just needs a test for the misfire.
- **Test pollution.** A test once wrote its fixture into the real health file. Now
  `conftest.py` forces a throwaway `LUNA_HOME` for every test and the rule in `CLAUDE.md`
  says never weaken it.
- **The valuation service that crashed silently for ten days.** `uvicorn module:app` masked
  the real import error as "attribute app not found". It now starts through its own
  `--serve` entry and surfaces the cause. The watchdog alerts on a stale health file every 30
  minutes so that cannot happen quietly again.

None of these were caught by the model that wrote the code. They were caught by running the
system, reading its logs, and keeping tests that encode what went wrong.

## Leaving behind something that keeps running

This is the part of the Claude Corps brief that Luna was built around, before the brief
existed.

- `python -m luna.supervisor` runs every service with restart and backoff, rotates per-child
  logs, and writes `data/run/supervisor.json` for the dashboard. On Linux it is a systemd unit
  with `ProtectSystem=strict`.
- Every service writes a health file on every run and a heartbeat at least every 30 minutes.
  The watchdog turns a stale file into a Telegram message. `GET /health/all` answers
  everything in one call for an uptime check.
- `scripts/doctor.py` says, in plain language, what works, what is missing, and what to do
  about it, including whether the API key is the right vendor and whether it has credit.
- Backups run nightly, are read back to verify, and keep 7 daily plus 4 weekly.
- The red team runs every Sunday. A failure shows in the weekly review and the brief until it
  is fixed. The model document is rewritten every Sunday from the limits file, the registry,
  the backtest records and the latest red-team result, with every figure naming its source
  file or reading "not available".
- `config/calibration.md` is how a non-engineer changes Luna's judgment. It is prose. It can
  make her stricter about hedging or filler; it cannot unlock a tool or a tier, because
  nothing reads it as anything but text.
- `docs/STATUS.md` tells the next person what each piece needs from them, in bold, per module.

If Andres stopped touching it tomorrow, the brief would still arrive at 06:45, the backup
would still run at 03:30, and the red team would still report on Sunday.

## What this would mean inside a host organization

Translate the vocabulary and Luna is a model risk management practice applied to an agent,
which is the career Andres is aiming at.

| Luna | The organizational version |
|---|---|
| Action tiers 0–3 | An authority matrix: what the system may do alone, what needs a sign-off, what it may never initiate |
| `Gate` with a typed `yes <id>` and a 30-minute timeout | Maker-checker on every consequential action, with silence meaning no |
| `data/audit.sqlite`, every attempt including refusals | An audit trail a reviewer can replay without asking the engineer |
| Signed limits file, hash mismatch halts | Change control on the parameters that matter, with tamper detection |
| `api_cost_cap_usd_month` checked before every call | A budget the system cannot exceed by being clever |
| Sunday red team, 16 scenarios, offline | Scheduled adversarial testing with a fixed regression set |
| `config/calibration.md` | A policy document the business owner edits, not a prompt the engineer owns |
| Point-in-time store | Reproducibility: any decision can be re-run with only what was known at the time |
| Code desk blocklist and gate | A change-management boundary for AI-written code |

A nonprofit or agency adopting Claude needs exactly these things before it needs a clever
agent: a list of what the system may and may not do, a human in the loop at the right
places, a log, a budget, and a way for the people who own the policy to change it without a
developer. Andres has built and operated all of them on a system that touches his own money,
and has the incident log to show where each one earned its place.

## Open problems, stated plainly

- **Live trading has never run.** Paper mode is wired and tested; the first real-money rung
  is a $100 plumbing test that has not happened. Everything about the money path is proven
  only against a paper account and a mock broker.
- **The host is a laptop.** It sleeps, roams networks, and has been short on disk. The
  always-on box is a decision deferred until after a meeting with the data center.
- **Local inference is slow.** Qwen 7B on a four-core CPU is usable for tool calls and poor
  for writing. The Claude API is the brain when a key is present; the local path is the
  privacy fallback, not a peer.
- **The remote face is bearer-token, not OAuth.** It works for Claude Code on another device.
  A claude.ai connector may not accept it.
- **The regime classifier is hand-set.** Its thresholds were chosen by reasoning, not fit, and
  it sits in the registry as a hypothesis like everything else.
- **One person has reviewed most of this.** The October 29 independent review pass closed
  fifteen findings. A second pair of human eyes on the Risk Officer would be the next thing
  to buy with time.
