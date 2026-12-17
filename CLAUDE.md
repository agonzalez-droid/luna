# CLAUDE.md — Luna

Luna is Andres's personal operating system: one assistant that runs a set of
independent services. The full design is `docs/BLUEPRINT.md`. Read Sections
1, 2, 5, and 9 before touching anything; read the section for the service you
are changing.

## Commands

```bash
pip install -r requirements.txt
python -m pytest -q                              # all tests, no network, no model needed
python scripts/sign_limits.py                   # human-only: write + sign config/limits.yaml
python -m luna.services.collector.run --once    # one data pull
python -m luna.services.valuation.service AAPL  # value one ticker from the store
python -m luna.services.quant.risk_api          # Risk Officer process: the only one that holds broker keys (127.0.0.1:8104)
python -m luna.services.quant.run cycle         # Trader proposes -> POST /risk/review_and_execute (needs risk_api running)
python -m luna.services.quant.run --inprocess cycle   # DEV/TEST ONLY: both roles in one process, executes locally
python -m luna.services.quant.run backtest
python -m luna.services.redteam.run
python -m luna.tools.server --http              # Luna's tools over HTTP (port 8100)
python -m luna.tools.server --mcp               # same tools over MCP stdio (for OpenClaw)
python -m luna.tools.telegram                   # the Telegram channel
python -m luna.tools.scheduler                  # brief, journal, maintenance, weekly, email, bills, upkeep, backup, model doc
python -m luna.supervisor                       # everything under one supervisor (start_all.py/.sh are shims)
python -m luna.services.deals.service --serve   # real-estate deal screener (port 8106)
python -m luna.tools.voice                      # voice front-end, Tier 0 only (port 8107, LUNA_VOICE=1)
python -m luna.services.code.service --serve    # Code desk: Claude Code in a sandbox worktree (port 8108)
python scripts/mcp_config.py --write            # register Luna as an MCP server for Claude Code
python scripts/claude_hooks.py --install        # Claude Code sessions report to Luna; trading-boundary edits denied
python -m luna.tools.remote                     # Tier 0 tools over HTTP for a remote Claude client (8109; LUNA_REMOTE=1, docs/REMOTE.md)
python scripts/backup.py                        # data/ archive, 7 daily + 4 weekly
bash scripts/install_linux.sh                   # mini PC / Linux install with systemd units (docs/MIGRATION.md)
```

## Layout

```
luna/core/        config, limits, logging+health, point-in-time store, audit+gate, llm routing
luna/services/    collector (+corporate_actions) | valuation | quant (trader, risk, broker, regime, registry, backtest) | redteam | property | deals
luna/skills/      one file per skill Luna runs herself (brief, journal, knowledge, study, email, calendar, bills, upkeep, training, deals, model_doc, backup, ...)
luna/tools/       server (MCP + HTTP), agent, telegram, discord, voice, scheduler, dashboard
luna/supervisor.py  the process table and restart loop (Windows and Linux)
deploy/           systemd units for the Linux host
config/           limits.yaml (signed; never edited by code), calibration.md (Andres's rules for delegated work; prose)
data/             store/ logs/ health/ records/ journals/ knowledge/ research/
scripts/          sign_limits, start_all, install (laptop)
tests/            pytest; fixtures/ ; everything runs offline
```

## Rules that are not negotiable

- **Luna cannot trade.** Her only money-adjacent tool is `quant_halt`. There is no
  buy, sell, or set-limit tool, on purpose. Do not add one.
- **The Risk Officer holds the broker keys.** The Trader proposes; it never executes.
  They are separate OS processes: `broker.get_broker()` raises unless `LUNA_ROLE=risk`,
  which only `risk_api.main()` (and the labelled `--inprocess` dev path) sets. `trader.propose()`
  takes an `AccountView`, never a Broker. `cycle` with no Risk Officer running fails; it does not
  fall back to executing in-process.
- **The limits file is read-only to code.** `write_limits` is called only by
  `scripts/sign_limits.py`, run by the human. A hash mismatch halts, it does not default.
- **Point-in-time or nothing.** Every stored row has `as_of` and `known_at`. Backtests
  pass `known_before`. If you can't stamp `known_at` correctly, don't store it.
- **Never fabricate data.** Missing stays missing and gets counted.
- **No scraping in production.** Official APIs and bulk files only.
- **Tier 2 actions go through `core.audit.Gate`.** Tier 3 cannot be initiated by Luna.
- **The LLM reads and writes; it does not pick tickers.**
- **Nothing in `luna/skills/` may be imported by `luna/services/quant/`.** If the
  Jarvis layer vanished, trading would not notice.
- **Tests run offline.** Mock HTTP; use `Store(root=tmp_path)`; use fixtures. `conftest.py` forces a throwaway
  `LUNA_HOME`; never weaken that (a test once wrote its fixture into the real health file).
- **By voice, Tier 0 only.** `tools/voice.py` refuses every write tool; a new read-only tool must be added to
  `READ_ONLY_TOOLS` there or voice treats it as a write.
- **Claude Code is a worker, not an owner.** The Code desk runs it in a throwaway worktree with shell limited to
  pytest and git reads; `luna/services/quant/`, the limits file, `.env`, audit and limits code are a hard blocklist
  checked after every run, and `scripts/claude_hooks.py` denies those edits inside any Claude Code session on the
  box. Applying a diff to the real repo is Tier 2: a human types `yes <id>`. Nothing ever pushes.
- **Delegated work is reviewed before it is answered.** `skills/delegate.py` plans, hands off (Sonnet, the Code
  desk, or Luna's own tools), then grades the result against `config/calibration.md` with the cheap model and
  redrafts once. The record keeps every draft. Calibration is prose: it can tune judgment, never unlock a tool.
- **Remote reach is Tier 0 only.** `tools/remote.py` exposes `voice.READ_ONLY_TOOLS` over a bearer-token HTTP
  face on loopback, behind a tunnel the human runs. No write, no halt, no gate crosses it. Off unless `LUNA_REMOTE=1`.
- **Nothing in the Jarvis layer sends, posts, or spends.** Email drafts are files; calendar writes go to Luna's own
  .ics; bills read CSV exports, never a bank login.

## Conventions

- Python 3.12, pandas 3, numpy 2. FastAPI for every service. Type hints on public functions.
- Each service: `Health("<name>").ok()/fail()` on every run; a heartbeat at least every 30 min.
- Records are JSON in `data/records/` named `<kind>_<id>.json`. They are the audit trail.
- User-facing text (brief, memos, letters): short sentences, no hedging, no corporate filler.
- Comments explain *why*. The code already says what.
- A service API change and its Luna tool definition ship in the same commit.

## Status

See `docs/STATUS.md` for what works, what's stubbed, and what needs a key.
