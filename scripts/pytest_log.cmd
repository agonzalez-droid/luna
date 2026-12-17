@echo off
cd /d C:\Users\agonz\Projects\luna
python -m pytest -q tests\test_agent.py tests\test_notify.py tests\test_discord.py > data\logs\pytest_log.txt 2>&1
exit /b
