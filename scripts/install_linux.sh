#!/usr/bin/env bash
# Luna — one-time setup on a Debian/Ubuntu box (the always-on mini PC). Idempotent: re-run freely.
#
#   sudo bash scripts/install_linux.sh                       # as the login user, services run as you
#   sudo bash scripts/install_linux.sh --user                # create a 'luna' system user and run as it
#   sudo bash scripts/install_linux.sh --with-ollama         # also install Ollama (official script) + pull the model
#   sudo bash scripts/install_linux.sh --timezone            # pin the host clock to America/Chicago
#   bash scripts/install_linux.sh --no-systemd               # venv + deps only (no root needed)
#
# Does, in order: apt deps -> venv at $LUNA_HOME/.venv -> pip install -> .env from .env.example ->
# doctor -> systemd units (deploy/systemd) -> enable. Never touches config/limits.yaml, never prints a key.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LUNA_HOME="${LUNA_HOME:-$ROOT}"
VENV="$LUNA_HOME/.venv"
MODEL="${OLLAMA_MODEL:-qwen2.5:7b}"
OLLAMA_INSTALL_URL="https://ollama.com/install.sh"

CREATE_USER=0
WITH_OLLAMA=0
SET_TZ=0
DO_SYSTEMD=1
for arg in "$@"; do
  case "$arg" in
    --user) CREATE_USER=1 ;;
    --with-ollama) WITH_OLLAMA=1 ;;
    --timezone) SET_TZ=1 ;;
    --no-systemd) DO_SYSTEMD=0 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown flag: $arg" >&2; exit 2 ;;
  esac
done

say() { printf '[luna] %s\n' "$*"; }
need_root() { if [ "$(id -u)" -ne 0 ]; then echo "this step needs root: re-run with sudo (or pass --no-systemd)" >&2; exit 1; fi; }

# Who the services run as. With --user that is a dedicated 'luna' account; otherwise the
# person who invoked sudo, so their shell and the service share one venv and one data/.
if [ "$CREATE_USER" -eq 1 ]; then
  RUN_USER="luna"
else
  RUN_USER="${SUDO_USER:-$(id -un)}"
fi

# ---------------------------------------------------------------- 1. apt
if [ "$(id -u)" -eq 0 ] && command -v apt-get >/dev/null 2>&1; then
  say "apt: python3-venv git sqlite3 (and curl for the Ollama installer)"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip git sqlite3 curl >/dev/null
else
  say "apt: skipped (not root or not Debian/Ubuntu); make sure python3-venv, git, sqlite3 are present"
fi

if [ "$SET_TZ" -eq 1 ]; then
  need_root
  timedatectl set-timezone America/Chicago
  say "time zone set to America/Chicago (schedules and the backup timer assume it)"
fi

# ---------------------------------------------------------------- 2. system user
if [ "$CREATE_USER" -eq 1 ]; then
  need_root
  if ! id -u luna >/dev/null 2>&1; then
    useradd --system --create-home --home-dir /var/lib/luna --shell /usr/sbin/nologin luna
    say "created system user 'luna'"
  else
    say "system user 'luna' exists"
  fi
fi

# ---------------------------------------------------------------- 3. venv + deps
if [ ! -x "$VENV/bin/python" ]; then
  say "creating venv at $VENV"
  python3 -m venv "$VENV"
else
  say "venv present at $VENV"
fi
say "pip install -r requirements.txt (quiet; a minute or two the first time)"
"$VENV/bin/python" -m pip install -q --upgrade pip
"$VENV/bin/python" -m pip install -q -r "$ROOT/requirements.txt"

# ---------------------------------------------------------------- 4. .env
if [ ! -f "$LUNA_HOME/.env" ]; then
  cp "$ROOT/.env.example" "$LUNA_HOME/.env"
  chmod 600 "$LUNA_HOME/.env"
  say ".env created from .env.example — fill the keys (SETUP.md step 3)"
else
  say ".env present (left as is)"
fi
mkdir -p "$LUNA_HOME/data/logs" "$LUNA_HOME/data/run"

# ---------------------------------------------------------------- 5. Ollama (opt-in)
if [ "$WITH_OLLAMA" -eq 1 ]; then
  if command -v ollama >/dev/null 2>&1; then
    say "ollama already installed"
  else
    need_root
    say "installing Ollama from $OLLAMA_INSTALL_URL (official installer, runs as root)"
    curl -fsSL "$OLLAMA_INSTALL_URL" | sh
  fi
  if command -v ollama >/dev/null 2>&1; then
    say "pulling $MODEL (several GB; Ctrl-C and run 'ollama pull $MODEL' later if you prefer)"
    ollama pull "$MODEL" || say "WARN: ollama pull failed; run 'ollama pull $MODEL' later"
  fi
else
  if command -v ollama >/dev/null 2>&1; then
    say "ollama present; models: $(ollama list 2>/dev/null | tail -n +2 | awk '{print $1}' | tr '\n' ' ')"
  else
    say "ollama not installed (pass --with-ollama, or install by hand). Luna runs without it; text shows [no model available]"
  fi
fi

# ---------------------------------------------------------------- 6. ownership
if [ "$(id -u)" -eq 0 ] && [ "$RUN_USER" != "root" ]; then
  # The service user must own data/ (ReadWritePaths) and .env; the code can stay root-owned.
  chown -R "$RUN_USER:$RUN_USER" "$LUNA_HOME/data" "$LUNA_HOME/.env" "$VENV" 2>/dev/null || true
fi

# ---------------------------------------------------------------- 7. doctor
say "doctor:"
LUNA_HOME="$LUNA_HOME" "$VENV/bin/python" "$ROOT/scripts/doctor.py" || true

# ---------------------------------------------------------------- 8. systemd
if [ "$DO_SYSTEMD" -eq 1 ]; then
  need_root
  if ! command -v systemctl >/dev/null 2>&1; then
    echo "systemctl not found; skipping units (pass --no-systemd to silence)" >&2
  else
    for unit in luna.service luna-backup.service luna-backup.timer; do
      sed -e "s|__LUNA_HOME__|$LUNA_HOME|g" -e "s|__LUNA_USER__|$RUN_USER|g" \
        "$ROOT/deploy/systemd/$unit" > "/etc/systemd/system/$unit"
    done
    systemctl daemon-reload
    systemctl enable luna.service luna-backup.timer >/dev/null
    say "installed + enabled: luna.service, luna-backup.timer (03:30 daily -> scripts/backup.py)"
    if [ ! -f "$ROOT/scripts/backup.py" ]; then
      say "WARN: scripts/backup.py is not in this checkout yet; the timer will fail until it lands"
    fi
  fi
fi

# ---------------------------------------------------------------- next steps
cat <<EOF

Next steps
----------
 1. Edit $LUNA_HOME/.env: keys, EDGAR_USER_AGENT, LUNA_HALT_TOKEN, RISK_OFFICER_TOKEN.
    Moving from the laptop? Copy the old .env instead and re-point PROPERTY_DB (docs/MIGRATION.md).
 2. Copy config/limits.yaml from the laptop, or sign a fresh one:
      $VENV/bin/python scripts/sign_limits.py --name "Andres Gonzalez" --mode mock
 3. Check:   $VENV/bin/python -m pytest -q
 4. Start:   sudo systemctl start luna && systemctl status luna
    Logs:    journalctl -u luna -f ;  $LUNA_HOME/data/logs/proc_*.log
 5. Send /status to the Telegram bot.
EOF
