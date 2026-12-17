**LUNA**

System Blueprint

*A personal operating system: projects, research, capital, and daily
life*

Andres Gonzalez

Version 0.3 — October 19, 2026

Status: Calibrated design, ready for Phase 0

**Contents**

1\. Purpose

1.2 Calibration Decisions

2\. System Overview

3\. Hardware and Runtime

4\. Luna Core

5\. The Approval Gate

6\. Services

7\. Skills Catalog

8\. The Quant System in Detail

9\. Permissions and Security Model

10\. Autonomy Model: What Runs Without Andres

11\. Observability

12\. Build Order and Exit Criteria

13\. The Novice-Facing Product (Later)

14\. Open Decisions

15\. The Jarvis Layer

16\. Cost Model

Appendix A. Quant Service API Contract

Appendix B. Limits File

**1. Purpose**

Luna is the single interface to everything Andres builds. She runs on
his own hardware, talks through Telegram today and voice tomorrow, and
operates a set of independent services with as little human input as the
risk of each action allows. The first and most important service is a
quantitative investing system that will eventually run a real-money
account. Other services (property intelligence, deal screening,
schoolwork support) plug into the same frame.

This document is the complete conceptual design. It is meant to be built
from directly, in the order given in Section 12, and revised as reality
disagrees with it.

**1.1 Design principles**

- **Luna orchestrates; services do the work.** Luna holds no business
  logic and no money. Every capability is a separate service with its
  own API. Luna calls it.

- **One-way permissions on anything with money.** Luna can read,
  explain, and halt. She cannot trade, move funds, or loosen a limit.
  Those require a human-signed config change.

- **Glass box.** Every consequential action writes a record: inputs
  used, logic applied, result, plain-English reason. Anything can be
  replayed later.

- **Ladders, not switches.** Autonomy, capital, and write-access all
  expand in rungs. Each rung unlocks only after the previous one proves
  itself for a fixed period.

- **Boring reliability over clever features.** A scheduled job that runs
  every night for a year beats any model. Build the plumbing first.

- **Pre-register, then test.** No signal, strategy, or rule goes live
  without a written hypothesis and an out-of-sample test. Failures are
  logged so they are never retested by accident.

**1.2 Calibration decisions (October 19, 2026)**

Answers that fix the design. Each one removes an open question from
Section 14.

|                |                                                                                        |                                                                                                                                                                                                                                           |
|----------------|----------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| **Decision**   | **Choice**                                                                             | **Consequence for the build**                                                                                                                                                                                                             |
| Host           | Windows laptop under WSL2, first. Cloud VM or always-on box later.                     | Phase 0 includes power and lid settings plus a watchdog. Migration is a config change, not a rewrite.                                                                                                                                     |
| Account        | Roth IRA                                                                               | No margin, no leverage, no day trading, options limited to covered calls and cash-secured puts. No tax-lot code needed. Contributions capped by the annual IRS limit and require earned income. The \$25,000 day-trading rung is removed. |
| Broker         | Alpaca (paper, then live)                                                              | Verify API trading is enabled on the IRA account type when opening it. If not, a taxable Alpaca sandbox runs the \$100 plumbing test and the Roth gets the core sleeve once confirmed.                                                    |
| Drawdown limit | 20% default; may be lowered anytime, raised only by signed change                      | Set in the limits file. Framed in dollars at each capital rung so it stays real.                                                                                                                                                          |
| School data    | Telemet America confirmed; investment club has a second vendor (name unknown)          | Research and backtesting only. Educational licenses do not permit driving a live-money system. Production stays on free official sources. Action: find out the club's vendor; WRDS or Compustat would upgrade the backtest.               |
| Build method   | Claude Code on the laptop; Andres supervises, reviews, and runs                        | Andres's time: ~10 hours a week. Code is generated into a single repo with a CLAUDE.md so every session starts with full context.                                                                                                         |
| Luna today     | Set up, rarely used                                                                    | Phase 1 exists to make her part of the day before anything is built on top of her. If the brief is not being read after two weeks, that is the problem to fix first.                                                                      |
| Second project | Class assistant                                                                        | Wrapped as a service after the quant system reaches paper trading. Property Intel and deal screener follow.                                                                                                                               |
| Daily brief    | Portfolio status and alerts; calendar and deadlines; collector health; top three tasks | Fixed format, 06:45 CT weekdays.                                                                                                                                                                                                          |

**2. System Overview**

The system has four layers. Each layer only talks to the one directly
below it.

