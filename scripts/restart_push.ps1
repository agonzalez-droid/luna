Set-Location C:\Users\agonz\Projects\luna
$log='data\logs\restart_push.txt'
"==== $(Get-Date)" | Out-File $log -Encoding utf8
& python -m pytest -q tests\test_agent.py tests\test_notify.py tests\test_discord.py 2>&1 | Select-Object -Last 1 | Out-File $log -Append -Encoding utf8
Get-Process python -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 3
Start-Process -FilePath python -ArgumentList 'scripts\start_all.py' -WorkingDirectory 'C:\Users\agonz\Projects\luna' -WindowStyle Minimized
Start-Sleep 30
$env:LUNA_HOME='C:\Users\agonz\Projects\luna'
Get-Content .env | ForEach-Object { if ($_ -match '^([A-Z_]+)=(.*)$') { [Environment]::SetEnvironmentVariable($matches[1], $matches[2].Trim(), 'Process') } }
& python -c "from luna.tools import notify; print('push:', notify.send('Test brief (fixed):\n' + __import__('luna.skills.brief', fromlist=['x']).daily_brief()))" 2>&1 | Out-File $log -Append -Encoding utf8
Get-Content data\health\discord.json -ErrorAction SilentlyContinue | Out-File $log -Append -Encoding utf8
"==== done $(Get-Date)" | Out-File $log -Append -Encoding utf8
