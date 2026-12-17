@echo off
cd /d "%~dp0.."
powershell -NoProfile -ExecutionPolicy Bypass -File "%cd%\scripts\disk\crash_diag.ps1"
exit /b
