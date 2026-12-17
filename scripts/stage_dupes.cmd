@echo off
cd /d "%~dp0.."
python scripts\stage_dupes.py "%USERPROFILE%\Downloads" > data\logs\stage_dupes.log 2>&1
exit /b