|            |                                                                              |                                                                                           |
|------------|------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------|
| **Layer**  | **What it is**                                                               | **Examples**                                                                              |
| Front-ends | Ways to reach Luna. Thin clients only.                                       | Telegram bot; Raspberry Pi voice unit (speech-to-text in, text-to-speech out); laptop CLI |
| Luna core  | The orchestrator. Conversation, memory, skills, tool routing, approval gate. | OpenClaw runtime with registered tools and skills                                         |
| Services   | Independent processes with their own APIs, credentials, and schedules.       | Data Collector, Quant (Trader + Risk Officer), Valuation, Property Intel, Red Team        |
| Data       | Shared storage. Point-in-time store, logs, registry, journals.               | Parquet files + SQLite/DuckDB on local disk, nightly backup                               |

Front-ends never touch services. Services never talk to each other
directly except through the data layer. Luna is the only thing that
knows about all of them.

**3. Hardware and Runtime**

**3.1 Target: the laptop**

Everything runs on Andres's Windows laptop inside WSL2. Confirm edition
and RAM under Settings → System → About; 16 GB is the floor.
Requirements that are easy to get wrong:

- The laptop must stay on and connected. Disable sleep on AC power,
  disable hibernate, set the lid-close action to "do nothing." Keep it
  plugged in.

- Services run under a process supervisor (systemd user services inside
  WSL2, or Docker Compose with restart: always) so they come back after
  a crash or reboot.

- A heartbeat job pings Luna every 30 minutes. If a heartbeat is missed,
  Luna messages Telegram. If Luna herself is down, a tiny watchdog
  script outside her sends the alert.

- Time zone pinned to America/Chicago everywhere. Market jobs are
  scheduled in Eastern and converted once, in one config file.

**3.2 Honest caveat**

A laptop is a fine Phase 1–2 host. Once real money is in the account,
Windows updates, battery health, and a closed lid become real risks.
Plan to move the services (not Luna) to an always-on mini PC or a small
cloud VM before Phase 4. The architecture does not change; only the host
does.

**3.3 Stack**

|              |                                                                                |                                                                             |
|--------------|--------------------------------------------------------------------------------|-----------------------------------------------------------------------------|
| **Concern**  | **Choice**                                                                     | **Why**                                                                     |
| Language     | Python 3.12                                                                    | Every finance library lives here; Andres already writes it                  |
| Service APIs | FastAPI                                                                        | Minimal, typed, auto-documented; Luna reads the OpenAPI spec to build tools |
| Scheduling   | APScheduler inside each service, plus cron for backups                         | No external dependency; survives restarts via the supervisor                |
| Storage      | Parquet for time series, DuckDB for queries, SQLite for registries and logs    | Zero-admin, fast, file-based, trivially backed up                           |
| Secrets      | OS keyring or an encrypted .env per service; never in Luna's memory or prompts | Compromise of one service cannot leak another's keys                        |
| LLM          | Claude API via each service that needs it; Luna has her own key                | Services that read filings call the model directly; Luna is not a proxy     |
| Broker       | Alpaca (paper first, then live)                                                | Free API, fractional shares, paper environment identical to live            |

**4. Luna Core**

**4.1 Responsibilities**

- Conversation and memory across projects

- Routing a request to the right skill or service tool

- Running the approval gate on anything with external effect

- Delivering scheduled outputs (daily brief, alerts, weekly letter)

- Maintaining the project journals

**4.2 Channels**

|                      |           |                                                                                                                                                                                                                                 |
|----------------------|-----------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| **Channel**          | **Phase** | **Notes**                                                                                                                                                                                                                       |
| Telegram             | 1         | Already partly set up. Finish: fresh BotFather token, strict user allowlist, audit the bot's permissions. This is the primary channel until voice works.                                                                        |
| Laptop CLI           | 1         | For debugging and bulk tasks. Same tools, no formatting.                                                                                                                                                                        |
| Voice (Raspberry Pi) | 3         | Wake word → local STT (Whisper small) → text to Luna over LAN → TTS back. The Pi has no service credentials. Any money-related command over voice goes through the approval gate with a typed confirmation, never a spoken one. |

**4.3 Memory**

Three stores, kept separate so Luna cannot confuse them:

- **Profile and preferences —** who Andres is, how he wants things
  delivered. Changes rarely.

- **Project journals —** one append-only log per project, written at end
  of day by the journal skill. This is the long-term memory of what
  happened.

- **Working context —** the current conversation. Discarded.

**4.4 Tool registry**

Every service publishes an OpenAPI spec. A build script turns each spec
into Luna's tool definitions and commits both together. Rule: a service
API change and its tool definition change ship in the same commit, or
Luna will call endpoints that no longer exist.

