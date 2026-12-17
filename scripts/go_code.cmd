@echo off
rem One double-click after the API key is in .env: wire Claude Code to Luna.
rem  1. is Claude Code installed?  2. register Luna as an MCP server  3. install the hooks  4. restart Luna
rem Result in data\logs\go_code.txt.
cd /d "%~dp0.."
set LUNA_HOME=%cd%
set LOG=data\logs\go_code.txt
echo ==== go_code %date% %time% > %LOG%
echo -- claude code >> %LOG%
where claude >> %LOG% 2>&1 || (echo NOT INSTALLED. Run: npm install -g @anthropic-ai/claude-code   ^(needs Node 18+^) >> %LOG%)
claude --version >> %LOG% 2>&1
echo -- mcp register >> %LOG%
python scripts\mcp_config.py --write >> %LOG% 2>&1
echo -- hooks >> %LOG%
python scripts\claude_hooks.py --install >> %LOG% 2>&1
echo -- doctor >> %LOG%
python scripts\doctor.py >> %LOG% 2>&1
echo -- restart >> %LOG%
taskkill /f /im python.exe /t >> %LOG% 2>&1
timeout /t 3 /nobreak > nul
start "Luna" /min python scripts\start_all.py
timeout /t 30 /nobreak > nul
echo -- code desk health >> %LOG%
powershell -NoProfile -Command "try { (Invoke-RestMethod -Uri http://127.0.0.1:8108/health -TimeoutSec 20 | ConvertTo-Json -Compress) } catch { code desk ERROR  + $_ }" >> %LOG% 2>&1
echo ==== done %date% %time% >> %LOG%
exit /b
