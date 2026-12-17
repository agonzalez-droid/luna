# deploy/

Linux (Debian/Ubuntu, systemd) deployment for the always-on mini PC. Windows stays on
`scripts/install_windows.ps1` + a Scheduled Task; WSL2 stays on `scripts/start_all.sh`.

```
sudo bash scripts/install_linux.sh [--user] [--with-ollama] [--timezone]
```

What lands where:

| File | Installed to | Does |
|---|---|---|
| `systemd/luna.service` | `/etc/systemd/system/luna.service` | `python -m luna.supervisor` under the venv; `Restart=on-failure`; `.env` via `EnvironmentFile`; filesystem read-only except `data/` |
| `systemd/luna-backup.service` | same dir | one-shot `python scripts/backup.py` |
| `systemd/luna-backup.timer` | same dir | fires the backup at 03:30 local daily (`Persistent=true` catches a missed night) |

`__LUNA_HOME__` and `__LUNA_USER__` in the unit files are placeholders; the installer
fills them with `sed`. Re-running the installer rewrites the units in place.

Day to day:

```
sudo systemctl start|stop|restart luna
systemctl status luna                 # the supervisor
journalctl -u luna -f                 # supervisor stdout
tail -f data/logs/proc_quant.log      # one child (rotated at 5 MB, 3 kept)
cat data/run/supervisor.json          # pids + restart counts
.venv/bin/python -m luna.supervisor --only risk,quant   # by hand, foreground
systemctl list-timers luna-backup.timer
```

Hardening notes: `ProtectSystem=strict` makes everything read-only except
`ReadWritePaths=$LUNA_HOME/data`. `config/limits.yaml` is therefore not writable by the
service, which is the intent (signed by a human, `scripts/sign_limits.py`). If a backup
target lives outside `LUNA_HOME`, add it to `ReadWritePaths` in `luna-backup.service`.

Moving from the laptop: `docs/MIGRATION.md`.
