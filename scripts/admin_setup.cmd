@echo off
REM One admin prompt: firewall rule for WSL, start-at-logon task, power settings.
cd /d "%~dp0.."
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"%cd%\scripts\disk\admin_setup.ps1\"'"
wsl.exe -d OpenClawGateway -- bash -c "mkdir -p ~/personal-agent/business/quant && echo '# Quant notes. Luna reads this folder for the quant skill.' > ~/personal-agent/business/quant/README.md; H=$(grep nameserver /etc/resolv.conf | awk '{print $2}'); echo \"--- after firewall: $(curl -s -m 5 http://$H:8100/health || echo unreachable)\"" >> data\logs\admin_setup.txt 2>&1
exit /b
