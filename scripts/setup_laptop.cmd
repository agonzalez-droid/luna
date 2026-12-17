@echo off
REM Luna one-shot laptop setup. Double-click to run. Logs to data\logs\setup_laptop.log
cd /d "%~dp0.."
mkdir data\logs 2>nul
set LOG=data\logs\setup_laptop.log
echo ==== Luna setup %date% %time% > %LOG%

echo [1/7] Cleaning up leftovers... 
if exist "..\luna.tar.gz" del /f /q "..\luna.tar.gz" >> %LOG% 2>&1
if exist "..\luna_v0.1_old" rmdir /s /q "..\luna_v0.1_old" >> %LOG% 2>&1
if exist "..\_luna_new" rmdir /s /q "..\_luna_new" >> %LOG% 2>&1
echo [1/7] cleanup done >> %LOG%

echo [2/7] Python check...
where python >> %LOG% 2>&1
python --version >> %LOG% 2>&1
if errorlevel 1 (
  echo Python not found. Installing via winget... 
  winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements >> %LOG% 2>&1
)

echo [3/7] Installing Python packages (a few minutes)...
python -m pip install --quiet --upgrade pip >> %LOG% 2>&1
python -m pip install --quiet -r requirements.txt >> %LOG% 2>&1
echo [3/7] pip exit %errorlevel% >> %LOG%

echo [4/7] Ollama + local model (free; the model is ~4.7 GB, this is the slow step)...
where ollama >> %LOG% 2>&1
if errorlevel 1 winget install -e --id Ollama.Ollama --accept-source-agreements --accept-package-agreements >> %LOG% 2>&1
set "PATH=%PATH%;%LOCALAPPDATA%\Programs\Ollama"
for /f "tokens=2 delims==" %%M in ('wmic computersystem get TotalPhysicalMemory /value ^| find "="') do set MEMB=%%M
set /a MEMGB=%MEMB:~0,-9%
echo RAM_GB=%MEMGB% >> %LOG%
set MODEL=qwen2.5:7b
if %MEMGB% LSS 16 set MODEL=qwen2.5:3b
if %MEMGB% LSS 8 set MODEL=llama3.2:1b
echo MODEL=%MODEL% >> %LOG%
ollama pull %MODEL% >> %LOG% 2>&1
if not exist .env copy .env.example .env >nul
powershell -NoProfile -Command "(Get-Content .env) -replace '^OLLAMA_MODEL=.*', 'OLLAMA_MODEL=%MODEL%' | Set-Content .env"

echo [5/7] Power settings + start-at-logon (needs admin; approve the prompt)...
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"%cd%\scripts\install_windows.ps1\"'" >> %LOG% 2>&1

echo [6/7] Signing limits file (mode=mock) and seeding...
python scripts\sign_limits.py --name "Andres Gonzalez" --mode mock >> %LOG% 2>&1
python scripts\seed_registry.py >> %LOG% 2>&1
python scripts\seed_knowledge.py >> %LOG% 2>&1

echo [7/7] Tests + doctor + first data pull...
python -m pytest -q >> %LOG% 2>&1
python scripts\doctor.py >> %LOG% 2>&1
python -m luna.services.collector.run --once --tickers AAPL,MSFT,SPY >> %LOG% 2>&1
echo ==== DONE %date% %time% >> %LOG%
echo.
echo Done. Log: %cd%\%LOG%
echo This window can be closed.
pause
