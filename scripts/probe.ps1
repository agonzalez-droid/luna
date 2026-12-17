$ErrorActionPreference = 'Continue'
Set-Location C:\Users\agonz\Projects\luna
$log = 'data\logs\probe_result.txt'
"==== probe $(Get-Date)" | Out-File $log -Encoding utf8
function Ask($text, $tag) {
  $t = Get-Date
  try {
    $body = @{ text = $text; session = 'probe2' } | ConvertTo-Json -Compress
    $r = Invoke-RestMethod -Uri http://127.0.0.1:8100/chat -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 300
    $s = [int]((Get-Date) - $t).TotalSeconds
    "$tag route=$($r.route) secs=$s" | Out-File $log -Append -Encoding utf8
    "$tag reply: $($r.reply)" | Out-File $log -Append -Encoding utf8
  } catch { "$tag ERROR $_" | Out-File $log -Append -Encoding utf8 }
}
# restart Luna's processes
Get-Process python -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 3
Start-Process -FilePath python -ArgumentList 'scripts\start_all.py' -WorkingDirectory 'C:\Users\agonz\Projects\luna' -WindowStyle Minimized
Start-Sleep 25
try { $h = Invoke-RestMethod http://127.0.0.1:8100/chat/health -TimeoutSec 20; "health: $($h | ConvertTo-Json -Compress)" | Out-File $log -Append -Encoding utf8 } catch { "health ERROR $_" | Out-File $log -Append -Encoding utf8 }
Invoke-RestMethod -Uri http://127.0.0.1:8100/reset -Method Post -ContentType 'application/json' -Body '{"session":"probe2"}' | Out-Null
Ask 'Hi Luna. In one sentence, who are you?' 'A(cold)'
Ask 'Good. What is 17 times 23? Answer with just the number.' 'B(warm)'
Ask 'What is the status of your services right now?' 'C(tool)'
Ask 'Thanks. Summarize what we talked about in one line.' 'D(warm)'
$m = Get-CimInstance Win32_OperatingSystem
"ram_free_gb=$([math]::Round($m.FreePhysicalMemory/1MB,1))" | Out-File $log -Append -Encoding utf8
try { $ps = Invoke-RestMethod http://127.0.0.1:11434/api/ps; "ollama_ps: $($ps | ConvertTo-Json -Compress -Depth 4)" | Out-File $log -Append -Encoding utf8 } catch {}
"==== done $(Get-Date)" | Out-File $log -Append -Encoding utf8
