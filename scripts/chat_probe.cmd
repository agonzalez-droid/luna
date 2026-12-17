@echo off
cd /d C:\Users\agonz\Projects\luna
set LOG=data\logs\chat_probe.log
echo ==== probe %date% %time% >> %LOG%
powershell -NoProfile -Command "$t=Get-Date; $r=Invoke-RestMethod -Uri http://127.0.0.1:8100/chat -Method Post -ContentType 'application/json' -Body '{\"text\":\"What day is it today and what can you help me with? Keep it to two sentences.\",\"session\":\"probe\"}' -TimeoutSec 300; $ms=((Get-Date)-$t).TotalMilliseconds; Add-Content -Path '%LOG%' -Value ('route: '+$r.route+'  ms: '+[int]$ms); Add-Content -Path '%LOG%' -Value ('reply: '+$r.reply)" >> %LOG% 2>&1
powershell -NoProfile -Command "$t=Get-Date; $r=Invoke-RestMethod -Uri http://127.0.0.1:8100/chat -Method Post -ContentType 'application/json' -Body '{\"text\":\"Thanks. Now give me /status.\",\"session\":\"probe\"}' -TimeoutSec 300; $ms=((Get-Date)-$t).TotalMilliseconds; Add-Content -Path '%LOG%' -Value ('route2: '+$r.route+'  ms: '+[int]$ms); Add-Content -Path '%LOG%' -Value ('reply2: '+$r.reply)" >> %LOG% 2>&1
powershell -NoProfile -Command "$r=Invoke-RestMethod -Uri http://127.0.0.1:11434/api/ps; Add-Content -Path '%LOG%' -Value ('ps: '+($r | ConvertTo-Json -Compress -Depth 4))" >> %LOG% 2>&1
echo ==== done >> %LOG%
exit /b
