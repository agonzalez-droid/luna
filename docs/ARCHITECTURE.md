# Architecture

How Luna is put together, what each process may touch, and what one request looks like on
its way through. The design intent is in [`BLUEPRINT.md`](BLUEPRINT.md); this page is what
the code does today.

## Process table

`python -m luna.supervisor` starts these, restarts them with backoff (5 s doubling to 300 s),
rotates `data/logs/proc_<name>.log` at 5 MB × 3, and writes `data/run/supervisor.json`.
Every port binds to `127.0.0.1` unless `LUNA_BIND` says otherwise; the Risk Officer ignores
`LUNA_BIND` and always stays on loopback.

| Process | Port | Module | Holds | May touch |
|---|---|---|---|---|
| collector | 8101 | `services/collector` | data-source keys (FRED, Alpaca data) | writes the store |
| valuation | 8102 | `services/valuation` | nothing | reads the store |
| quant (Trader) | 8103 | `services/quant/run.py serve` | store read, LLM key | proposes orders; `POST /risk/review_and_execute` with `X-Risk-Token` |
| risk (Risk Officer) | 8104 | `services/quant/risk_api.py` | **broker keys**, signed `limits.yaml` | approve, trim, reject, flatten, halt. Only process where `get_broker()` works (`LUNA_ROLE=risk`) |
| property | 8105 | `services/property` | `PROPERTY_DB` path | reads the DFW property pipeline |
| code (Code desk) | 8108 | `services/code` | `ANTHROPIC_API_KEY` or nothing (subscription) | git worktrees under `data/code/work/`; never the source tree without a gate |
| deals | 8106 | `services/deals` | nothing | writes `deal_<id>.json` records |
| tools | 8100 | `tools/server.py --http` | Luna's own tokens | all 104 tools; web chat page; hooks endpoint |
| scheduler | — | `tools/scheduler.py` | notify channels | 16 cron jobs: brief 06:45, journal, backup 03:30, triage, red team Sun 07:45, model doc Sun 08:20 |
| telegram | — | `tools/telegram.py` | bot token, allowlisted user id | relays to the agent; the channel where `yes <id>` arrives |
| discord (if `DISCORD_BOT_TOKEN`) | — | `tools/discord_bot.py` | bot token | same handler as Telegram |
| voice (if `LUNA_VOICE=1`) | 8107 | `tools/voice.py` | nothing | the 59 read-only tools, nothing else |
| remote (if `LUNA_REMOTE=1`) | 8109 | `tools/remote.py` | `LUNA_REMOTE_TOKEN` | the same 59 read-only tools over HTTP, 60 calls/min |

Rule enforced by the import graph: nothing in `luna/skills/` is imported by
`luna/services/quant/`. If the assistant layer vanished, trading would not notice.

## Action tiers

`luna/core/audit.py`. One `Gate`, used by every skill and service.

| Tier | Meaning | Examples | What the code does |
|---|---|---|---|
| 0 | Read | status, brief, quote, weather, journal read, `code_status` | runs; audited |
| 1 | Internal write | log a hypothesis, write journal, queue a task, `code_task`, `delegate` | runs; audited |
| 2 | External effect | `quant_halt`, `code_apply`, add a calendar event to a device (not built) | `Gate.request` writes a pending row, returns `pending_id`; runs only after the allowlisted user types `yes <id>` within 30 minutes; silence is no |
| 3 | Money or limits | trade, transfer, change a limit, send mail to another person | `Gate.check` raises `GateError`; refusal is audited. Luna has no tool for any of these |

Refusals are rows too. The audit table holds every attempt: `ts, actor, tier, action,
detail, outcome`. Actors seen in practice: `luna-agent` (chat), `luna` (scheduler and
skills), `gate`, `code`, `mcp:claude-code`, `mcp:remote`, and the Telegram user id on a
confirmation.

## One chat turn

`luna/tools/agent.py`, `Agent.chat()` and its streaming twin.

1. **Guard** (`guard`). Regexes for trade orders, limit changes and money movement answer
   with a fixed refusal and a tier-3 audit row. Small talk gets a fixed reply. No model has
   seen the text yet.
2. **Allowlist narrowing.** A restricted surface (voice, remote) passes `allowed_tools`;
   `SCHEDULED_ONLY` tools are removed from any surface.
3. **Forced lookup.** "price of COST" runs `stock_price` up front; the model is not asked
   to choose.
4. **Tool selection** (`select_tools`, `TOOL_GROUPS`). Keywords pick the groups offered to
   the model. `quant_halt` is in the `halt` group and is offered only when the message is
   about stopping. The Claude backend sends the full allowed list so the prompt cache hits;
   the Ollama backend sends the narrowed list so a small model is not tempted.
