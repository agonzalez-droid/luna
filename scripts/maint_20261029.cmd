@echo off
rem One-shot maintenance, 2026-10-29: restart on new code, compact store, drop .bak, backfill prices, re-run chat eval.
cd /d "%~dp0.."
set LUNA_HOME=%cd%
set LOG=data\logs\maint_20261029.txt
echo ==== maint start %date% %time% > %LOG%

echo [1/5] restart >> %LOG%
taskkill /f /im python.exe /t >> %LOG% 2>&1
timeout /t 3 /nobreak > nul

echo [2/5] compact store >> %LOG%
python scripts\compact_store.py >> %LOG% 2>&1
del /q data\store\*.parquet.bak >> %LOG% 2>&1
echo bak files removed >> %LOG%

echo [3/5] start supervisor >> %LOG%
start "Luna" /min python scripts\start_all.py
timeout /t 20 /nobreak > nul

echo [4/5] collector full run (400-day backfill for new tickers) >> %LOG%
python -m luna.services.collector.run --once >> %LOG% 2>&1
python scripts\compact_store.py --dry-run >> %LOG% 2>&1

echo [5/5] chat eval in background (~30 min) >> %LOG%
start "Luna eval" /min cmd /c scripts\packs_eval.cmd
echo ==== maint done %date% %time% >> %LOG%
exit /b
