# SETUP.md — the six things only you can do

Everything else is built and tested. Do these in order, when you have time.
Total: about 30 minutes, plus waiting on Alpaca's account approval.

## 1. Alpaca account (do this first; approval takes days)
Open an account at alpaca.markets. Choose **Roth IRA** if offered on signup;
if the IRA flow doesn't expose API keys, open a plain individual account for
now — it will run the $100 plumbing test and paper trading, and the Roth gets
the core sleeve later. Generate **paper** API keys from the dashboard.

## 2. Telegram
You already have a bot. Make a **new** token from @BotFather (the old one may be
loose), then message @userinfobot to get **your numeric user id**. Luna ignores
everyone except that id.

## 2b. Discord (optional, same bot as the September Luna)
`DISCORD_BOT_TOKEN` and `DISCORD_ALLOWED_USER_ID` in `.env`; `scripts\enable_discord.cmd`
copies them from the WSL build and installs discord.py. In the Developer Portal the bot needs
**Message Content Intent** on. DM her or @mention her; `/reset` clears that channel's memory.

## 3. Keys into `.env`
```
cp .env.example .env
```
Fill: `ALPACA_API_KEY`, `ALPACA_API_SECRET` (paper), `TELEGRAM_BOT_TOKEN`,
`TELEGRAM_ALLOWED_USER_ID`, `EDGAR_USER_AGENT` (your real email — SEC requires it),
`LUNA_HALT_TOKEN` (any long random string). `ANTHROPIC_API_KEY` is optional;
without it Luna runs entirely on the free local model. `FRED_API_KEY` is optional
(free at fred.stlouisfed.org); without it the collector uses the public CSV feed.

## 4. Laptop stays awake + starts Luna at logon
PowerShell as Administrator, from the repo folder:
```
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\install_windows.ps1
```
This sets no-sleep-on-AC, ignores lid close, installs Ollama + qwen2.5:7b, and
registers a Scheduled Task that starts Luna at logon and restarts on crash.
Keep the laptop plugged in.

## 5. Sign the limits file
```
python scripts/sign_limits.py --name "Andres Gonzalez" --mode mock
```
`mock` = internal simulated broker. Switch to `--mode paper` once Alpaca keys
are in. `--mode live` is Phase 6, months away, and asks you to type
"I understand". Any hand edit to `config/limits.yaml` without re-running this
script halts the system — that's the point.

## 6. Local model (free)
If the installer didn't do it: install Ollama, then `ollama pull qwen2.5:7b` (or `qwen2.5:3b` on an 8 GB laptop; see `docs/MODELS.md`).
Chat with Luna from the terminal: `python -m luna.tools.agent`, or just type to her on Telegram.
Without it Luna still runs; text outputs show `[no model available]`.

---

## First run

### Doctor
```
python scripts/doctor.py
```
Run this first. It prints a ✓/✗ checklist (Python, packages, keys, limits
file, Ollama and which model fits your RAM, internet, power settings, disk,
service health, data store) and a "what to do next" list ordered by the steps
above. It never prints a secret and always exits 0.

```
python -m pytest -q                          # should be all green, no keys needed
python -m luna.services.collector.run --once # first data pull (needs internet)
python -m luna.services.quant.run cycle      # propose -> risk review -> execute (mock)
python -m luna.tools.server --http           # Luna's tools on :8100
```
Then `bash scripts/start_all.sh` (WSL2) or `python scripts/start_all.py` (native)
runs everything. Send `/brief` to the bot. Send `/status` for the 30-second view.

## Optional: feed the brief
The morning brief reads two YAML files you keep by hand. Examples ship next to them:
```
cp data/deadlines.example.yaml data/deadlines.yaml   # title + due date; brief shows the next 7 days
cp data/tasks.example.yaml data/tasks.yaml           # title + priority; brief shows the top 3 open
```
Drop a `calendar.ics` export in `data/` too and it merges into the same section.

Two more one-time seeds, both safe to re-run:
```
python scripts/seed_registry.py    # the starting hypotheses from blueprint 8.6, plus the graveyard
python scripts/seed_knowledge.py   # StudyDesk notes + three docs about Luna herself into the knowledge base
```
Property Intel: set `PROPERTY_DB` in `.env` to the tarrant-backtest `backtest.db`
path (default `~/Projects/tarrant-backtest/backtest.db`). Read-only; no outreach.

## Mounting Luna's tools in OpenClaw
Luna's tools are an MCP server: `python -m luna.tools.server --mcp` (stdio).
Point OpenClaw's MCP config at that command with `LUNA_HOME` set to this folder.
The tools it gets: brief, where_are_we, journal, hypotheses, knowledge search,
flashcards, reading list, research memo, follow-ups, overnight queue, weekly
review, quant status/explain/research, and **halt**. There is no trade tool.

## Later (not needed to start)
- Investment club data vendor: drop exports into `data/research/`. Research only.
- Move services off the laptop before `--mode live`.
- Raspberry Pi voice front-end: Phase 8.

## The other Luna (personal-agent in WSL)
There are two Lunas on this laptop. The September build (`~/personal-agent` inside the
OpenClawGateway WSL distro: Discord, web app, voice, Canvas, Google, personas, 62/62 evals)
is the brain and front door. This repo is her services layer. She reaches it as MCP tools
through `mcp/luna_services_server.py` in her repo. For that to work:
1. In this repo's `.env`, set `LUNA_BIND=0.0.0.0` and restart (`scripts\restart_luna.cmd`).
2. In WSL: `cd ~/personal-agent && git am /mnt/c/Users/agonz/Projects/luna_merge.patch`
   (or apply it from wherever the patch landed), then `.venv/bin/pip install httpx`.
3. `.venv/bin/python -m agent lint` should show the new tools once the Windows services are up.
4. `scripts/luna.sh start`, then in Discord: "how's the book?"

## Moving to the mini PC (Linux)

See `docs/MIGRATION.md`. Short version: `git clone`/copy the repo, copy `data/`, `config/limits.yaml` and `.env`,
re-point `PROPERTY_DB`, then `bash scripts/install_linux.sh --with-ollama` and `systemctl status luna`.
The limits file hash covers file text only, so it does not need re-signing on the new host.