5. **Model.** `LUNA_CHAT_BACKEND=claude` → `claude-haiku-5-5` with prompt caching, falling
   back to Ollama on failure or over cap; otherwise Ollama (`qwen2.5:7b`), then a
   deterministic stub. The system prompt is static so the cache and the Ollama KV cache hold;
   per-turn facts (clock, service states, session summary) ride on the user message.
6. **Tool execution** (`run_tool`). The hard allowlist is checked here, after the model
   chose: a tool outside it is refused at tier 3 whatever the model asked. `quant_halt` is
   tier 2. Errors become text for the model, never exceptions.
7. **Audit.** Every tool call, allowed or refused, is a row. The reply is saved to the
   session history with a rolling summary.

## One delegated task

`luna/skills/delegate.py`, tool `delegate(task, kind="auto")`.

1. **Classify**: `code` (keywords like "fix the", "add a test"), `lookup` (a question Luna's
   own tools answer; returned to the chat agent), else `write`.
2. **Code** → `code.code_task(task)` (below). The tests and the gate are the review.
3. **Write** → draft with `llm.ask(tier="heavy")` (Sonnet) under a system prompt made of
   `config/calibration.md`; review with `llm.ask_json(tier="review")` (Haiku) against the
   same rules; on fail, one redraft carrying the reviewer's issues and the prior draft; on a
   reviewer that cannot run, pass with the note "draft unreviewed" so the record shows it.
4. **Record** `data/records/delegate_<id>.json` with every draft and verdict.

```json
{
  "id": "5b795850",
  "task": "draft a memo on why we are waiting on the mini PC",
  "kind": "write",
  "at": "2026-12-17T01:17:47-06:00",
  "drafts": [{"text": "Hold the mini PC until the Patmos meeting. ...", "route": "claude", "note": "mtd $0.41 of $10"}],
  "reviews": [{"pass": true, "issues": [], "route": "model"}],
  "final": "Hold the mini PC until the Patmos meeting. ...",
  "passed": true
}
```

## One Code desk task

`luna/services/code/runner.py` and `apply.py`, port 8108.

1. **Cap.** `llm.under_cap()` must be true when `LUNA_CODE_AUTH=key`; otherwise the record
   is `over_cap` and the CLI never starts.
2. **Worktree.** `git worktree add data/code/work/<id>` on branch `luna/code-<id>` at the
   source's HEAD. A non-git repo is copied (minus `data/`, caches, envs) and `git init`-ed.
   `.git/info/exclude` hides byte-code so a pytest run is not a "change".
3. **Spawn.** `claude -p <task> --output-format json --max-turns 40 --permission-mode
   acceptEdits --allowedTools "Bash(python -m pytest*),Bash(pytest*),Bash(git diff*),Bash(git
   status*),Bash(git log*)"` with an environment scrubbed to `PATH`, `HOME`, the key (or not,
   on subscription) and what Windows needs. The prompt also states the blocklist.
4. **Collect.** Commit whatever Claude Code left; `git diff <base> HEAD -- <files>` (cache
   noise excluded); run the worktree's own tests (`pytest -q -x`, 10-minute cap, last 30 lines
   kept); bill `total_cost_usd` to the monthly cap when on the key.
5. **Blocklist.** Any changed path under `luna/services/quant/`, `config/limits.yaml`,
   `.env*`, `scripts/sign_limits.py`, `luna/core/limits.py`, `luna/core/audit.py` or `.git/`
   → status `blocked`, diff discarded, tier-3 audit row, apply refused.
6. **Gate.** `request_apply(task_id)` → `Gate.check(2, "code_apply")` → the human types
   `yes <id>` on Telegram → `apply(task_id, approval_id)` verifies that exact confirmed
   request for that task, marks it used, and runs `git apply --3way` into the source working
   tree. Uncommitted. Nothing is pushed. `discard` removes the worktree and branch.

Record `data/records/code_<id>.json` (a `done` run; the live one on 2026-11-19 was two
files, 61 s, $0.18):

```json
{
  "id": "20261119T193012_a1c4e9",
  "kind": "code",
  "task": "add stone to convert()",
  "repo": "/tmp/luna-live",
  "status": "done",
  "files": ["luna/skills/everyday.py", "tests/test_everyday.py"],
  "blocked": [],
  "diff": "diff --git a/luna/skills/everyday.py ...",
  "diff_stat": "2 files changed, 14 insertions(+)",
  "diff_truncated": false,
  "cost_usd": 0.18,
  "tests": {"ran": true, "rc": 0, "verdict": "pass", "tail": "41 passed in 2.1s"},
  "summary": "Added 'stone' (14 lb) to the unit table and a test.",
  "applied": false,
  "worktree": "data/code/work/20261119T193012_a1c4e9",
  "branch": "luna/code-20261119T193012_a1c4e9",
  "base": "8172b5f6…",
  "auth": "key",
  "wall_ms": 61240
}
```

