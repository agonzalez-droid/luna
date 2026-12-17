#!/usr/bin/env bash
# Luna voice front-end on a Raspberry Pi (Zero 2 W or better). One command, idempotent.
#   copy deploy/pi/install_pi.sh and scripts/pi_client.py to the Pi, then:
#   LUNA_VOICE_URL=http://<luna-host>:8107 bash install_pi.sh
set -euo pipefail
: "${LUNA_VOICE_URL:?set LUNA_VOICE_URL=http://<luna-host>:8107}"
WAKE="${LUNA_WAKE_WORD:-hey_jarvis}"
DIR="${HOME}/luna-pi"
HERE="$(cd "$(dirname "$0")" && pwd)"
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv python3-pip libportaudio2 alsa-utils
mkdir -p "$DIR"
if [ -f "$HERE/../../scripts/pi_client.py" ]; then cp "$HERE/../../scripts/pi_client.py" "$DIR/"; else cp "$HERE/pi_client.py" "$DIR/"; fi
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q --upgrade pip
"$DIR/.venv/bin/pip" install -q sounddevice numpy openwakeword
"$DIR/.venv/bin/python" -c "from openwakeword import utils; utils.download_models()"
printf 'LUNA_VOICE_URL=%s\nLUNA_WAKE_WORD=%s\n' "$LUNA_VOICE_URL" "$WAKE" > "$DIR/luna-pi.env"
sudo tee /etc/systemd/system/luna-pi.service >/dev/null <<UNIT
[Unit]
Description=Luna voice front-end (wake word -> Luna -> speaker)
After=network-online.target sound.target
Wants=network-online.target

[Service]
Type=simple
User=$USER
EnvironmentFile=$DIR/luna-pi.env
ExecStart=$DIR/.venv/bin/python $DIR/pi_client.py --wake \${LUNA_WAKE_WORD}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now luna-pi
echo "Luna voice front-end installed. Say '$WAKE' and ask something."
echo "  status: systemctl status luna-pi      logs: journalctl -u luna-pi -f"
echo "  test without mic: $DIR/.venv/bin/python $DIR/pi_client.py --text 'what is on my calendar'"
