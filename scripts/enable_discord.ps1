Set-Location C:\Users\agonz\Projects\luna
$log='data\logs\enable_discord.txt'
"==== enable_discord $(Get-Date)" | Out-File $log -Encoding utf8
# 1. copy the two Discord values from the WSL build's .env (values never printed)
$raw = & wsl.exe -d OpenClawGateway -- bash -lc "grep -E '^(DISCORD_BOT_TOKEN|DISCORD_ALLOWED_USER_ID)=' /home/openclaw/personal-agent/.env 2>/dev/null" 2>$null
$pairs = @{}
foreach ($line in ($raw -split "`n")) { $line=$line.Trim(); if ($line -match '^([A-Z_]+)=(.*)$') { $pairs[$matches[1]] = $matches[2].Trim().Trim('"') } }
foreach ($k in 'DISCORD_BOT_TOKEN','DISCORD_ALLOWED_USER_ID') {
  $has = $pairs.ContainsKey($k) -and $pairs[$k].Length -gt 0
  "$k found in WSL .env: $has (len $($pairs[$k].Length))" | Out-File $log -Append -Encoding utf8
}
$env = Get-Content .env -ErrorAction SilentlyContinue
$env = $env | Where-Object { $_ -notmatch '^(DISCORD_BOT_TOKEN|DISCORD_ALLOWED_USER_ID)=' }
foreach ($k in $pairs.Keys) { $env += "$k=$($pairs[$k])" }
$env | Set-Content .env -Encoding ascii
"wrote .env ($($env.Count) lines)" | Out-File $log -Append -Encoding utf8
# 2. discord.py
& python -m pip install -q "discord.py>=2.3" 2>&1 | Select-Object -Last 2 | Out-File $log -Append -Encoding utf8
& python -c "import discord; print('discord.py', discord.__version__)" 2>&1 | Out-File $log -Append -Encoding utf8
# 3. tests + restart
& python -m pytest -q tests\test_discord.py 2>&1 | Select-Object -Last 1 | Out-File $log -Append -Encoding utf8
Get-Process python -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 3
Start-Process -FilePath python -ArgumentList 'scripts\start_all.py' -WorkingDirectory 'C:\Users\agonz\Projects\luna' -WindowStyle Minimized
Start-Sleep 40
"--- proc_discord.log tail" | Out-File $log -Append -Encoding utf8
Get-Content data\logs\proc_discord.log -Tail 8 -ErrorAction SilentlyContinue | Out-File $log -Append -Encoding utf8
"--- discord health" | Out-File $log -Append -Encoding utf8
Get-Content data\health\discord.json -ErrorAction SilentlyContinue | Out-File $log -Append -Encoding utf8
try { $h = Invoke-RestMethod http://127.0.0.1:8100/chat/health -TimeoutSec 20; "chat health: $($h | ConvertTo-Json -Compress)" | Out-File $log -Append -Encoding utf8 } catch { "chat health ERROR $_" | Out-File $log -Append -Encoding utf8 }
"==== done $(Get-Date)" | Out-File $log -Append -Encoding utf8