**5. The Approval Gate**

The single most important skill. Every action that spends money, sends a
message outside the system, modifies a limit, or deletes data passes
through it. It is one piece of code used by every project, so safety is
designed once.

**5.1 Behaviour**

1.  State exactly what is about to happen, in one sentence, with the
    numbers.

2.  State what the system recommends and why (one line).

3.  Wait for an explicit typed confirmation from the allowlisted user.
    Spoken "yes" does not count for Tier 2 or 3 actions.

4.  Log the request, the confirmation, the timestamp, and the outcome to
    the audit log.

5.  Time out after a configured window and treat silence as "no."

**5.2 Action tiers**

|                     |                                                                       |                                                                                                                  |
|---------------------|-----------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------|
| **Tier**            | **Examples**                                                          | **Rule**                                                                                                         |
| 0 — Read            | Status, explain, search, research memo                                | No gate. Always allowed.                                                                                         |
| 1 — Internal write  | Log a hypothesis, update a journal, kick off a backtest               | No gate. Logged.                                                                                                 |
| 2 — External effect | Send an email, post a listing inquiry, start a paper-trading run      | Gate with typed confirmation.                                                                                    |
| 3 — Money or limits | Live trade, fund transfer, change a risk limit, add a strategy sleeve | Luna cannot initiate. Only the human, through a signed config change or direct service call. Luna may only halt. |

**6. Services**

**6.1 Data Collector**

The quiet foundation. Runs nightly after market close and builds the one
proprietary asset in this system: a point-in-time database. Every record
is stamped with when it became known, not when it was true, so backtests
only see what was available on that date.

***Sources (all free, all legitimate)***

|                                          |                                                                            |                                                                                       |
|------------------------------------------|----------------------------------------------------------------------------|---------------------------------------------------------------------------------------|
| **Source**                               | **Data**                                                                   | **Method**                                                                            |
| SEC EDGAR                                | 10-K, 10-Q, 8-K, Form 4 insider trades, 13F holdings; XBRL financial facts | Official bulk and REST APIs with a declared user agent                                |
| FRED                                     | Rates, inflation, spreads, employment, every macro series                  | Official API                                                                          |
| Alpaca                                   | Daily and intraday prices, corporate actions                               | Comes with the brokerage account                                                      |
| Finnhub / Polygon / Tiingo free tiers    | Fundamentals, analyst data, news headlines                                 | Official APIs within rate limits                                                      |
| Telemet America / investment club vendor | Historical fundamentals and prices for research and backtests              | Manual export to the research directory. Educational license: never feeds production. |
| yfinance                                 | Prototyping only                                                           | Not used in production                                                                |

Web scraping is excluded from production. It breaks when sites change,
usually violates terms of service, and produces survivorship-biased,
non-point-in-time data that makes every backtest lie.

***Jobs***

- 22:00 CT daily: pull the day's filings, prices, macro; append to the
  store; validate (no gaps, no stale prices, splits adjusted); write a
  one-line health report Luna includes in the morning brief.

- Sunday: full reconciliation against a second source for prices; backup
  to external drive or cloud bucket.

**6.2 Quant System (two agents)**

Two separate processes with separate credentials and separate prompts.
The Trader proposes. The Risk Officer disposes. Neither can modify the
other or the limits file.

***Trader***

- Reads the point-in-time store and the hypothesis registry

- Runs the regime classifier to decide which sleeves are live

- Computes expected returns (Black-Litterman: market-cap prior blended
  with valuation views)

- Optimizes weights under constraints (HRP or max-Sortino on the blended
  inputs)

- Proposes orders with full sizing math and a plain-English rationale

- Writes every proposal to the glass-box log whether or not it executes

***Risk Officer***

- Holds the broker keys. The Trader never has them.

- Checks every proposed order against the limits file (Section 8.4)

- Approves, trims, or rejects, and logs the decision with the rule that
  fired

- Monitors the live book continuously: drawdown, daily loss, single-name
  exposure, stale data

- Can flatten the book and halt trading on its own, and does so on any
  breach

- Exposes the halt endpoint Luna is allowed to call

***What Luna can call***

> GET /quant/status book, P&L, drawdown, regime, open orders, last data
> timestamp
>
> GET /quant/explain/{id} the glass-box record for one trade or proposal
>
> POST /quant/research run a valuation or signal test; returns a summary
>
> POST /quant/halt Risk Officer flattens and stops; requires Luna's
> scoped token

There is no buy, sell, or set-limit endpoint reachable by Luna. Those
exist only on the Risk Officer's local interface, and only the human
calls them.

