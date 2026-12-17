@echo off
cd /d "%~dp0.."
set LUNA_HOME=%cd%
echo ==== restart %date% %time% >> data\logs\start_luna.log
taskkill /f /im python.exe /t >> data\logs\start_luna.log 2>&1
timeout /t 3 /nobreak > nul
start "Luna" /min python scripts\start_all.py
timeout /t 30 /nobreak > nul
python -m luna.services.collector.run --once --premarket --tickers AAPL,MSFT,SPY >> data\logs\start_luna.log 2>&1
echo ==== restarted %date% %time% >> data\logs\start_luna.log
exit /b
