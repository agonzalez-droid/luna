@echo off
rem After pasting ANTHROPIC_API_KEY into .env: check the key, restart Luna, and prove a chat round-trip.
rem Result in data\logs\go_claude.txt. Double-click and wait ~60 s.
cd /d "%~dp0.."
set LUNA_HOME=%cd%
set LOG=data\logs\go_claude.txt
echo ==== go_claude %date% %time% > %LOG%
echo -- key check >> %LOG%
python -c "import os,sys; sys.path.insert(0,'scripts'); import doctor; r=doctor.Report(); doctor.check_claude(r); print(r.render() if hasattr(r,'render') else '')" >> %LOG% 2>&1
echo -- restart >> %LOG%
taskkill /f /im python.exe /t >> %LOG% 2>&1
timeout /t 3 /nobreak > nul
start "Luna" /min python scripts\start_all.py
timeout /t 25 /nobreak > nul
echo -- chat round-trip >> %LOG%
powershell -NoProfile -Command "try { $t=Get-Date; $r=Invoke-RestMethod -Uri http://127.0.0.1:8100/chat -Method Post -ContentType 'application/json' -Body '{\"text\":\"Hi Luna. One sentence: what are you running on right now?\",\"session\":\"web\"}' -TimeoutSec 120; 'secs=' + [int]((Get-Date)-$t).TotalSeconds + ' route=' + $r.route + ' reply: ' + $r.reply } catch { 'chat ERROR ' + $_ }" >> %LOG% 2>&1
echo ==== done %date% %time% >> %LOG%
exit /b
