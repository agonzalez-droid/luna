@echo off
cd /d "%~dp0.."
powershell -NoProfile -ExecutionPolicy Bypass -File "%cd%\scripts\disk\plex.ps1"
exit
