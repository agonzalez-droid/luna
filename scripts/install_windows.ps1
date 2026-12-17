# Luna — one-time laptop setup (Windows). Run in PowerShell as Administrator.
#   Set-ExecutionPolicy -Scope Process Bypass; .\scripts\install_windows.ps1
# Does: keeps the laptop awake on AC, installs Ollama + a small model, creates a
# Scheduled Task that starts Luna at logon via WSL2 (if present) or native Python.

$ErrorActionPreference = "Continue"
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Write-Host "Luna root: $root"

# 1. Power: never sleep/hibernate on AC; lid close does nothing on AC.
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /change monitor-timeout-ac 10
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /setactive SCHEME_CURRENT
Write-Host "[ok] power settings: no sleep on AC, lid close ignored"

# 2. Ollama (free local model). Skips if present.
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
  Write-Host "Installing Ollama..."
  winget install -e --id Ollama.Ollama --accept-source-agreements --accept-package-agreements
}
try { ollama pull qwen2.5:7b } catch { Write-Host "[warn] ollama pull failed; run 'ollama pull qwen2.5:7b' later" }

# 3. Python deps (native). If you use WSL2 instead, run `pip install -r requirements.txt` there.
if (Get-Command python -ErrorAction SilentlyContinue) {
  python -m pip install -q -r "$root\requirements.txt"
  Write-Host "[ok] python deps"
}

# 4. Start-at-logon task. Prefers WSL2 if a distro exists; else native python.
$wsl = (wsl.exe -l -q 2>$null) -join ""
if ($wsl.Trim().Length -gt 0) {
  $wslRoot = (wsl.exe wslpath -a "$root").Trim()
  $action = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-e bash -lc 'cd $wslRoot && bash scripts/start_all.sh'"
} else {
  $action = New-ScheduledTaskAction -Execute "python" -Argument "`"$root\scripts\start_all.py`"" -WorkingDirectory $root
}
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
Register-ScheduledTask -TaskName "Luna" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "[ok] scheduled task 'Luna' runs at logon and restarts on failure"
Write-Host "Done. Next: copy .env.example to .env, fill keys, run: python scripts\sign_limits.py --name 'Your Name' --mode mock"