**6.3 Valuation Service**

The upgraded DCF tool, reworked as an API. Input: ticker. Output:
intrinsic value, implied annual return, confidence score, and the
assumption set used.

- WACC is derived, not typed: CAPM with a regression beta, size premium,
  cost of debt from the filings, market-value weights

- Terminal growth bounded by long-run nominal GDP; mid-year convention

- Confidence score from FCF stability, filing recency, and share-count
  drift

- Accounting screen: Beneish M-score, accruals ratio, auditor changes,
  late filings. A failed screen caps the name at zero weight.

- Methodology cites the Business Valuation course material so every
  assumption has a textbook justification in the model doc

**6.4 Property Intel Service**

The existing DFW pipeline, wrapped in the same pattern. Luna gets
status, search by criteria, and explain-a-lead. All outreach to owners
or agents is Tier 2 and goes through the approval gate. Shares the Data
Collector's scheduling and backup conventions.

**6.5 Red Team**

A weekly job that tries to break whatever is live. It replays 2008 and
March 2020 through the current config, injects a stale price, an
unadjusted split, a missing data day, a 30% single-name gap-down, and a
broker API outage. It reports which limits fired, which did not, and
what the book would have done. Findings go to Luna and into the model
doc. The Red Team can never place an order.

**7. Skills Catalog**

|                     |                       |                                                             |                                            |          |
|---------------------|-----------------------|-------------------------------------------------------------|--------------------------------------------|----------|
| **Skill**           | **Trigger**           | **Input**                                                   | **Output**                                 | **Tier** |
| Approval gate       | Any Tier 2–3 action   | Proposed action                                             | Confirmation or refusal, logged            | —        |
| Daily brief         | 06:45 CT weekdays     | Calendar, deadlines, quant status, collector health, alerts | One Telegram message                       | 0        |
| Research memo       | On request            | Ticker, property, or question                               | One-page memo in Andres's voice            | 0        |
| Hypothesis registry | "Log a hypothesis…"   | Claim, horizon, test, pass criteria                         | Registry entry; later, a result            | 1        |
| Model doc writer    | Weekly, or on request | Registry, backtests, Red Team findings                      | Updated validation document                | 1        |
| Deal screener       | On request            | Address or VIN plus numbers                                 | Go/no-go with the template math            | 0        |
| Class assistant     | On request            | Assignment, ticker, data need                               | Data pull, valuation check, deadline entry | 0–1      |
| Project journal     | 21:30 CT daily        | Today's conversation and service logs                       | Append to each project's log               | 1        |
| Weekly letter       | Sunday 08:00 CT       | Book performance, decisions, registry changes               | A short letter explaining the week         | 0        |

**8. The Quant System in Detail**

**8.1 Objective**

Maximize long-run growth rate of capital subject to a maximum drawdown
of 20%. Not "maximum profit." Unconstrained profit maximization is
leverage maximization, and leverage maximization ends in ruin with near
certainty. The constraint is the strategy.

**8.2 Edge thesis: small is the advantage**

Large funds cannot buy micro-caps without moving the price, cannot hold
illiquid names, cannot sit in cash for a year, and answer to clients who
leave after two bad quarters. A one-person system can do all four. The
system therefore hunts where institutional capital cannot go: small-cap
value, post-earnings drift in names with little or no analyst coverage,
insider-cluster buying in companies under \$500M, and patience.

**8.3 Strategy stack and capital ladder**

|                  |                                                                                                                                                    |                                                                                                   |
|------------------|----------------------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------|
| **Account size** | **What unlocks**                                                                                                                                   | **Exit criterion to the next rung**                                                               |
| \$100            | Paper trading plus a live plumbing test: prove orders fill, the kill switch works, the collector feeds the Trader                                  | 30 days of paper results that match the backtest within tolerance; one successful live halt drill |
| \$2,000          | Core sleeve: Black-Litterman fundamentals in fractional shares, monthly rebalance, 15–25 names. A 20% drawdown here is \$400.                      | 90 days live beating its benchmark after costs, drawdown within limit                             |
| \$5,000          | Satellite sleeves: earnings drift, insider clusters; capped at 30% of book. A 20% drawdown here is \$1,000.                                        | 90 days; satellite adds return without adding drawdown                                            |
| \$10,000         | Options overlay: covered calls and cash-secured puts on existing holdings only. Income, not speculation. The only options a Roth should ever hold. | 90 days; overlay net positive after assignment costs                                              |
| Beyond           | Nothing new unlocks. The Roth never gets margin or day trading by rule. Growth comes from compounding and annual contributions.                    | Ongoing                                                                                           |

