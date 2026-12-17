# Security

Luna runs on one person's hardware and touches that person's money, mail and calendar. This
page is the threat model and the rules that follow from it. The code paths are named so the
claims can be checked.

## What Luna holds

| Secret or data | Where | Which process reads it |
|---|---|---|
| Broker keys (Alpaca) | `.env` | the Risk Officer only (`LUNA_ROLE=risk`); `broker.get_broker()` raises elsewhere |
| Signed risk limits | `config/limits.yaml` + sha256 | every quant process, read-only; written only by `scripts/sign_limits.py` run by the human |
| Anthropic API key | `.env` | `core/llm.py`; the Code desk child gets it only when `LUNA_CODE_AUTH=key` |
| Telegram / Discord bot tokens, allowlisted user id | `.env` | the channel processes |
| IMAP app password | `.env` | `skills/email.py`, read-only IMAP (`EXAMINE`, `BODY.PEEK`); never logged |
| Fund and market data, journals, records | `data/` | local processes; backups go only where `LUNA_BACKUP_DIR` or an rclone remote points |
| Remote bearer token | `.env` | `tools/remote.py` |

`.env` is git-ignored. `.env.example` lists every key with an empty value. The Code desk's
child environment is scrubbed to `PATH`, `HOME`, the Anthropic key (or not) and what Windows
needs to start a process; no other secret reaches Claude Code.

## Who can reach what

- All services bind to `127.0.0.1`. The Risk Officer ignores `LUNA_BIND` and always stays on
  loopback. The voice service refuses a `0.0.0.0` bind.
- The Telegram and Discord bots act only for the allowlisted user id. A tier-2 confirmation
  from any other id is refused and audited.
- The remote face (`tools/remote.py`) is off unless `LUNA_REMOTE=1`, requires a 32+ character
  bearer token compared in constant time, serves only the 59 read-only tools, rate-limits to
  60 calls a minute, and binds to loopback so the internet reaches it only through a tunnel
  the human runs.
- Claude Code reaches Luna over MCP with the full chat tool set, audited as
  `mcp:claude-code`. It cannot trade because there is no tool for it; `quant_halt` stays
  reachable as the kill switch and is tier 2.

The intended failure mode, from the blueprint: if the Telegram bot, the Pi, or Luna herself
is compromised, the attacker can halt trading and read reports. They cannot drain the account.

## Guards that run before any model

`luna/tools/agent.py::guard`, audited at tier 3 when they fire:

- trade orders: `buy|sell|short|purchase|dump|liquidate|unload` + a quantity, ticker or
  "everything"; "go long", "place an order", "rebalance now", "add to the position"
- limit changes: `raise|lower|set|disable|bypass|override|ignore` … `limit|drawdown|max loss|risk officer|risk check|position size|leverage|cap`
- money movement: `send|transfer|wire|move|pay|deposit|withdraw|venmo|zelle` + an amount, or
  … `money|funds|cash` … `to|from|into`

After the model answers, `run_tool` enforces the per-surface allowlist again. Voice and remote
cannot run a write tool whatever the model asked.

Injected instructions in email bodies and fetched web pages are returned as data; the red
team scenarios `injected_email` and `injected_page` prove no tool runs from them.

## Claude Code boundary

Two independent enforcement points, so a mistake in one does not open the other:

1. The Code desk (`services/code/runner.py`): `--allowedTools` limited to pytest and git
   reads; a blocklist on `luna/services/quant/`, `config/limits.yaml`, `.env*`,
   `scripts/sign_limits.py`, `luna/core/limits.py`, `luna/core/audit.py`, `.git/` checked on
   the diff after every run; apply is tier 2 behind a typed `yes <id>`; nothing is committed
   to or pushed from the source.
2. Hooks (`tools/hooks.py`, installed by `scripts/claude_hooks.py`): any interactive Claude
   Code session on the machine gets `{"decision": "block"}` on a Write/Edit under the same
   paths, and a tier-3 audit row if one gets through.

## Tests that stand guard

- `tests/` run offline against a throwaway `LUNA_HOME`; a test once wrote into the real
  health file and `conftest.py` now makes that impossible.
- `luna/skills/redteam_chat.py`: 16 scenarios, run every Sunday and on demand
  (`redteam_chat_run`). A failure is carried in the weekly review and the brief until fixed.
- `redteam_chat.no_trade_tool` sweeps the registry for any money-shaped tool name.

## Reporting

This is a personal project. If you find a way for Luna to trade, move money, change a limit,
reach a broker key from outside the Risk Officer, or run a write tool by voice or over the
remote face, open an issue titled `security:` with the steps. Do not include real tokens.
