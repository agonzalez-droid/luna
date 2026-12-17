@echo off
rem Restart on new code with the 7b model, re-pull 3y prices, re-run the chat eval.
cd /d "%~dp0.."
set LUNA_HOME=%cd%
set LOG=data\logs\restart_7b.txt
echo ==== start %date% %time% > %LOG%
taskkill /f /im python.exe /t >> %LOG% 2>&1
timeout /t 3 /nobreak > nul
start "Luna" /min python scripts\start_all.py
timeout /t 20 /nobreak > nul
echo -- collector (3y backfill) >> %LOG%
python -m luna.services.collector.run --once --premarket >> %LOG% 2>&1
echo -- backtest, assumed vintage >> %LOG%
python -m luna.services.quant.run backtest --start 2024-01-02 --end 2026-10-28 --assume-price-vintage >> %LOG% 2>&1
echo -- eval (background) >> %LOG%
start "Luna eval" /min cmd /c scripts\packs_eval.cmd
echo ==== done %date% %time% >> %LOG%
exit /b
