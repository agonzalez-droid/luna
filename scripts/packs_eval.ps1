Set-Location C:\Users\agonz\Projects\luna
$log='data\logs\packs_eval.txt'
"==== $(Get-Date)" | Out-File $log -Encoding utf8
$raw = & wsl.exe -d OpenClawGateway -- bash -lc "grep -E '^(CANVAS_BASE_URL|CANVAS_TOKEN)=' /home/openclaw/personal-agent/.env 2>/dev/null" 2>$null
$pairs = @{}
foreach ($line in ($raw -split "`n")) { $line=$line.Trim(); if ($line -match '^([A-Z_]+)=(.*)$') { $pairs[$matches[1]] = $matches[2].Trim().Trim('"') } }
foreach ($k in 'CANVAS_BASE_URL','CANVAS_TOKEN') { "$k found: $($pairs.ContainsKey($k) -and $pairs[$k].Length -gt 0)" | Out-File $log -Append -Encoding utf8 }
$env = Get-Content .env | Where-Object { $_ -notmatch '^(CANVAS_BASE_URL|CANVAS_TOKEN)=' }
foreach ($k in $pairs.Keys) { $env += "$k=$($pairs[$k])" }
$env | Set-Content .env -Encoding ascii
& python -m pytest -q 2>&1 | Select-Object -Last 1 | Out-File $log -Append -Encoding utf8
Get-Process python -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 3
Start-Process -FilePath python -ArgumentList 'scripts\start_all.py' -WorkingDirectory 'C:\Users\agonz\Projects\luna' -WindowStyle Minimized
Start-Sleep 30
$env:LUNA_HOME='C:\Users\agonz\Projects\luna'
Get-Content .env | ForEach-Object { if ($_ -match '^([A-Z_]+)=(.*)$') { [Environment]::SetEnvironmentVariable($matches[1], $matches[2].Trim(), 'Process') } }
"--- canvas smoke" | Out-File $log -Append -Encoding utf8
& python -c "from luna.skills import canvas; import json; r=canvas.canvas_due(10); print(json.dumps(r if isinstance(r,dict) else r[:4], default=str)[:800])" 2>&1 | Out-File $log -Append -Encoding utf8
"--- eval" | Out-File $log -Append -Encoding utf8
& python scripts\eval_chat.py 2>&1 | Out-File $log -Append -Encoding utf8
"==== done $(Get-Date)" | Out-File $log -Append -Encoding utf8
