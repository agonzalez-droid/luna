@echo off
REM Registers the "Luna" scheduled task (start at logon, restart on failure). Approve the admin prompt.
cd /d "%~dp0.."
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -ExecutionPolicy Bypass -Command \"$a=New-ScheduledTaskAction -Execute ''python'' -Argument ''\"\"%cd%\scripts\start_all.py\"\"'' -WorkingDirectory ''%cd%''; $t=New-ScheduledTaskTrigger -AtLogOn; $s=New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable; Register-ScheduledTask -TaskName Luna -Action $a -Trigger $t -Settings $s -Force | Out-Null; powercfg /change standby-timeout-ac 0; powercfg /change hibernate-timeout-ac 0; powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0; powercfg /setactive SCHEME_CURRENT; Get-ScheduledTask -TaskName Luna | Select-Object TaskName,State | Out-File -Encoding utf8 ''%cd%\data\logs\autostart.txt''\"'"
exit /b
