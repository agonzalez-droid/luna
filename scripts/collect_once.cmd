@echo off
cd /d "%~dp0.."
set LUNA_HOME=%cd%
python -m luna.services.collector.run --once >> data\logs\collect_once.txt 2>&1
exit /b