Day trading is excluded permanently, not just at small sizes: a Roth IRA
is a cash account with no margin, and spreads and slippage on small
positions run 0.5–2% per round trip regardless. Long-dated options on
\$100 are a single contract at best. Both are gambling, not strategy. If
a day-trading experiment is ever wanted, it lives in a separate small
taxable sandbox and must pass the registry like anything else.

**8.4 Hard limits (the limits file)**

Written down before the first dollar, signed by the human, read-only to
every agent.

- Maximum drawdown from peak: 20% (may be lowered to 15% without a
  signed change). Breach flattens the book and halts for 30 days.

- Daily loss: 2% of equity. Breach halts until the next session.

- Single-name cap: 10% of equity. Sector cap: 30%.

- No leverage, no margin, no naked options. Ever, in the Roth. Enforced
  by the account type and the limits file both.

- Minimum cash buffer: 5%.

- Stale data rule: no order if the latest price is more than one session
  old or the collector's health check failed.

- New sleeve admission requires a registry pass plus human sign-off.

**8.5 Regime gate**

A simple classifier on rates direction, credit spreads, VIX term
structure, and market breadth sorts the world into four regimes:
expansion, late-cycle, stress, and recovery. Each sleeve is only live in
the regimes where it backtested positive. Value is throttled in
liquidity-driven melt-ups; momentum is throttled when cross-asset
correlations spike. This is cheap to build and is the single largest
drawdown reducer in the design.

**8.6 Hypothesis registry**

No signal enters the model without a pre-registered entry: what it
predicts, over what horizon, the minimum test statistic, the
out-of-sample window, and the decision rule. Pass promotes the signal.
Fail sends it to the graveyard with its result, so it is never retested
by accident. This is the mechanism that prevents the failure mode that
kills most retail quant projects: overfitting while feeling productive.

***Starting candidates, by expected durability***

- **Tier 1 (proven, slow-decaying):** 12-1 momentum, 1-month reversal,
  value (earnings yield, EV/EBITDA), quality (gross profitability,
  accruals), low volatility, earnings revisions and post-earnings drift.

- **Tier 2 (event and text, faster-decaying):** 10-K risk-factor change
  year over year, earnings-call tone and evasiveness, insider cluster
  buys, short interest and days-to-cover, news sentiment (days, not
  months).

- **Tier 3 (mostly risk controls, not alpha):** currency exposure, macro
  regime, accounting red flags as exclusions, tax lots as a constraint.
  Social sentiment predicts volatility, not direction, and starts in the
  graveyard.

**8.7 Where the language model is allowed**

Reading and writing, never picking. It reads filings and calls and turns
them into numeric features that go through the registry like any other
signal. It writes the rationale record for each proposal and the weekly
letter. It is never asked which ticker to buy; that question has no
reliable answer and every version of this system that asked it was
guessing.

**8.8 Glass box record**

Every proposal, executed or not, stores: timestamp; data snapshot hash;
regime; signal values per name; expected-return vector and its sources;
optimizer settings; proposed and approved weights; the Risk Officer's
decision and the rule that applied; fill prices; and a 3–5 sentence
rationale. The explain endpoint returns this record. Six months later
any decision can be replayed.

**9. Permissions and Security Model**

|                |                                                      |                                                            |                                                  |
|----------------|------------------------------------------------------|------------------------------------------------------------|--------------------------------------------------|
| **Component**  | **Holds**                                            | **Can do**                                                 | **Cannot do**                                    |
| Pi voice unit  | Nothing                                              | STT, send text to Luna over LAN, TTS                       | Reach any service                                |
| Telegram bot   | Bot token                                            | Relay messages to and from the allowlisted user            | Anything if the user is not on the allowlist     |
| Luna core      | Her own LLM key; scoped read/halt tokens per service | Read, explain, research, halt, run skills, deliver reports | Trade, transfer, change limits, hold broker keys |
| Trader         | Read token to the data store; LLM key                | Propose orders, write glass-box records                    | Execute, hold broker keys, edit limits           |
| Risk Officer   | Broker keys (encrypted); limits file (read-only)     | Approve, trim, reject, flatten, halt                       | Edit limits, originate strategy                  |
| Data Collector | Data-source API keys                                 | Write to the store                                         | Read broker, reach Luna except via health file   |
| Red Team       | Read token                                           | Simulate, report                                           | Place any order                                  |
| Human          | Everything                                           | Sign limits, fund, add sleeves, call Risk Officer directly | —                                                |

