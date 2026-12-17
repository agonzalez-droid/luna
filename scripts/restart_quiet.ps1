Set-Location C:\Users\agonz\Projects\luna
$log='data\logs\restart_quiet.txt'
"==== restart $(Get-Date)" | Out-File $log -Encoding utf8
Get-Process python -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 3
Start-Process -FilePath python -ArgumentList 'scripts\start_all.py' -WorkingDirectory 'C:\Users\agonz\Projects\luna' -WindowStyle Minimized
Start-Sleep 25
try { $h = Invoke-RestMethod http://127.0.0.1:8100/chat/health -TimeoutSec 20; "health: $($h | ConvertTo-Json -Compress)" | Out-File $log -Append -Encoding utf8 } catch { "health ERROR $_" | Out-File $log -Append -Encoding utf8 }
$t=Get-Date
try { $r = Invoke-RestMethod -Uri http://127.0.0.1:8100/chat -Method Post -ContentType 'application/json' -Body '{"text":"Hi Luna, are you up? One sentence.","session":"web"}' -TimeoutSec 300
  "secs=$([int]((Get-Date)-$t).TotalSeconds) route=$($r.route) reply: $($r.reply)" | Out-File $log -Append -Encoding utf8 } catch { "chat ERROR $_" | Out-File $log -Append -Encoding utf8 }
"==== done $(Get-Date)" | Out-File $log -Append -Encoding utf8
