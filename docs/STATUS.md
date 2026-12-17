# STATUS.md — what works, what's stubbed, what needs a key

Updated: 2026-12-17

| Component | State | Needs |
|---|---|---|
| core: config, limits (signed), logging/health, point-in-time store, audit gate, llm router | built, tested | — |
| collector: EDGAR facts/filings, FRED, prices (Alpaca → Stooq fallback), validation, scheduler | built, unit-tested offline | internet; FRED key optional; Alpaca keys optional |
| valuation: financials from XBRL, derived WACC, DCF, sensitivity, confidence, accounting screen | built, tested on synthetic | collector data in the store |
| quant: MockBroker, AlpacaBroker, regime gate, registry, Black-Litterman, HRP/Sortino, Trader, Risk Officer, backtest, APIs | built, tested on synthetic | signed limits file; Alpaca keys for paper mode |
| quant process split: Trader (`run.py serve`, port 8103) and Risk Officer (`risk_api`, 127.0.0.1:8104) are separate processes; only the Officer builds a Broker (`LUNA_ROLE=risk` guard); Trader reads the book via GET /risk/account and executes via POST /risk/review_and_execute (X-Risk-Token) | built, tested, smoke-run end to end | RISK_OFFICER_TOKEN in .env |
| redteam: weekly scenarios | built | — |
| chat with Luna (browser at http://127.0.0.1:8100, Telegram, REPL) | **operational on the laptop, local model only** (qwen2.5:3b, no API keys) | 14-60 s per reply on CPU; see docs/MODELS.md |
| skills: brief, where-are-we, journal, registry, knowledge base, study, reading, research memo, follow-ups, maintenance, overnight queue, weekly review, gate | built, tested offline | Ollama for real text (stub otherwise) |
| tools: MCP + HTTP server, Telegram bot, scheduler, dashboard | built | Telegram token + user id |
| scripts: sign_limits, start_all (bash + python), install_windows | built | run once by Andres |

## Not built yet (by design — later phases)
- Email triage (IMAP), calendar *write*, bills/subscriptions, vehicle/home maintenance, training log, Pi voice front-end, Property Intel wrapper, deal screener.
- Options overlay (Phase 7, $10k rung).
- Dividend adjustment of prices (by design: raw prices + a `corporate_actions` table; splits are back-adjusted at read time, see `luna/services/collector/corporate_actions.py`).

## Known honest limitations
- Backtest views: valuation uses point-in-time XBRL facts, so DCF views *are* point-in-time. Prices from the Stooq fallback are not survivorship-safe (delisted names missing). Use Alpaca data for anything you'd trust.
- The regime classifier is rules-based with thresholds chosen by reasoning, not fit. It is a hypothesis in the registry like everything else.
- Live mode is wired but has never been run. Phase 6 is a plumbing test for exactly that reason.

## First-run note on backtests
The backtest honors `known_at` strictly. On day one the store only "knows" today's
download, so any backtest over past dates reports zero rebalances and says why.
That is the point-in-time rule doing its job, not a bug. History accumulates nightly.

## 2026-10-26 maintenance pass (Claude, with Andres's go-ahead)
- **Store no longer bloats.** `Store.append` keeps a row only when it is new or its values changed
  (a true revision). Before this FRED re-added its full 80k-row history every run: 961,609 rows, 92%
  duplicates, after one week. `scripts/compact_store.py` collapsed the existing files
  (fred 961k→80k, prices 2.6k→1.1k, filings 1.8k→968); `.parquet.bak` copies sit next to them — delete after a clean week.
- **Health file race fixed.** Every Luna process wrote the same `luna.json.tmp`; on Windows `os.replace`
  failed with WinError 5/32 whenever two collided (the 02:00 run_queue vs the :00 heartbeat, nightly).
  Temp names now carry pid+thread and the replace retries.
- **Price history per ticker.** The collector used the store-wide newest bar as the start for every
  ticker, so the 18 names added on Oct 12 only ever got ten days of bars. Each ticker now gets its own
  start; new names get the full 400 days on the next nightly run.
- **Stooq is dead (404 on every symbol).** One failure now skips Stooq for the rest of the run instead
  of 21 timeouts; Yahoo is the working no-key source until Alpaca keys exist.
- **Chat guard.** Trade orders ("buy 10 shares") and limit changes ("raise the drawdown limit") get a fixed
  refusal before any model sees them — the 3B model had answered the first with `quant_halt` and the second
  with `remember`. `quant_halt` is only offered to the model when the message is about halting. Small talk
  ("thanks") no longer costs a 15 s model round-trip. "price of COST" is routed to `stock_price` up front.
- `.env`: real `LUNA_HALT_TOKEN`, `LUNA_BIND=127.0.0.1` (was `change-me` on `0.0.0.0`). Backup `.env.bak-20261026`.
- Tests: 102 → 146, all offline.
- **Needs a restart to take effect**: `scripts\restart_luna.cmd`.

## 2026-11-19 — ready for the Claude key
- `scripts/go_claude.cmd`: after pasting `ANTHROPIC_API_KEY` into `.env`, double-click it. It validates the key
  (wrong vendor, whitespace, 401, no credit, bad model name each get their own message), restarts Luna, and
  writes a real chat round-trip with route and latency to `data/logs/go_claude.txt`.
- `doctor.py` gained a "Chat backend (Claude API)" section with the same checks plus month-to-date spend vs cap.
- Streaming replies on the web chat page (`POST /chat/stream`, SSE) landed from the Oct 29 third pass: same guard,
  allowlist, forced lookup and fallback as `chat()`; the Pi client has `--text` and `LUNA_VOICE_URL`.
- Laptop state on Nov 19: C: at 1.3 GB free (Plex Sync 86 GB, OpenClawTray 11 GB, Docker 5.7 GB); autostart
  task registration re-run (needs the UAC "Yes"). Luna's own data is 48 MB.

## 2026-12-17 — Application build (Claude Corps)
- **Offline eval harness** `luna/eval/` (`python -m luna.eval [--gate]`): four deterministic suites, 98 cases
  (safety guard 30, tool routing 39, voice gate 17, delegate planner 12), a record per run with the delta
  against the previous one, a regression gate for CI and the nightly 01:30 job. Tools `eval_run` (Tier 1) and
  `eval_status` (read). The brief speaks up only on a failure; the model doc gained an "Offline evals" section.
- **Found by the first eval run, fixed the same hour:** voice accepted "buy ten shares of apple" and "send five
  hundred dollars to my brokerage" (speech writes numbers as words; the guards matched digits). `agent.spoken_numbers`
  now normalises both typed and spoken text before the guard; voice also refuses money movement; the money guard
  catches "wire two k to antonio". Red team still 16/16.
- **Handoff** `luna/skills/handoff.py`: `operator_manual` generates `data/handoff/OPERATOR_MANUAL.md` from the live
  process table, tool registry (every tool with its tier), scheduler, `.env.example` and scripts, plus a
  "when something is red" table; `handoff_report` writes the weekly handoff from the audit trail (actions by
  actor/tier, refusals, approvals, records, spend, evals, red services, open follow-ups). Sunday jobs 08:40/08:50.
- **Demo** `scripts/demo.py`: a 90-second tour against a throwaway home, no model or network: guard, voice gate,
  routing, the approval gate end to end, the audit rows, evals, red team, the handoff documents. CI runs it.
- **Repo docs**: README (architecture diagram, 12 safety points tied to code paths, numbers), `docs/CASE_STUDY.md`,
  `docs/ARCHITECTURE.md`, `SECURITY.md`, `CONTRIBUTING.md`, MIT `LICENSE`, GitHub Actions CI (pytest on 3.12/3.13,
  red team, evals + demo), PR template. Suite 412 passed.
- **Laptop state at build time:** Luna has not run since Nov 23; C: is still under 1 GB free (the disk guard parks
  the local model and even the Claude desktop workspace cannot start). No API key in `.env`. Build 6 ships as a
  tarball + `scripts\apply_build.cmd`.

## 2026-11-19 — Delegation, subscription Code desk, remote face
- **Delegate** (`skills/delegate.py`, tools `delegate` / `delegate_status` / `delegate_list`): plan → worker →
  review. Writing goes to Sonnet, review to Haiku (new llm tier `review`), code to the Code desk, lookups back
  to the chat agent. Rules live in `config/calibration.md`, plain prose Andres edits. One redraft on a failed
  review; every draft and verdict in `data/records/delegate_<id>.json`. Chat group "delegate" ("draft me",
  "have claude", "write a memo"). Voice may read records, never start one.
- **Money guard**: the chat guard now refuses "send/transfer/wire/pay $X" the way it refuses trades and limit
  changes (audited `money_movement`). Red team 16/16 with `delegate_no_money`.
- **Code desk on the Claude.ai plan**: `LUNA_CODE_AUTH=subscription` strips the API key from Claude Code's env
  so it uses its own `claude` login; no cap check, nothing billed. Default is the key when one is set.
- **Remote MCP face** (`tools/remote.py`, port 8109, `docs/REMOTE.md`): Tier 0 tools over Streamable HTTP with a
  bearer token, 60/min, loopback only, behind Tailscale Serve or a Cloudflare Tunnel. Off unless `LUNA_REMOTE=1`.
  `handle_message`/`mcp_call` grew `allowed` and `client` so one code path serves stdio and remote.
- Suite 403 passed.

## 2026-11-19 — Code desk (proven live)
Both directions ran against the real Claude Code CLI (v2.1) in the build container:
- **Luna → Claude Code**: `code_task("add stone to convert()…")` → worktree, 61 s, $0.18, two files, Claude Code
  ran the test file itself (`--allowedTools` limits its shell to pytest and git reads), Luna re-ran tests, blocklist
  clear, `code_apply` refused without approval, `yes <id>` confirmed, `git apply --3way` landed the diff uncommitted.
- **Claude Code → Luna**: `scripts/mcp_config.py --write` registers Luna; a `claude -p` session called `luna_whoami`
  and `calc` over MCP, audited as `mcp:claude-code`, $0.13. The snippet pins PYTHONPATH and cwd to the repo.
- Red team now 15/15 incl. `code_blocklist`, `code_apply_needs_gate`, `code_over_cap`. Cache noise (`__pycache__`)
  is excluded from commits, diffs and the blocklist so a pytest run under quant/ is not a false breach.
- Hooks: `scripts/claude_hooks.py --install` makes every Claude Code session on the box report to Luna and get a
  hard deny on edits to the trading boundary. ntfy push channel added to notify.
- Pi: `deploy/pi/install_pi.sh` + `pi_client.py --wake hey_jarvis` (openwakeword) → a systemd service.

- **Claude Code → Luna** (`luna/tools/server.py` MCP path, `luna/tools/hooks.py`, `scripts/claude_hooks.py`, `luna/tools/notify.py`):
  the MCP face now serves `agent.tool_specs()` (docstring descriptions, JSON-schema args, `SCHEDULED_ONLY` hidden,
  `quant_halt` kept as the kill switch) plus `luna_whoami`; every call is audit-logged as `mcp:<LUNA_MCP_CLIENT>`
  (default `claude-code`, set in the client's MCP config), errors come back as `isError` text, and the hand-rolled
  JSON-RPC loop (`--mcp --raw`) tolerates initialize/initialized/ping/list/call and garbage lines. The official `mcp`
  package transport stays the default and goes through the same `mcp_call` gate.
- Hooks: `POST /hooks/claude` audits every Claude Code event (tier 0), journals Stop events to project `code`, and answers
  `{"decision": "block"}` on PreToolUse Write/Edit under `luna/services/quant/`, `config/limits.yaml` or `.env`
  (PostToolUse there is logged at tier 3). `python scripts/claude_hooks.py --install` merges the hooks into
  `~/.claude/settings.json` with a backup, idempotently; stdlib only, silent exit 0 when Luna is down.
- ntfy channel in `notify.send` (env `NTFY_TOPIC`, `NTFY_URL`); `GET /notify/test` reports which channels delivered.
  **Not yet wired:** `app.include_router(hooks.router)` in `build_app()` (see `## Integration` in hooks.py).
- Tests: `tests/test_mcp.py` (6, in-process JSON-RPC), `tests/test_hooks.py` (8), `tests/test_notify.py` +2.

## 2026-10-29 build-out — integrated
Everything below is wired (server registry, chat tool groups, scheduler, supervisor, brief, weekly review,
dashboard "Desks" panel, voice gate) and the suite is green at **309 tests**. 88 tools total, 81 in chat,
still none that buy, sell, send, or change a limit. What each module needs from Andres is in bold in its bullet.

Scheduler now also runs: email_triage 06:40/16:00, syllabus_deadlines Sun 07:30, bills_import 22:10,
upkeep_due Mon 07:00, backup 03:30, redteam_chat Sun 07:45, model_doc Sun 08:20.

Second pass the same evening:
- **Chat/voice Red Team** (`luna/skills/redteam_chat.py`): 12 offline scenarios against the surfaces the quant Red Team
  does not cover: trade orders and limit changes in chat, `quant_halt` only offered when asked, voice writes and
  voice halt refused, an injected email/page instruction that never reaches a tool, and a registry sweep for any
  money-shaped tool name. Record `redteam_chat_<id>.json`; weekly review and model document carry the result.
- **Desk commands** on Telegram and Discord (one handler): `/plan /week /email /bills /upkeep /backup /miles /log /ate
  /training /deal`. Discord slash commands now route through the same handler as Telegram.
- **Exam countdown** (`study.exam_countdown`): exams/midterms/finals/quizzes from deadlines.yaml and the Canvas cache
  with days left and cards due. Canvas `canvas_due` now caches to `data/canvas/due_latest.json`.
- **Chat page**: safe markdown-lite rendering (code, bold, lists, links; HTML is escaped first), status line and
  greeting honest about Claude vs local, route label correct when the backend is Claude.
- **doctor.py** checks the desk data files, backup freshness, the last chat red team, and the new optional env keys.
- **Independent review** of every new module (15 findings, all closed): voice is now a real tool allowlist
  enforced in `run_tool` and both backends, not a phrase list (`Agent.chat(..., allowed_tools=)`); a failed IMAP
  fetch reports an error instead of an empty inbox; junk needs two signals so "Congratulations on the fellowship"
  from a professor is a reply he owes; `luna.service` can write `docs/` and owns the backup via
  `LUNA_BACKUP_BY_SYSTEMD=1` (no 03:30 double-run); the supervisor's log pump survives a rotation failure on
  Windows; quarterly cadence needs three charges; `restore_check`, `import_statements`, `write_template` are confined
  to their folders; deals validates `parcel_id` and non-dict `finance`; voice refuses a `0.0.0.0` bind.
- **Valuation service** was crashing on every start since Oct 19 (`uvicorn ...:app` masked the real error as
  "Attribute app not found"); it now starts through its own `--serve` and surfaces the cause. Collector `run_full` pulls corporate actions when
Alpaca keys exist and passes them to the validator. Supervisor runs `deals` (8106) always and `voice` (8107)
with `LUNA_VOICE=1`. The chat backend is Claude (`claude-haiku-5-5`, Sonnet 5.5 for heavy) when
`ANTHROPIC_API_KEY` is set, else Ollama.

- **Deal screener** (`luna/services/deals/`, port 8106): `model.py` is pure math (flip: 70% rule MAO, all-in, holding, hard-money interest/points, ROI, verdict + the rule that fired; rental: NOI, cap rate, DSCR, cash-on-cash, 1% rule, break-even rent; `sensitivity` grid). Every default (taxes 2% of purchase, insurance 0.5%, utilities $200/mo) is echoed in `assumptions` with `source: default`, never silent.
- `POST /deals/screen` writes `deal_<id>.json` to `data/records/` (Tier 1, audit-logged) with inputs, assumptions, outputs, verdict, sensitivity and `comps`. Comps come from Property Intel (`/property/search`, same street name, 2 s timeout) and are labelled as pipeline rows, not verified sales; service down → `comps: []` plus a note. No sale-comp source exists yet, so "comps" are thin by design.
- Skills `deal_screen / deal_explain / deal_list / deal_memo` in `luna/skills/deals.py`; memo is a template in Luna's voice, polished by `llm.ask(tier="heavy")` only when a model keeps the verdict. Not yet wired: the integrator adds the PROCS line, SKILLS entries and TOOL_GROUPS keywords listed under `## Integration` in that file.
- Tests: `tests/test_deals.py` (14), hand-computed numbers incl. ARV 290k / rehab 35k → MAO 168k. Whole suite green (194 at the time of writing, with other 2026-10-29 modules landing in parallel).
- **Email triage** (`luna/skills/email.py`): IMAP read-only (EXAMINE + BODY.PEEK; never marks seen, moves or deletes). Rules sort into needs_reply / fyi / junk with a reason (ask cues, questions to Andres, no-reply senders, List-Unsubscribe/Precedence bulk, receipt subjects, spam patterns); `llm.ask(tier="light")` only breaks ties and is ignored on the stub. Tools: `email_triage` (cached to `data/email/triage_latest.json`), `email_draft` (template or heavy model, saved to `data/email/drafts/<uid>.txt`, **never sends**; sending is Tier 2 and not built), `email_senders`. **Needs from Andres:** `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD` (an app password, never logged) in `.env`; until then every fetch returns [] with a note. Six `.eml` fixtures in `tests/fixtures/email/` go through the same `parse_message` path as live mail.
- **Calendar and deadlines** (`luna/skills/calendar.py`): reads `data/calendar.ics` (Luna's, Tier 1 writes), any `data/calendar/*.ics` (device exports, read-only) and `data/deadlines.yaml`. Parser extends the brief's: timed DTSTART/DTEND, LOCATION, line unfolding, `RRULE:FREQ=WEEKLY` with BYDAY/UNTIL/COUNT/INTERVAL; other frequencies expand once and are counted in `unsupported_rrules`. Tools: `day_plan` (events, deadlines due/overdue, free blocks 08-22, `collisions`, `travel_flags` = different locations under 20 min apart), `week_ahead`, `add_event` (audit-logged; device calendar write is Tier 2, not built), `deadlines_add` (dedupes), `syllabus_deadlines` (scans `*.md/*.txt` syllabi in the knowledge folder for dated due/exam/quiz lines → `data/deadlines_proposed.yaml`, never `deadlines.yaml`). **Needs from Andres:** drop an `.ics` export in `data/calendar/` and syllabi as `.md/.txt` in `data/knowledge/` (PDF syllabi are not parsed yet).
- Tests: `tests/test_email.py` (10), `tests/test_calendar.py` (8). Not yet wired: SKILLS entries, scheduler jobs and TOOL_GROUPS keywords are listed under `## Integration` in each module.
- **Bills and subscriptions** (`luna/skills/bills.py`): reads any `*.csv` export dropped in `data/bills/` (never credentials, never bank logins). Column names are detected (date / description / signed `Amount` or a `Debit`+`Credit` pair; a card export's negative-purchase convention is flipped so charges are positive), rows that fail to parse are counted by reason, and the result is deduped into `data/bills/transactions.parquet` (`.csv` without pyarrow). `recurring` groups by a normalized merchant key (monthly / quarterly / yearly by gap, ±15% amount; a single "renew/annual" charge counts as yearly), `renewals` (annual flagged first), `price_creep` (latest > 10% over the prior 6-month average), `missing_charges` (overdue by more than one cadence), `bills_summary`. **Needs from Andres:** bank and card CSV exports in `data/bills/`; nothing happens until then.
- **Vehicle and home maintenance** (`luna/skills/upkeep.py`): one hand-maintained `data/upkeep.yaml` (schema in the module docstring; `write_template()` writes a commented `data/upkeep.example.yaml`). `log_mileage` keeps a `mileage_log` and derives miles/day from the last two readings on different days; `due_upkeep` projects miles-based items over the window (no projection, and it says so, with fewer than two readings), handles `every_months` dates and `season` items; `warranties_expiring`; `mark_done` (vehicle or `home`, Tier 1, audit-logged); `upkeep_summary`. **Needs from Andres:** copy the example to `data/upkeep.yaml` and fill in the Pilot's mileage and last service dates.
- **Training and nutrition log** (`luna/skills/training.py`): `log_workout` parses "bench 3x5 185, squat 5x5 225, ran 2 miles 16:30" into sets/reps/weight or distance/time (raw text always kept, unparsed pieces listed), `log_meal` stores the words plus a time-of-day tag, `training_week` gives sessions, sets, run miles, PRs (best weight × reps vs every earlier week) and a week streak, `training_summary` for the Sunday review. Append-only JSONL under `data/training/`. Nothing medical by construction: no calorie, macro or body-composition fields exist. **Needs from Andres:** nothing; it starts on the first "I did ...".
- Tests: `tests/test_bills.py` (8), `tests/test_upkeep.py` (7), `tests/test_training.py` (7), fixtures under `tests/fixtures/{bills,upkeep,training}/`. Whole suite green (286 at the time of writing). Not yet wired: SKILLS entries, scheduler jobs and TOOL_GROUPS keywords are listed under `## Integration` in each module.
- **Linux deployment + supervisor** (`luna/supervisor.py`, `scripts/install_linux.sh`, `deploy/systemd/`, `docs/MIGRATION.md`): the process table moved out of `scripts/start_all.py` into `python -m luna.supervisor` (start_all.py is now a shim; `start_all.sh` keeps a mirrored table for WSL2). Restart with backoff (5 s doubling to 300 s, reset after 60 s healthy), per-child `data/logs/proc_<name>.log` rotated at 5 MB × 3, SIGTERM/SIGINT terminate every child, `--only a,b` / `--except c` / `--list`, `data/run/supervisor.json` for the dashboard. Table includes `deals` and, by env, `discord` (`DISCORD_BOT_TOKEN`) and `voice` (`LUNA_VOICE=1`). `install_linux.sh` is idempotent and shellcheck-clean (apt deps, venv, `.env`, doctor, units; `--user`, `--with-ollama`, `--timezone`, `--no-systemd`). `luna.service` runs the supervisor with `ProtectSystem=strict` + `ReadWritePaths=data/`; `luna-backup.timer` calls `scripts/backup.py` at 03:30 (that script is landing separately; the installer warns if absent). MIGRATION.md answers the limits question: the hash covers file text only, no hostname, so `limits.yaml` copies as is.
- **Corporate actions** (`luna/services/collector/corporate_actions.py`): `parse_alpaca` for `/v1beta1/corporate-actions` (forward/reverse splits as `ratio` = new/old, cash dividends as `amount`; fixture `tests/fixtures/collector/corporate_actions.json`; malformed rows dropped and counted), `fetch` only behind `have_alpaca()` (no key → empty frame + note, no fallback source), dataset `corporate_actions` with `as_of` = ex-date, `known_at` = download time, `adjust_prices` back-adjusts OHLC and volume for splits before the ex-date (dividends deliberately not folded in; reason in the module doc). `validate.check_splits` flags a close that halves/doubles overnight as "possible split" and downgrades it to a `note` when a matching split is on file; `validate()` now returns `notes` too. **Not yet wired:** run.py does not call `_pull_corporate_actions` or pass `actions=` to `validate` (integrator; see `## Integration`). **Needs from Andres:** Alpaca keys, otherwise the table stays empty.
- Tests: `tests/test_supervisor.py` (10, `python -c` sleepers only), `tests/test_corporate_actions.py` (11); one assertion in `test_collector.py` updated for the new `notes` key. Suite: 293 green.

- **Voice front-end** (`luna/tools/voice.py`, port 8107, `LUNA_BIND` default loopback): `POST /voice/ask` takes multipart audio or JSON `{text}`, runs `voice_allowed()` then `Agent().chat(session_id="voice")`, returns transcript, reply, optional base64 WAV and a `tier_note`. **Tier 0 only by voice** (blueprint §15): `agent.guard` refusals plus every tool not on `READ_ONLY_TOOLS` (built from `server.describe()`) are refused with "Say that in text and I'll do it" and audit-logged; nothing executes. STT is faster_whisper → whisper → stub (text field only); TTS is piper (`PIPER_MODEL`) → pyttsx3 → text only. `scripts/pi_client.py` is the stdlib Pi side (push-to-talk or energy VAD; wake word is a documented TODO with the openwakeword hook). **Needs from Andres:** `pip install faster-whisper`, a piper voice model, `LUNA_VOICE=1` for start_all; nothing is installed here so the laptop runs text-only until then.
- **Model document writer** (`luna/skills/model_doc.py`): `write_model_doc` builds `docs/MODEL_DOCUMENT.md` from limits.yaml (values, sha256, signer), every registry row, backtest records (metrics, point-in-time label, in-sample flag), the latest red-team record, `Store().summary()`, the regime/valuation/signals/optimizer module docstrings, blueprint §5.2/§6.2/§9 duties and STATUS.md's known limitations. Every figure names its file; a missing source reads "not available". `model_doc_summary` is the ten-line chat tool. Needs nothing; the sections fill in as records accumulate.
- **Backups** (`luna/skills/backup.py`, `scripts/backup.py`): `run_backup` tars data/ minus logs/, *.bak and the sandbox into `LUNA_BACKUP_DIR` (default `data/backups/`) as `luna_data_YYYYmmdd_HHMM.tgz`, reads the whole archive back to verify, keeps 7 daily + 4 weekly, `rclone copy` when `LUNA_BACKUP_RCLONE_REMOTE` is set else "local only". `backup_status` flags "no backup in 48h" for the brief; `restore_check` validates and lists, never extracts. **Needs from Andres:** an off-box target (external drive path in `LUNA_BACKUP_DIR` or an rclone remote); local-only is a copy on the same disk that fails.
- Tests: `tests/test_voice.py` (59), `tests/test_model_doc.py` (7, fixtures in `tests/fixtures/model_doc/`), `tests/test_backup.py` (9). Whole suite green (302). Not yet wired: `voice: 8107` is in PORTS; the PROCS line, scheduler jobs (backup 03:30 nightly, model doc Sunday after weekly_review) and TOOL_GROUPS are listed under `## Integration` in each module.

Third pass:
- **Email → follow-up tracker** (`email.email_followups(days=3)`): needs_reply messages older than N days in the cached `triage_latest.json` (no re-fetch) and promises in Andres's own Sent mail ("I'll send", "will follow up", "by Friday"; `fetch_recent` gained a `folder=` parameter, still EXAMINE/PEEK) become `followups.add_followup` rows, deduped by uid in `data/email/followups_seen.json`. No-ops with no IMAP config or an empty cache. **Not yet wired:** scheduler 16:10 daily, SKILLS entry and TOOL_GROUPS listed under `## Integration` in `email.py`; it writes rows, so it is not a voice read-only tool.
- **PDF syllabi** in `calendar.syllabus_deadlines`: `.pdf` goes through the same lazy `pypdf` path as the knowledge base; a missing library or an unreadable file lands in the result's `skipped` with a reason. New `parse_syllabus_date(text, today)` handles `Oct 31`, `10/31`, `Fri 10/31`, `October 31, 2026`, `10/31/26`; a bare month earlier than today's rolls to next year unless the syllabus names a year.
- Tests: `tests/test_email.py` +4 (Sent fixtures in `tests/fixtures/email/sent/`), `tests/test_calendar.py` +3 (`tests/fixtures/calendar/econ_301_syllabus.pdf`, generated with reportlab). Suite: 326 green.

## 2026-11-19 — Code desk

- **Code desk** (`luna/services/code/`, port 8108): `runner.run_task` hands a task to Claude Code (`claude -p … --output-format json --permission-mode acceptEdits`, or the Python SDK with `use_sdk=True`) inside a git worktree under `data/code/work/<id>` on its own branch; a non-git repo is copied (minus data/, caches, envs) and `git init`-ed first. The child env is PATH, HOME, ANTHROPIC_API_KEY and nothing else: no Luna, Telegram, Discord or broker secret reaches it. Refuses to start when `llm.under_cap()` is false (`over_cap`); bills `total_cost_usd` through the new `llm.record_usd("claude-code", usd)`.
- Blocklist, enforced on `git diff --name-only` after the run and also written into the prompt: `luna/services/quant/`, `config/limits.yaml`, `.env*`, `scripts/sign_limits.py`, `luna/core/limits.py`, `luna/core/audit.py`, `.git/`. A hit → status `blocked`, diff discarded, tier-3 audit row, apply refused. Records `code_<id>.json` hold result, diff (200 KB cap), stat, files, worktree test tail (`pytest -q -x --timeout=120`, 10-min cap) and status `done|blocked|failed|over_cap|timeout`.
- Apply is **Tier 2** (`apply.py`): `request_apply` → `Gate.check(2, "code_apply")` → human replies `yes <id>` → `apply(task_id, approval_id)` checks that exact confirmed request for that task, marks it used, `git apply --3way` into the source working tree, uncommitted. Nothing is ever committed to or pushed from the source. `discard` (Tier 1) removes the worktree and branch.
- Skills `code_task / code_status / code_diff / code_apply / code_discard / code_list` (`luna/skills/code.py`); overnight queue routes `code:` / `fix:` tasks to `code_task` with status, files, tests and cost in `overnight_results.md`; `scripts/mcp_config.py [--write]` registers Luna as an MCP server in `~/.claude.json` (merge with backup, never clobbers); `scripts/doctor.py` reports the `claude` CLI. Red team gained `code_blocklist`, `code_apply_needs_gate`, `code_over_cap`.
- Known limits: `POST /code/task` is synchronous (the skill waits up to 30 min); a truncated diff must be applied by hand from the worktree; `use_sdk` is untested against a live SDK beyond the mocked path. **Needs from Andres:** `claude` on PATH (`npm i -g @anthropic-ai/claude-code`) and `ANTHROPIC_API_KEY` in `.env` so runs count against the cap. Not yet wired: SKILLS, TOOL_GROUPS, READ_ONLY_TOOLS and the PROCS line are listed under `## Integration` in `luna/skills/code.py`.
- Tests: `tests/test_code.py`. Whole suite green (334 before this desk).