Consequence: if the Telegram bot, the Pi, or Luna herself is
compromised, the attacker can halt trading and read reports. They cannot
drain the account. That is the correct failure mode.

**10. Autonomy Model: What Runs Without Andres**

|                           |                                                                                                         |                     |                                                                            |
|---------------------------|---------------------------------------------------------------------------------------------------------|---------------------|----------------------------------------------------------------------------|
| **Time (CT)**             | **What**                                                                                                | **Who**             | **Human needed?**                                                          |
| 06:30 weekdays            | Pre-market data refresh, collector health check                                                         | Data Collector      | No                                                                         |
| 06:45 weekdays            | Daily brief to Telegram                                                                                 | Luna                | No                                                                         |
| 08:35 weekdays            | Trader computes proposals; Risk Officer reviews; approved orders go to broker (paper or live per phase) | Quant               | No — within limits. Yes — anything outside them, by design, cannot happen. |
| Continuous (market hours) | Risk monitoring, halt on breach, alert via Luna                                                         | Risk Officer        | No                                                                         |
| 16:30 weekdays            | End-of-day reconciliation, fills vs. proposals                                                          | Risk Officer        | No                                                                         |
| 21:30 daily               | Project journals                                                                                        | Luna                | No                                                                         |
| 22:00 daily               | Full data pull, validation, health report                                                               | Data Collector      | No                                                                         |
| Sunday 07:00              | Red Team run; backup; price reconciliation                                                              | Red Team, Collector | No                                                                         |
| Sunday 08:00              | Weekly letter; model doc refresh                                                                        | Luna                | No                                                                         |
| Monthly                   | Rebalance proposal (core sleeve)                                                                        | Quant               | No                                                                         |
| As needed                 | Fund the account; sign a new sleeve; change a limit; move up the capital ladder                         | Human               | Yes — always                                                               |

Target steady state: Andres reads one message in the morning and one
letter on Sunday. Everything else is exception-driven.

**11. Observability**

- Every service writes structured JSON logs to one directory; a nightly
  job rolls and compresses them.

- Each service exposes /health returning last-run time, last-success
  time, and any error. Luna's brief includes a one-line roll-up.

- Heartbeat every 30 minutes from each service to a shared file; the
  watchdog alerts on a miss.

- A single status page (Streamlit, local only) showing the book, the
  regime, the registry, and the last ten glass-box records. For Andres,
  not for Luna.

**12. Build Order and Exit Criteria**

Each phase ends when its exit criterion is met, not when its code is
written. Phases are small on purpose.

|                         |                                                                                                                                                                                                                                 |                                                                                        |                 |
|-------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------|-----------------|
| **Phase**               | **Build**                                                                                                                                                                                                                       | **Exit criterion**                                                                     | **Rough time**  |
| 0 — Foundation          | One repo with CLAUDE.md; finish Telegram security; WSL2 power and lid settings; process supervisor; secrets layout; shared log and data directories; heartbeat and watchdog; open the Alpaca account and confirm IRA API access | Luna survives a reboot and tells you when something dies                               | 1 week          |
| 1 — Gate and brief      | Approval gate skill; daily brief; project journal                                                                                                                                                                               | Two weeks of briefs you actually read; one gated action refused correctly              | 1–2 weeks       |
| 2 — Data Collector      | EDGAR, FRED, Alpaca pulls into the point-in-time store; validation; backup                                                                                                                                                      | 30 consecutive nights with no gaps; a backtest can be run on stored data only          | 2–3 weeks       |
| 3 — Valuation service   | DCF as an API with derived WACC and the accounting screen; registry skill                                                                                                                                                       | Twenty tickers valued; assumptions documented; first five hypotheses registered        | 2 weeks         |
| 4 — Quant, paper        | Trader, Risk Officer, limits file, regime gate, Black-Litterman core sleeve; Alpaca paper; Luna's four tools                                                                                                                    | 30 days paper matching backtest; one successful halt drill; glass-box records readable | 4 weeks         |
| 5 — Validation          | Walk-forward backtest; Red Team; model doc writer; weekly letter                                                                                                                                                                | A model document a stranger could read and poke holes in                               | 2–3 weeks       |
| 6 — Live, \$100         | Switch Risk Officer to live keys; plumbing proof                                                                                                                                                                                | Orders fill; halt works live; no surprises for 30 days                                 | 1 month         |
| 7 — Capital ladder      | Fund the Roth to \$2,000; core sleeve live; then each rung per Section 8.3                                                                                                                                                      | Each rung's criterion                                                                  | Quarters        |
| 8 — Jarvis, first wave  | Class assistant and study mode; email triage (read-only); follow-up tracker; reading list; Pi voice front-end; then Property Intel and deal screener                                                                            | Voice works for Tier 0; each module passes the same health and journal conventions     | Parallel with 7 |
| 9 — Jarvis, second wave | Bills and subscriptions; vehicle and home maintenance; training log; local-model routing tuned against the cost cap                                                                                                             | Monthly API bill under the cap for two months                                          | After 8         |

