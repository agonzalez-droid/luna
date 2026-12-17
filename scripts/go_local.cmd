@echo off
REM Luna on the local model, safely: diagnostic -> checks -> small model -> restart -> self-test.
cd /d "%~dp0.."
set LOG=data\logs\go_local.log
echo ==== go_local %date% %time% > %LOG%

echo [1/6] crash diagnostic (reads Windows event logs; no changes)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%cd%\scripts\disk\crash_diag.ps1" >> %LOG% 2>&1

echo [2/6] safety checks...
powershell -NoProfile -Command "$f=[math]::Round((Get-PSDrive C).Free/1GB,1); $m=[math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory/1MB,1); \"disk_free_gb=$f\"; \"ram_free_gb=$m\"; if ($f -lt 6) { 'ABORT: under 6 GB free on C:'; exit 2 }; if ($m -lt 6) { 'ABORT: under 6 GB RAM free'; exit 3 }" >> %LOG% 2>&1
if errorlevel 2 ( echo Aborting: not enough headroom. See %LOG% & pause & exit /b )

echo [3/6] Ollama service...
set "PATH=%PATH%;%LOCALAPPDATA%\Programs\Ollama"
tasklist /fi "imagename eq ollama.exe" | find /i "ollama.exe" >nul || start "" /min ollama serve
timeout /t 5 /nobreak >nul
curl -s -m 5 http://127.0.0.1:11434/api/tags >> %LOG% 2>&1 || echo ollama not answering >> %LOG%
echo. >> %LOG%

echo [4/6] pulling the small model (qwen2.5:3b, ~2 GB)...
ollama pull qwen2.5:3b >> %LOG% 2>&1

echo [5/6] restarting Luna...
taskkill /f /im python.exe /t >> %LOG% 2>&1
timeout /t 3 /nobreak >nul
start "Luna" /min python scripts\start_all.py
timeout /t 25 /nobreak >nul

echo [6/6] self-test: one chat turn through the page's API (this loads the model; ~20-60s)...
powershell -NoProfile -Command "$h=Invoke-RestMethod http://127.0.0.1:8100/chat/health; 'health: ' + ($h | ConvertTo-Json -Compress); $t0=Get-Date; $r=Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8100/chat -ContentType 'application/json' -Body '{\"text\":\"In one sentence, who are you and what can you do?\",\"session\":\"selftest\"}' -TimeoutSec 240; 'route: ' + $r.route + '  ms: ' + $r.ms; 'reply: ' + $r.reply; $m=[math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory/1MB,1); \"ram_free_after_gb=$m\"" >> %LOG% 2>&1
echo ==== done %date% %time% >> %LOG%
echo.
echo Done. Open http://127.0.0.1:8100 in a browser to chat with Luna.
exit /b
