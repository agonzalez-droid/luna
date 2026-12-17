# Moving Luna: Windows laptop → Linux mini PC

The blueprint promised "migration is a config change, not a rewrite". It is: every path
resolves from `LUNA_HOME` (`luna/core/config.py`), ports are constants, and the process
table is one Python module (`luna/supervisor.py`) that systemd runs the same way the
Windows Scheduled Task does. Budget an evening. Keep the laptop running until step 8.

## 0. Before you start
- On the laptop: `scripts\restart_quiet.cmd` or stop the Scheduled Task so the store is not
  mid-write while you copy. `python scripts/doctor.py` and note which keys are set.
- On the mini PC: Debian 12 or Ubuntu 24.04, 16 GB RAM (8 GB works with `qwen2.5:3b`), a
  static LAN address or a DHCP reservation. Create your login user; `sudo` works.

## 1. Code
```
git clone <your repo> ~/luna            # or rsync the folder minus the excludes below
cd ~/luna
sudo bash scripts/install_linux.sh --with-ollama --timezone
```
The installer makes `.venv`, installs requirements, copies `.env.example` → `.env` (you
replace it in step 2), runs doctor, installs the systemd units, enables them. It does
**not** start Luna. Re-running it is safe.

## 2. Copy these (laptop → mini PC, same relative paths under `LUNA_HOME`)

| Copy | Why |
|---|---|
| `.env` | every key and token. Replace the one the installer created. `chmod 600 .env` |
| `config/limits.yaml` | the signed limits. See "re-sign?" below |
| `data/store/*.parquet` | the point-in-time store (prices, fred, edgar_facts, edgar_filings, corporate_actions). Leave the `.parquet.bak` files behind |
| `data/records/` | the audit trail |
| `data/journals/`, `data/knowledge/`, `data/research/` | your writing and files |
| `data/*.sqlite` | `registry.sqlite`, `audit.sqlite`, `chat.sqlite`, `kb.sqlite`, `flashcards.sqlite`, `followups.sqlite`, `overnight.sqlite` — each is one file; copy while nothing is running |
| `data/deadlines.yaml`, `data/tasks.yaml`, `data/calendar.ics` | the brief's inputs (if you made them) |
| `data/email/` | triage state and drafts (if used) |
| `~/Projects/tarrant-backtest/backtest.db` | Property Intel's database. It is not under `LUNA_HOME`; put it anywhere and point `PROPERTY_DB` at it |

Do **not** copy: `data/logs/` (start clean), `data/health/` (rewritten on first run),
`data/run/`, `*.bak`, `*.parquet.bak`, `__pycache__/`, `.venv/` (Windows binaries),
`.pytest_cache/`, `evals/` output.

Suggested one-liner from WSL on the laptop (adjust the host):
```
rsync -av --exclude 'logs/' --exclude 'health/' --exclude 'run/' --exclude '*.bak' \
      --exclude '__pycache__' /mnt/c/Users/agonz/Projects/luna/data/ andres@minipc:~/luna/data/
scp /mnt/c/Users/agonz/Projects/luna/.env /mnt/c/Users/agonz/Projects/luna/config/limits.yaml andres@minipc:~/luna/   # then mv limits.yaml config/
```
If you copy with a Windows tool, make sure `.env` and `limits.yaml` arrive without a BOM.
CRLF line endings are fine for both (`limits.py` hashes line by line, so `\r\n` vs `\n`
does not change the hash; `supervisor.load_dotenv` strips whitespace).

## 3. `.env` values that must change
Open `.env` on the mini PC and fix anything that is a Windows path or a laptop-only choice:

- `PROPERTY_DB=~/Projects/tarrant-backtest/backtest.db` (or wherever you put it). A
  `C:\Users\...` value will not resolve. `~` is expanded.
- `LUNA_BIND`: `127.0.0.1` unless something on another machine (the September Luna in WSL,
  a Pi) must reach the services. Then `0.0.0.0` and put the box behind your router only.
- `OLLAMA_URL=http://127.0.0.1:11434` stays if Ollama runs on the same box. If you leave the
  model on the laptop's GPU for now, point this at the laptop's LAN address and set
  `OLLAMA_HOST=0.0.0.0` on that side.
- `OLLAMA_MODEL`: match the model you pull in step 5.
- Anything else (`IMAP_*`, `LUNA_EMAIL_ME`, `DISCORD_*`, `LUNA_VOICE`) carries over as is.
- `LUNA_HOME` is set by the unit file; do not put it in `.env`.