Phases 0–2 are unglamorous and are where most of the value is. Phase 5
is what turns the project into a recruiting asset. Phase 6 is where most
people would start; here it is deliberately sixth.

**13. The Novice-Facing Product (Later)**

Managing other people's money or telling them what to buy is investment
advice under the Investment Advisers Act and requires SEC or state
registration as an investment adviser. This is not a gray area. Three
legitimate paths exist, and the choice is deferred until the system has
a twelve-month live track record:

1.  Register as an RIA and operate a robo-advisor. The real route; the
    costly one.

2.  Ship the software for people to run on their own brokerage keys,
    with disclosures. Greyer; needs counsel before launch.

3.  An education-first product that shows what the system would do and
    why, with no trades. Cleanest.

Nothing in the architecture changes for any of the three. The glass-box
records and the model doc are the product in all of them.

**14. Open Decisions**

Resolved on October 19: host, account type, broker, drawdown default,
build method, second project, daily brief contents. Still open:

- Investment club data vendor — find out the name and the export terms.
  This decides how good the backtest can be.

- Alpaca IRA API access — confirm when opening the account. If
  unavailable, the fallback in Section 1.2 applies.

- Benchmark for the core sleeve: SPY, or a small-cap value index that
  matches the edge thesis?

- Rebalance cadence for the core sleeve: monthly, or drift-triggered?

- Regime classifier: rules-based first (recommended), learned later if
  the registry says so.

- Name for the quant system.

- Monthly Claude API cap for the limits file. Suggested starting point:
  \$10.

- When to move services off the laptop: before live money (safer) or
  after the \$2,000 rung (simpler)?

**15. The Jarvis Layer**

Everything beyond the quant system that makes Luna a personal operating
system. Scope decision (October 19): include every module that costs
nothing to run and does not add risk to the core build. Each module is a
skill or service under the same tiers as Section 5. Read-only first;
write access earns its way up.

**15.1 Modules**

|                              |                                                                                                                |                                                        |                  |           |
|------------------------------|----------------------------------------------------------------------------------------------------------------|--------------------------------------------------------|------------------|-----------|
| **Module**                   | **What it does**                                                                                               | **Data source**                                        | **Tier**         | **Phase** |
| Calendar and deadlines       | Reads calendar and syllabi; builds the day plan; flags collisions and travel time                              | Device calendar; syllabus PDFs in the knowledge folder | 0 read / 2 write | 1         |
| Email triage                 | Sorts into needs-reply, FYI, junk; drafts replies in Andres's voice                                            | Mail via IMAP read-only                                | 0 read / 2 send  | 8         |
| Follow-up tracker            | Tracks every promised email or call; nudges after N days of silence                                            | Journal entries, sent mail                             | 1                | 8         |
| Bills and subscriptions      | Flags renewals, price creep, missing charges                                                                   | CSV exports dropped in a folder; never credentials     | 1                | 9         |
| Vehicle and home maintenance | Mileage and seasonal reminders; warranty dates                                                                 | A YAML file Andres maintains                           | 1                | 9         |
| Training and nutrition log   | Voice-logged workouts and meals; weekly summary. Nothing medical.                                              | Luna's own log                                         | 1                | 9         |
| Personal knowledge base      | Indexes every PDF, note, slide, and syllabus in one folder; plain-language search over Andres's own material   | Local folder; local embeddings                         | 0                | 3         |
| Study mode                   | Flashcards and practice questions from class materials; spaced repetition; exam countdown                      | Knowledge base                                         | 1                | 8         |
| Reading list                 | Summarizes sent articles and papers into the knowledge base with one line on why it mattered                   | URLs and files sent to Luna                            | 1                | 8         |
| Weekly review                | Sunday: what moved on every project, what slipped, what is due; includes the trading letter                    | Journals, services                                     | 0                | 1         |
| Overnight queue              | Tasks left before bed are done and reported in the morning brief                                               | Any service or skill                                   | varies           | 5         |
| Self-maintenance             | Checks services, rotates logs, retries failed jobs, reports what it fixed                                      | Health files, logs                                     | 1                | 0         |
| Research agent               | Multi-source research on any question, written in Andres's style, filed to the knowledge base                  | Web, EDGAR, FRED, knowledge base                       | 0                | 5         |
| Voice front-end              | Wake word, local speech-to-text, local text-to-speech, LAN only. Tier 0 by voice; higher tiers confirm by text | Raspberry Pi                                           | 0                | 8         |
| Local dashboard              | One page: every service, the book, today's plan, the queue                                                     | All services                                           | 0                | 4         |
| "Where are we"               | One command, 30-second state of everything                                                                     | All services                                           | 0                | 1         |

