@echo off
cd /d "%~dp0.."
echo ==== pull start %date% %time% > data\logs\pull_7b.txt
ollama pull qwen2.5:7b >> data\logs\pull_7b.txt 2>&1
ollama list >> data\logs\pull_7b.txt 2>&1
echo ==== pull done %date% %time% >> data\logs\pull_7b.txt
exit /b