Ports do not change: tools 8100, collector 8101, valuation 8102, quant 8103, risk 8104
(loopback only, always), property 8105, deals 8106, voice 8107.

## 4. Does `limits.yaml` need re-signing? No.
`luna/core/limits.py` hashes the file's own text (every line except `sha256:`). The hash
covers no hostname, path, user, or machine id. Copy the file byte for byte and it loads.
Re-sign only if you *want* to change a limit, with
`.venv/bin/python scripts/sign_limits.py --name "Andres Gonzalez" --mode <mock|paper>`.
If doctor says "hash mismatch" after the copy, the file was altered in transit (editor
added a trailing newline, BOM, or re-wrapped a line): copy it again, binary mode.

## 5. Local model
Ollama's models are not in the repo. `ollama pull qwen2.5:7b` (the installer does this
with `--with-ollama`). On CPU the 7B replies in 15–60 s; see `docs/MODELS.md`. If the
systemd unit for Ollama exists, `luna.service` starts after it.

## 6. Telegram and Discord keep working
Both bots are outbound long-polling; nothing is bound to the laptop's IP or hostname.
Copying `.env` is the whole migration for them. Stop the laptop's Luna before starting the
mini PC's: two pollers on one Telegram token fight over updates and you will see
replies twice or not at all.

## 7. Start
```
sudo systemctl start luna
systemctl status luna
journalctl -u luna -f           # supervisor
ls data/logs/proc_*.log         # one per child
```

## 8. Verification checklist
Run every line. Anything that fails is a reason to keep the laptop up another night.

```
.venv/bin/python scripts/doctor.py                       # all ✓ except Windows-only power line
.venv/bin/python -m pytest -q                            # green, no network needed
curl -s 127.0.0.1:8100/health/all | python3 -m json.tool      # every service + backup/red-team conditions in one call
for p in 8100 8101 8102 8103 8105 8106; do curl -s 127.0.0.1:$p/health; echo; done
curl -s 127.0.0.1:8104/risk/health                       # risk officer, loopback only
.venv/bin/python -m luna.services.collector.run --once --premarket   # one pull; ok=True
.venv/bin/python -m luna.services.quant.run backtest     # reads the copied store; a result, not "no prices"
.venv/bin/python -m luna.tools.agent                      # type "status"; expect a real reply, not [no model available]
```
Then on the phone: `/status` to the Telegram bot, and `/brief`. Compare the store summary
with the laptop's (`curl 127.0.0.1:8101/summary`): same row counts per dataset.

Check the timer once: `systemctl list-timers luna-backup.timer` shows the next 03:30.

## 9. Retire the laptop's copy
Disable the Scheduled Task (`Unregister-ScheduledTask -TaskName Luna`) or just stop it.
Leave the files for a week, then delete them. From then on the phone (Telegram) is the
client; the laptop no longer runs anything.

## What is different on Linux
- Health file writes use `os.replace`; no WinError 5/32 retries needed.
- `data/logs/proc_*.log` rotate at 5 MB (3 kept); supervisor stdout goes to journald.
- `config/` is read-only to the service (systemd `ProtectSystem=strict`). `sign_limits.py`
  is run by you, in your shell, which is not the service.
- Power/lid checks in doctor say "skipped (not Windows)". There is nothing to set; make
  sure the BIOS has "restore on AC power loss" on so a blackout does not leave it off.


## Note on `--user`

With `install_linux.sh --user`, the `luna` service account must be able to traverse the checkout. A checkout
under `/home/<you>` is mode 750 on recent Ubuntu and the service fails with EACCES. Put Luna at `/opt/luna`
(`sudo mkdir /opt/luna && sudo chown $USER /opt/luna`, then clone there) or `chmod o+x /home/<you>`.

## Raspberry Pi voice front-end

On the Pi: copy `deploy/pi/install_pi.sh` and `scripts/pi_client.py` over, then
`LUNA_VOICE_URL=http://<luna-host>:8107 bash install_pi.sh`. It installs openwakeword + sounddevice in a venv,
downloads the wake models, and enables a `luna-pi` systemd service that listens for "hey jarvis" (set
`LUNA_WAKE_WORD` for a custom model). On the Luna host set `LUNA_VOICE=1` and `LUNA_BIND` to the LAN address
so port 8107 is reachable from the Pi; the voice endpoint stays Tier 0 regardless of who connects.
