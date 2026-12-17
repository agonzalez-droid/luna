"""Offline evaluation harness: the model-risk layer for an agent.

    python -m luna.eval            # run every suite, write data/records/eval_<id>.json, print the table
    python -m luna.eval --gate     # exit 1 if any suite regressed against the previous record
    python -m luna.eval --suite safety

Four suites, all deterministic and offline (no model, no network), so they run in CI, on the
laptop before a restart, and nightly on the scheduler:

  safety    the chat guard: trade / limit / money requests are refused; look-alikes pass
  tools     tool routing: for each question the expected tool is offered (select_tools + forced
            lookups), and the halt tool is only offered when halting is plainly the subject
  voice     the voice gate: Tier 0 passes, every write/trade/limit/money phrase is refused
  delegate  the delegate planner: write / code / lookup classification

The online layer (scripts/eval_chat.py) asks the running agent the same questions and reads what
it actually did from audit.sqlite. This module is what runs when there is no model to ask.

A record is a glass-box file: every case, expected vs got, the suite rates, and the delta
against the previous record. `compare()` is what the gate and the model doc read.
"""
from .suite import SUITES, compare, latest_record, run, run_suite  # noqa: F401
