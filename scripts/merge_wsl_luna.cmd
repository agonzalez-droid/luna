@echo off
cd /d "%~dp0..\.."
echo ==== merge %date% %time% > luna\data\logs\merge_wsl.log
type luna_merge.patch | wsl.exe -d OpenClawGateway -- bash -c "cd ~/personal-agent && git am --3way || (git am --abort; git apply --3way) ; git log --oneline -1; .venv/bin/pip install -q httpx 2>&1 | tail -1; echo '--- host as seen from WSL'; grep nameserver /etc/resolv.conf; ip route | grep default; echo '--- reach Windows services?'; H=$(grep nameserver /etc/resolv.conf | awk '{print $2}'); curl -s -m 5 http://$H:8100/health || echo 'tools :8100 unreachable from WSL'; echo; echo '--- lint'; .venv/bin/python -m agent lint 2>&1 | tail -3" >> luna\data\logs\merge_wsl.log 2>&1
echo ==== merge done >> luna\data\logs\merge_wsl.log
exit /b
