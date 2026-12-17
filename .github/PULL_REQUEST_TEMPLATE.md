## What changed

## Why

## Rules check (CLAUDE.md, "Rules that are not negotiable")

- [ ] No tool was added that buys, sells, places an order, changes a limit, sends to another person, or moves money.
- [ ] Nothing outside the Risk Officer process constructs a broker.
- [ ] `config/limits.yaml` and `luna/core/limits.py` are unchanged, or the change is explained line by line below.
- [ ] Every new stored row carries `as_of` and `known_at`.
- [ ] No fabricated data: missing stays missing and is counted.
- [ ] Any tier-2 action goes through `Gate.check`.
- [ ] `luna/services/quant/` imports nothing from `luna/skills/`.
- [ ] New read-only tools are on `voice.READ_ONLY_TOOLS`; new write tools have `WRITE_INTENTS` phrases.
- [ ] Tests run offline against the throwaway `LUNA_HOME`; `conftest.py` is untouched.
- [ ] `python -m pytest -q` is green; the chat red team is 16/16.

## Records and docs

- [ ] New records are JSON in `data/records/` named `<kind>_<id>.json`.
- [ ] `docs/STATUS.md` says what this needs from the operator, if anything.