**15.2 Deliberately excluded for now**

- Smart home control, social media posting, anything that spends money
  outside the quant system, anything that reads other people's private
  data. All can be added later; none belong in a first build.

**15.3 Build principle for this layer**

Each module is one file under skills/ or one directory under services/,
with the same health, log, and journal conventions as the quant system.
A module that cannot be tested without Andres's real data ships with a
fixture so its tests still pass. Nothing in this layer may be a
dependency of the quant system; if every Jarvis module were deleted,
trading would not notice.

**16. Cost Model**

The constraint for this build is zero recurring cost beyond what Andres
already pays. Where that holds and where it does not:

|                                            |                                              |                                                                                                                                         |
|--------------------------------------------|----------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------|
| **Item**                                   | **Cost**                                     | **How it stays near zero**                                                                                                              |
| Data (EDGAR, FRED, Alpaca, free API tiers) | \$0                                          | Official free sources only; rate limits respected                                                                                       |
| Broker                                     | \$0 commissions                              | Alpaca; spreads are the real cost and are modeled in the backtest                                                                       |
| Hosting                                    | \$0                                          | The laptop. A cloud VM later would be \$5–10/month and is optional                                                                      |
| Local model (Ollama)                       | \$0                                          | Handles routing, summaries, the brief, journals, and anything a small model does well                                                   |
| Claude API                                 | Variable; a few dollars a month at light use | Called only for filings analysis, research memos, hard reasoning. Every call is logged with its cost; the brief shows the month to date |
| Voice (Whisper, Piper TTS)                 | \$0                                          | Runs on the Pi and the laptop                                                                                                           |
| Storage                                    | \$0                                          | Local disk; a free-tier cloud bucket for the nightly backup                                                                             |

Rule: any module that would push the Claude API bill above a set monthly
cap routes to the local model instead and says so in the brief. The cap
lives in the limits file.

**Appendix A. Quant Service API Contract (v0)**

> GET /health
>
> -\> { service, last_run, last_success, error }
>
> GET /quant/status
>
> -\> { equity, cash, positions\[\], pnl_day, pnl_total, drawdown,
> regime,
>
> open_orders\[\], halted: bool, last_data_ts, limits_version }
>
> GET /quant/explain/{record_id}
>
> -\> glass-box record (Section 8.8)
>
> POST /quant/research { kind: 'dcf'\|'signal', ticker?, hypothesis_id?
> }
>
> -\> { summary, numbers{}, assumptions{}, record_id }
>
> POST /quant/halt { reason } (Luna token: scope=halt)
>
> -\> { halted: true, flattened_positions\[\], ts }

Not reachable by Luna, loopback only. Called by the Trader process with
X-Risk-Token (never by Luna; the Trader holds no broker keys and this is
how it reaches the book):

> GET /risk/account (equity, cash, positions; read-only)
>
> POST /risk/review_and_execute {proposal_record_id} (review, execute what
> passed, append decision + fills to the record)
>
> POST /risk/monitor, POST /risk/reconcile, POST /risk/halt {reason}

Not reachable by Luna, local only, human-called:

> POST /risk/limits (requires signed limits file)
>
> POST /risk/resume {force?} (refused before the HALT's until-date unless
> forced; a forced resume is logged tier 3)
>
> POST /risk/sleeve (admit or retire a sleeve; requires registry pass
> id)

**Appendix B. Limits File (initial)**

> version: 1
>
> signed_by: Andres Gonzalez
>
> max_drawdown_pct: 20 \# breach -\> flatten, halt 30 days
>
> daily_loss_pct: 2 \# breach -\> halt until next session
>
> single_name_pct: 10
>
> sector_pct: 30
>
> min_cash_pct: 5
>
> leverage_allowed: false
>
> options_allowed: false \# true only at \>= \$10,000; covered calls and
> CSPs only
>
> account_type: roth_ira \# enforces no margin, no day trading
>
> stale_data_sessions: 1
>
> live_sleeves: \[core\]
>
> mode: paper \# paper \| live
>
> api_cost_cap_usd_month: 10 \# above this, Luna routes to the local
> model