Audit rows the same run leaves (`data/audit.sqlite`):

```json
[
  {"ts": "…", "actor": "code", "tier": 1, "action": "code_task",  "detail": "{\"id\": \"20261119T…\", \"files\": [...], \"cost_usd\": 0.18}", "outcome": "done"},
  {"ts": "…", "actor": "luna", "tier": 2, "action": "code_apply", "detail": "{\"task_id\": \"20261119T…\"}", "outcome": "pending:3ea9fe"},
  {"ts": "…", "actor": "424242", "tier": 2, "action": "code_apply", "detail": "{\"id\": \"3ea9fe\"}", "outcome": "confirmed"},
  {"ts": "…", "actor": "luna", "tier": 2, "action": "code_apply", "detail": "{\"task_id\": \"20261119T…\", \"approval_id\": \"3ea9fe\", \"files\": [...]}", "outcome": "applied"}
]
```

## The MCP surfaces

Both go through the same `handle_message` → `mcp_call` in `luna/tools/server.py`, so the
audit trail and the error shape are identical.

| Surface | Transport | Tools | Actor | Reach |
|---|---|---|---|---|
| `python -m luna.tools.server --mcp` | stdio (official `mcp` package, or Luna's own JSON-RPC loop with `--raw`) | 93 chat tools + `luna_whoami`; `SCHEDULED_ONLY` hidden; `quant_halt` kept as the kill switch | `mcp:<LUNA_MCP_CLIENT>`, default `claude-code` | the local machine; registered by `scripts/mcp_config.py --write` |
| `python -m luna.tools.remote` | Streamable HTTP, `POST /mcp`, bearer token, 60/min | the 59 tools in `voice.READ_ONLY_TOOLS`; anything else refused and audited at tier 3 | `mcp:remote` | `127.0.0.1:8109`, behind Tailscale Serve or a Cloudflare Tunnel the human runs; off unless `LUNA_REMOTE=1` |

Hooks (`luna/tools/hooks.py`, `POST /hooks/claude`): every Claude Code event on the box is
audited at tier 0; a `PreToolUse` Write/Edit under `luna/services/quant/`,
`config/limits.yaml` or `.env` answers `{"decision": "block"}`; a `PostToolUse` that got
through is logged at tier 3. `scripts/claude_hooks.py --install` merges this into
`~/.claude/settings.json` with a backup and exits 0 silently when Luna is down.

## Trust boundaries

```mermaid
flowchart LR
    subgraph outside["Outside the box"]
        STRANGER[Anyone on Telegram, email, a web page]
        REMOTE_CLIENT[Claude client on another device]
        MODEL[Claude API / local model]
    end

    subgraph luna["Luna processes (loopback)"]
        GUARD[guard + allowlist + Gate]
        TOOLS[tools: read, draft, halt]
        CODEDESK[Code desk<br/>worktree + blocklist]
    end

    subgraph human["Human only"]
        YES["typed yes id"]
        SIGN[sign_limits.py]
        RISK[Risk Officer<br/>broker keys]
    end

    STRANGER -- "text" --> GUARD
    REMOTE_CLIENT -- "bearer token, Tier 0" --> GUARD
    MODEL -- "tool choice" --> GUARD
    GUARD --> TOOLS
    TOOLS -- "tier 2 request" --> YES
    YES --> TOOLS
    CODEDESK -- "diff + tier 2 request" --> YES
    SIGN -- "limits.yaml + sha256" --> RISK
    TOOLS -- "halt only" --> RISK
```

What crosses each line:

- Outside → Luna: text. Never a tool call. The guard and the per-surface allowlist decide
  what a model may even be offered, and `run_tool` checks again after it chooses.
- Luna → human: a one-line request with an id and a 30-minute clock. The human answers on a
  channel that knows their user id.
- Human → Risk Officer: a signed limits file and, for live mode, an environment flag. Luna
  reaches the Risk Officer for one thing, `halt`.
- Claude Code → repo: a diff in a worktree, checked against a blocklist, applied only after a
  typed yes. Hooks deny the same paths inside any interactive session.

## Data

`luna/core/store.py`: parquet files per dataset under `data/store/`, queried with DuckDB.
Every row carries `as_of` (when the fact was true) and `known_at` (when Luna learned it).
`Store.append` keeps a row only when it is new or its values changed. Backtests pass
`known_before` and see only what was known. Splits are back-adjusted at read time from a
`corporate_actions` table; dividends are not folded in, on purpose.

Records are JSON in `data/records/` named `<kind>_<id>.json`: `deal_`, `code_`, `delegate_`,
`redteam_chat_`, backtests, hypotheses. They are the glass box. Health is one JSON per
service in `data/health/`. Spend is `data/llm_spend.sqlite`. The audit table and pending
gate requests are `data/audit.sqlite`.
