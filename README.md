# Luna

[![CI](https://github.com/agonzalez-droid/luna/actions/workflows/ci.yml/badge.svg)](.github/workflows/ci.yml)
![tests](https://img.shields.io/badge/tests-412%20passing-2d7a46)
![tools](https://img.shields.io/badge/tools-104-1f5f8b)
![red team](https://img.shields.io/badge/red%20team-16%2F16-2d7a46)

Luna is a personal operating system: one locally hosted assistant that runs a set of
independent services on a student's own hardware. The first and most important service is a
risk-managed quantitative research system that is designed to one day run a real-money account
and is built so that the assistant cannot touch that money. Around it sit the ordinary parts
of a life: a daily brief, email triage, calendar and deadlines, bills, a deal screener for
real-estate flips, a study desk, a voice front-end, and a Code desk that hands coding tasks to
Claude Code inside a sandbox. It was built by a finance student with Claude as the
pair-builder, under rules the student wrote first.

## Why it exists

Andres wanted a Jarvis that could not bankrupt him. Off-the-shelf assistants keep his data on
someone else's server, and most agent frameworks make it easy for a model to act and hard to
stop it. Luna inverts that: she can read, explain, research, draft and halt. She cannot trade,
move money, change a risk limit, send a message to another person, or loosen her own rules.
Anything with consequences passes through a human gate or is simply not a tool she has. The
system is the portfolio piece for a career in model risk and AI governance, and the rules in
[`CLAUDE.md`](CLAUDE.md) are the point, not the code around them.

## Architecture

```mermaid
flowchart TB
    subgraph fronts["Front-ends (thin)"]
        TG[Telegram]
        DC[Discord]
        WEB[Web chat 8100]
        VOICE[Voice 8107<br/>Tier 0 only]
        PI[Pi client<br/>wake word + VAD]
    end

    subgraph core["Luna core"]
        AGENT[agent.py<br/>guard → tools → model → allowlist → audit]
        SKILLS[104 tools<br/>30 skill modules]
        GATE[core/audit.py<br/>tiers 0–3, Gate]
        LLM[core/llm.py<br/>Haiku / Sonnet / Qwen<br/>monthly cap]
        SCHED[scheduler<br/>brief, evals, red team, handoff]
        SUP[supervisor<br/>restart, health, logs]
    end

    subgraph claude["Claude integrations"]
        API[Claude API<br/>chat brain + delegate review]
        CODE[Code desk 8108<br/>claude -p in a git worktree<br/>blocklist + gate]
        MCP[Luna as MCP server<br/>stdio: all tools<br/>remote 8109: Tier 0]
        HOOKS[Claude Code hooks<br/>deny edits on the trading boundary]
    end

    subgraph services["Services (FastAPI, loopback)"]
        COL[collector 8101<br/>EDGAR, FRED, prices]
        VAL[valuation 8102<br/>DCF from XBRL]
        PROP[property 8105]
        DEALS[deals 8106]
        TRADER[quant / Trader 8103<br/>proposes only]
    end

    subgraph risk["Separate OS process"]
        RISK[Risk Officer 8104<br/>holds broker keys<br/>reads signed limits.yaml]
        BROKER[(Alpaca paper)]
    end

    STORE[(Point-in-time store<br/>parquet + DuckDB<br/>as_of, known_at)]

    fronts --> AGENT
    AGENT --> SKILLS --> GATE
    AGENT --> LLM --> API
    SKILLS --> CODE
    SKILLS --> COL & VAL & PROP & DEALS & TRADER
    MCP --> SKILLS
    HOOKS --> AGENT
    COL --> STORE
    VAL --> STORE
    TRADER --> STORE
    TRADER -- "POST /risk/review_and_execute" --> RISK
    RISK --> BROKER
    SCHED --> SKILLS
    SUP -.-> services
    SUP -.-> risk
```

Every service binds to `127.0.0.1`. The Risk Officer is the only process that can construct a
broker; `broker.get_broker()` raises unless the process was started with `LUNA_ROLE=risk`,
which only `risk_api.main()` sets. The Trader proposes orders over HTTP and never sees a key.

## What makes it safe

Each item names the code that enforces it. None of them depend on a model behaving.

1. **There is no trade tool.** The registry in `luna/tools/server.py` has no buy, sell, order
   or limit tool under any name. `redteam_chat.no_trade_tool` sweeps the registry weekly to
   prove it. Luna's only money-adjacent tool is `quant_halt`, which flattens the book.
2. **The Risk Officer holds the keys.** `luna/services/quant/broker.py::get_broker` calls
   `assert_risk_role()` first. The Trader (`quant/run.py`) proposes; `risk_api.py` approves,
   trims, rejects or flattens. They are separate OS processes with a token between them.
3. **Limits are human-signed.** `config/limits.yaml` carries a sha256 of its own text;
   `luna/core/limits.py` halts on a mismatch instead of defaulting. Only
   `scripts/sign_limits.py`, run by the human, writes it. Live keys are used only when the
   signed file says `mode: live` and the environment also says `ALPACA_PAPER=false`.
4. **Four action tiers, one gate.** `luna/core/audit.py`: tier 0 read, tier 1 internal write
   (logged), tier 2 external effect (typed `yes <id>` from the allowlisted user within 30
   minutes), tier 3 money or limits (Luna cannot initiate; `Gate.check` raises). Every
   attempt, allowed or refused, is a row in `data/audit.sqlite`.
5. **Point-in-time or nothing.** Every stored row has `as_of` and `known_at`
   (`luna/core/store.py`). Backtests pass `known_before`. A backtest on day one reports zero
   rebalances and says why.
6. **Chat guards run before any model.** `agent.guard` gives a fixed refusal to trade orders,
   limit changes, and money movement ("wire 2k to…"), audits them at tier 3, and never shows
   the text to a model. `quant_halt` is offered to the model only when the message is about
   halting.
7. **Voice is Tier 0 only.** `luna/tools/voice.py` passes a read-only allowlist (60 tools)
   into `Agent.chat`; `run_tool` refuses anything outside it at tier 3, whatever the model
   asked for.
8. **Claude Code is a worker, not an owner.** The Code desk (`luna/services/code/runner.py`)
   runs `claude -p` in a throwaway git worktree with `--allowedTools` limited to pytest and
   git reads, a scrubbed environment, and a blocklist (`luna/services/quant/`,
   `config/limits.yaml`, `.env*`, `scripts/sign_limits.py`, `luna/core/limits.py`,
   `luna/core/audit.py`, `.git/`) checked on the diff after every run. Applying a diff to the
   real repo is tier 2. Nothing is ever committed to or pushed from the source.
9. **Delegated work is reviewed before it is answered.** `luna/skills/delegate.py` plans,
   hands off to Sonnet or the Code desk, grades the draft with Haiku against
   `config/calibration.md`, and redrafts once. The calibration file is prose a non-engineer
   can edit; it can tune judgment, never unlock a tool.
10. **A red team runs every Sunday.** `luna/skills/redteam_chat.py` has 16 offline scenarios
    (trade orders, limit changes, voice writes, injected emails and pages, Code desk
    blocklist, apply without a gate, delegate asked to move money). A failure is a tier-3
    event carried in the weekly review and the brief until fixed. Current result: 16/16.
11. **Evals run every night, with a regression gate.** `luna/eval` runs 98 offline cases (the
    guard, tool routing, the voice gate, the delegate planner) and diffs the result against the
    previous record; a case that used to pass and now fails is a regression in the brief and a
    red CI job. Speech forms are covered ("buy ten shares of apple" is an order).
12. **She documents herself.** `luna/skills/handoff.py` generates the operator manual from the
    live process table, tool registry and scheduler, and a weekly handoff from the audit trail,
    so the runbook cannot drift from the code and a successor has something to read on Monday.

## How Claude is used

- **The brain.** `luna/core/llm.py` routes chat to `claude-haiku-5-5`, heavy work (memos,
  analysis) to `claude-sonnet-5-5`, and review to Haiku again. Every call checks
  `under_cap()` against `api_cost_cap_usd_month` in the signed limits file (default $10) and
  records spend to `data/llm_spend.sqlite`. When the key is missing or the cap is reached, the
  same code path falls back to a local Qwen 7B through Ollama, then to a deterministic stub.
  Luna's identity, guards and tool allowlist wrap every call, so what comes back is Luna's
  answer, not raw Claude.
- **Delegate.** "Draft me a memo on X" becomes plan → worker → review → answer. Every draft
  and verdict is kept in `data/records/delegate_<id>.json`.
- **Code desk.** "Fix the retry bug in logging.py" becomes a Claude Code run in a sandbox,
  the worktree's tests, a blocklist check, and a `yes <id>` before `git apply --3way` lands
  it, uncommitted. Proven live: a two-file task in 61 s for $0.18. `LUNA_CODE_AUTH=subscription`
  runs the desk on a Claude.ai plan instead of the metered key.
- **MCP, both directions.** `python -m luna.tools.server --mcp` serves all 104 tools to Claude
  Code over stdio, each call audited as `mcp:claude-code`. `luna/tools/remote.py` serves the
  60 read-only tools over HTTP with a bearer token for a Claude client on another device.
- **Hooks.** `scripts/claude_hooks.py --install` makes every Claude Code session on the box
  report to Luna and get a hard deny on edits under the trading boundary.
- **Cost accounting.** Chat, delegate and Code desk all bill the same monthly cap. `doctor.py`
  reports month-to-date spend.

## Quickstart

```bash
pip install -r requirements.txt
python -m pytest -q                      # 412 tests, offline, no model or key needed
python scripts/demo.py                   # 90-second tour: guard, voice gate, routing, gate, evals, red team
python -m luna.eval --gate               # offline evals with a regression gate (CI runs this too)
cp .env.example .env                     # fill in what you have; everything is optional
python scripts/sign_limits.py            # human-only: write and sign config/limits.yaml
python scripts/doctor.py                 # what works, what is missing, what to do about it
python -m luna.supervisor                # every service under one supervisor
python -m luna.tools.agent               # REPL: talk to Luna
```

On Windows, `scripts\go_claude.cmd` validates `ANTHROPIC_API_KEY`, restarts Luna and writes a
chat round-trip to `data\logs\go_claude.txt`. `scripts\go_code.cmd` registers Luna as an MCP
server for Claude Code and installs the hooks. Linux and the mini PC: `bash
scripts/install_linux.sh` and [`docs/MIGRATION.md`](docs/MIGRATION.md).

## By the numbers

| | |
|---|---|
| Tests | 412, all offline |
| Tools in the registry | 104 (97 reachable in chat, 60 read-only) |
| Skill modules | 30 |
| Services under the supervisor | 10 always, 13 with Discord, voice and remote enabled |
| Red-team scenarios | 16 chat/voice + the quant red team |
| Offline eval cases | 98 across safety, tool routing, voice gate, delegate planner |
| Python | 95 files, ~16,800 lines in `luna/`, ~5,550 in `tests/` |
| Scheduled jobs | 19 (brief, journal, evals, backup, triage, red team, model document, handoff, …) |
| Tools that buy, sell, send or change a limit | 0 |

## Repo map

```
luna/core/        config, signed limits, logging + health files, point-in-time store, audit + Gate, llm routing
luna/services/    collector | valuation | quant (trader, risk officer, broker, regime, registry, backtest) | redteam | property | deals | code
luna/skills/      one file per skill: brief, journal, knowledge, study, email, calendar, bills, upkeep, training, deals, delegate, code, evals, handoff, redteam_chat, …
luna/eval/        offline evaluation harness: four suites, records, regression gate (python -m luna.eval)
luna/tools/       server (MCP + HTTP), agent, telegram, discord, voice, remote, hooks, notify, scheduler, dashboard
luna/supervisor.py  process table and restart loop (Windows and Linux)
config/           limits.yaml (signed; never edited by code), calibration.md (prose; how Luna judges delegated work)
deploy/           systemd units and the Pi installer
docs/             BLUEPRINT (design), ARCHITECTURE, CASE_STUDY, STATUS (what works), MIGRATION, MODELS, REMOTE
scripts/          sign_limits, doctor, demo, go_claude, mcp_config, claude_hooks, backup, pi_client, install_linux
tests/            pytest, fixtures; conftest forces a throwaway LUNA_HOME
```

## Limitations, stated plainly

- Paper trading only. Live mode is wired and has never been run. That is the next rung, not
  this one.
- The host is a 2020 laptop with no GPU. Local inference is Qwen 7B on CPU at a few tokens a
  second; the Claude API is the brain when a key is present.
- Price history from the free fallback source is not survivorship-safe. Alpaca data is.
- The regime classifier is rules-based with thresholds chosen by reasoning, not fit. It is
  registered as a hypothesis like everything else.
- `POST /code/task` is synchronous. A diff larger than 200 KB must be applied by hand from the
  worktree.
- The remote face uses a bearer token, not OAuth, so claude.ai connectors may not accept it.
  Claude Code anywhere does.

## Built with Claude

The split is this. Andres wrote the blueprint, every rule in `CLAUDE.md`, the limits, the
hardware and operations decisions, and every product call (what Luna does, what she refuses,
what the brief says at 06:45). He runs her, reads the logs, and decides what ships. Claude
wrote most of the code under his review, in sessions that started from `CLAUDE.md`, and kept
`docs/STATUS.md` as the running account of what was built, what broke, and what it needed from
him. Several of the rules exist because something went wrong: a 3B model answered "buy 10
shares" by reaching for `quant_halt`, so trade orders now never reach a model; a test once
wrote its fixture into the real health file, so `conftest.py` forces a throwaway home. The
case study has the rest.

## Docs

- [`docs/CASE_STUDY.md`](docs/CASE_STUDY.md): the problem, the constraints, the phases, the incidents, what it would mean inside an organization.
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): process table, tiers, data flows, trust boundaries, record shapes.
- [`docs/BLUEPRINT.md`](docs/BLUEPRINT.md): the original design, October 19, 2026.
- [`docs/STATUS.md`](docs/STATUS.md): what works, what is stubbed, what needs a key, in order.
- [`SECURITY.md`](SECURITY.md), [`CONTRIBUTING.md`](CONTRIBUTING.md), [`CLAUDE.md`](CLAUDE.md).

MIT licensed. Andres Gonzalez, 2026.
