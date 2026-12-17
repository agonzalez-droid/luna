@echo off
REM Starts Luna's services in the background (native Python). Safe on low disk: no model is loaded until you chat.
cd /d "%~dp0.."
set LUNA_HOME=%cd%
echo ==== start_luna %date% %time% > data\logs\start_luna.log
echo Disk report: >> data\logs\start_luna.log
powershell -NoProfile -Command "Get-PSDrive C | Select-Object @{n='FreeGB';e={[math]::Round($_.Free/1GB,1)}},@{n='UsedGB';e={[math]::Round($_.Used/1GB,1)}} | Format-List" >> data\logs\start_luna.log 2>&1
powershell -NoProfile -Command "Get-ChildItem $env:USERPROFILE -Directory -Force -ErrorAction SilentlyContinue | ForEach-Object { $s=(Get-ChildItem $_.FullName -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum; [pscustomobject]@{Folder=$_.Name; GB=[math]::Round($s/1GB,1)} } | Sort-Object GB -Descending | Select-Object -First 12 | Format-Table -AutoSize" >> data\logs\start_luna.log 2>&1
powershell -NoProfile -Command "Get-ChildItem \"$env:USERPROFILE\.ollama\models\" -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum | ForEach-Object { 'OllamaModelsGB=' + [math]::Round($_.Sum/1GB,1) }" >> data\logs\start_luna.log 2>&1
echo Starting supervisor... >> data\logs\start_luna.log
start "Luna" /min python scripts\start_all.py
timeout /t 25 /nobreak > nul
python scripts\doctor.py >> data\logs\start_luna.log 2>&1
echo ==== started %date% %time% >> data\logs\start_luna.log
exit
