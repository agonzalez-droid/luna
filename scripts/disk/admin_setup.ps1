# Runs elevated (one UAC prompt). Three things only Administrator can do:
#  1. Firewall: let WSL2 (172.16.0.0/12, the private range WSL uses) reach Luna's services 8100-8105.
#     Scoped to that range only; nothing is opened to the internet. The Risk Officer (8104) is
#     excluded: it stays loopback-only.
#  2. Scheduled task "Luna": start the services at logon, restart on failure.
#  3. Power: never sleep on AC; lid close does nothing.
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$log = Join-Path $root 'data\logs\admin_setup.txt'
"==== admin_setup $(Get-Date)" | Out-File $log -Encoding utf8
try {
  Remove-NetFirewallRule -DisplayName 'Luna services (WSL only)' -ErrorAction SilentlyContinue
  New-NetFirewallRule -DisplayName 'Luna services (WSL only)' -Direction Inbound -Protocol TCP -LocalPort 8100,8101,8102,8103,8105 -RemoteAddress 172.16.0.0/12 -Action Allow -Profile Any | Out-Null
  "[ok] firewall rule: TCP 8100-8103,8105 from 172.16.0.0/12 (WSL)" | Out-File $log -Append -Encoding utf8
} catch { "[x] firewall: $_" | Out-File $log -Append -Encoding utf8 }
try {
  $a = New-ScheduledTaskAction -Execute 'python' -Argument ('"' + (Join-Path $root 'scripts\start_all.py') + '"') -WorkingDirectory $root
  $t = New-ScheduledTaskTrigger -AtLogOn
  $s = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
  Register-ScheduledTask -TaskName 'Luna' -Action $a -Trigger $t -Settings $s -Force | Out-Null
  "[ok] scheduled task Luna: $((Get-ScheduledTask -TaskName Luna).State)" | Out-File $log -Append -Encoding utf8
} catch { "[x] scheduled task: $_" | Out-File $log -Append -Encoding utf8 }
try {
  powercfg /change standby-timeout-ac 0; powercfg /change hibernate-timeout-ac 0
  powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0; powercfg /setactive SCHEME_CURRENT
  "[ok] power: no sleep on AC, lid ignored" | Out-File $log -Append -Encoding utf8
} catch { "[x] power: $_" | Out-File $log -Append -Encoding utf8 }
"==== done" | Out-File $log -Append -Encoding utf8
