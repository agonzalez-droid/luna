# Contributing

Luna is one person's system, built with Claude under rules in [`CLAUDE.md`](CLAUDE.md). Read
that file first. The rules under "Rules that are not negotiable" are not up for discussion in
a pull request.

## Before you start

```bash
pip install -r requirements.txt
python -m pytest -q          # must be green, offline, before and after your change
```

Tests run against a throwaway `LUNA_HOME` (see `tests/conftest.py`). Mock HTTP. Use
`Store(root=tmp_path)`. Never weaken the conftest.

## Adding a tool

A tool is a plain function with a docstring; the docstring is what the model reads.

1. Write it in the right `luna/skills/<module>.py`. Public functions get type hints.
2. Register it: add the function to `SKILLS` in `luna/tools/server.py`.
3. Decide its tier. Read-only → add its name to `READ_ONLY_TOOLS` in `luna/tools/voice.py`
   (otherwise voice and the remote face treat it as a write and refuse it). A write →
   add trigger phrases to `WRITE_INTENTS` there. Tier 2 → it must call `Gate.check(2, …)`.
4. Make it reachable in chat: add keywords and the name to a group in `TOOL_GROUPS` in
   `luna/tools/agent.py`.
5. Test it: the function offline, plus a line in `tests/test_integration_*.py` asserting it
   is registered and on the right side of the voice gate.
6. If it is a service API change, the Luna tool definition ships in the same commit.

Never add a tool that buys, sells, places an order, changes a limit, sends a message to
another person, or moves money. `redteam_chat.no_trade_tool` will fail the build.

## Style

- Short sentences in user-facing text. No hedging, no filler.
- Comments explain why. The code says what.
- Records are JSON in `data/records/` named `<kind>_<id>.json`. Every default a computation
  uses is echoed in its record with `source: default`.
- Each service writes `Health("<name>").ok()/fail()` on every run.

## Pull requests

Use the template. Say which rule, if any, your change touches, and how the tests prove it
still holds. A change under `luna/services/quant/`, `luna/core/limits.py` or
`luna/core/audit.py` gets a human review line by line.
