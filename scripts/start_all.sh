#!/usr/bin/env bash
# Starts every Luna process under one supervisor with auto-restart.
# Usage: bash scripts/start_all.sh            (foreground; Ctrl-C stops all)
#        bash scripts/start_all.sh --status
#        bash scripts/start_all.sh --stop
# Logs: data/logs/proc_<name>.log   PIDs: data/run/<name>.pid
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
mkdir -p data/run data/logs
[ -f .env ] && set -a && . ./.env && set +a
export LUNA_HOME="$ROOT"
PY="${PYTHON:-python3}"

# name|command
PROCS=(
  "collector|$PY -m luna.services.collector.run --serve"
  "valuation|$PY -m luna.services.valuation.service --serve"
  "risk|$PY -m luna.services.quant.risk_api"
  "quant|$PY -m luna.services.quant.run serve --no-risk"
  "property|$PY -m luna.services.property.service --serve"
  "deals|$PY -m luna.services.deals.service --serve"
  "tools|$PY -m luna.tools.server --http"
  "scheduler|$PY -m luna.tools.scheduler"
  "telegram|$PY -m luna.tools.telegram"
)
# Same optional rows as luna/supervisor.py (the canonical table; keep these in step).
[ -n "${DISCORD_BOT_TOKEN:-}" ] && PROCS+=("discord|$PY -m luna.tools.discord_bot")
[ "${LUNA_VOICE:-0}" = "1" ] && PROCS+=("voice|$PY -m luna.tools.voice")

status() {
  for p in "${PROCS[@]}"; do n="${p%%|*}"; f="data/run/$n.pid"
    if [ -f "$f" ] && kill -0 "$(cat "$f")" 2>/dev/null; then echo "  $n  running (pid $(cat "$f"))"; else echo "  $n  stopped"; fi
  done
}
stop_all() {
  for p in "${PROCS[@]}"; do n="${p%%|*}"; f="data/run/$n.pid"
    [ -f "$f" ] && kill "$(cat "$f")" 2>/dev/null && rm -f "$f"
  done
  [ -f data/run/supervisor.pid ] && kill "$(cat data/run/supervisor.pid)" 2>/dev/null && rm -f data/run/supervisor.pid
  echo "stopped"
}
case "${1:-}" in
  --status) status; exit 0;;
  --stop) stop_all; exit 0;;
esac

echo $$ > data/run/supervisor.pid
trap 'stop_all; exit 0' INT TERM

run_one() {  # restart loop with backoff
  local name="$1" cmd="$2" delay=5
  while true; do
    echo "[$(date -Is)] start $name" >> "data/logs/proc_$name.log"
    bash -c "$cmd" >> "data/logs/proc_$name.log" 2>&1 &
    echo $! > "data/run/$name.pid"
    wait $! ; rc=$?
    echo "[$(date -Is)] $name exited rc=$rc; restart in ${delay}s" >> "data/logs/proc_$name.log"
    sleep $delay; delay=$(( delay < 300 ? delay * 2 : 300 ))
  done
}
for p in "${PROCS[@]}"; do run_one "${p%%|*}" "${p#*|}" & done
echo "Luna supervisor up. Processes:"; sleep 2; status
wait
