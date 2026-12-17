$ErrorActionPreference='SilentlyContinue'
$out="$PSScriptRoot\..\..\data\logs\crash_diag.txt"
"==== crash diagnostic $(Get-Date)" | Out-File $out -Encoding utf8
"-- uptime / last boot" | Out-File $out -Append -Encoding utf8
(Get-CimInstance Win32_OperatingSystem).LastBootUpTime | Out-File $out -Append -Encoding utf8
"-- machine" | Out-File $out -Append -Encoding utf8
Get-CimInstance Win32_ComputerSystem | Select-Object Manufacturer,Model,TotalPhysicalMemory | Format-List | Out-String | Out-File $out -Append -Encoding utf8
Get-CimInstance Win32_Processor | Select-Object Name,NumberOfCores,NumberOfLogicalProcessors | Format-List | Out-String | Out-File $out -Append -Encoding utf8
Get-CimInstance Win32_VideoController | Select-Object Name,DriverVersion,DriverDate,AdapterRAM | Format-List | Out-String | Out-File $out -Append -Encoding utf8
"-- unexpected shutdowns (Kernel-Power 41) last 7 days" | Out-File $out -Append -Encoding utf8
Get-WinEvent -FilterHashtable @{LogName='System'; Id=41; StartTime=(Get-Date).AddDays(-7)} | Select-Object TimeCreated, @{n='BugcheckCode';e={$_.Properties[0].Value}}, @{n='PowerButton';e={$_.Properties[7].Value}} | Format-Table -AutoSize | Out-String | Out-File $out -Append -Encoding utf8
"-- BugCheck (1001) records" | Out-File $out -Append -Encoding utf8
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-WER-SystemErrorReporting'; StartTime=(Get-Date).AddDays(-7)} | Select-Object TimeCreated, Message | Format-List | Out-String | Out-File $out -Append -Encoding utf8
"-- hardware errors (WHEA) last 7 days" | Out-File $out -Append -Encoding utf8
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-WHEA-Logger'; StartTime=(Get-Date).AddDays(-7)} | Select-Object TimeCreated, Id, Message | Format-List | Out-String | Out-File $out -Append -Encoding utf8
"-- display driver resets (4101) / disk (7,51,153) / ntfs (55,98) last 7 days" | Out-File $out -Append -Encoding utf8
Get-WinEvent -FilterHashtable @{LogName='System'; Id=4101,7,51,153,55,98,129; StartTime=(Get-Date).AddDays(-7)} | Select-Object TimeCreated, Id, ProviderName, @{n='Msg';e={$_.Message.Substring(0,[Math]::Min(160,$_.Message.Length))}} | Format-Table -Wrap | Out-String | Out-File $out -Append -Encoding utf8
"-- critical/error events in the 10 minutes before each unexpected shutdown" | Out-File $out -Append -Encoding utf8
$crashes = Get-WinEvent -FilterHashtable @{LogName='System'; Id=41; StartTime=(Get-Date).AddDays(-7)}
foreach ($c in $crashes) {
  "## crash at $($c.TimeCreated)" | Out-File $out -Append -Encoding utf8
  Get-WinEvent -FilterHashtable @{LogName='System'; Level=1,2; StartTime=$c.TimeCreated.AddMinutes(-15); EndTime=$c.TimeCreated} | Select-Object TimeCreated, Id, ProviderName, @{n='Msg';e={$_.Message.Substring(0,[Math]::Min(200,$_.Message.Length))}} | Format-Table -Wrap | Out-String | Out-File $out -Append -Encoding utf8
  Get-WinEvent -FilterHashtable @{LogName='Application'; Level=1,2; StartTime=$c.TimeCreated.AddMinutes(-15); EndTime=$c.TimeCreated} | Select-Object TimeCreated, Id, ProviderName, @{n='Msg';e={$_.Message.Substring(0,[Math]::Min(200,$_.Message.Length))}} | Format-Table -Wrap | Out-String | Out-File $out -Append -Encoding utf8
}
"-- minidumps" | Out-File $out -Append -Encoding utf8
Get-ChildItem C:\Windows\Minidump -ErrorAction SilentlyContinue | Select-Object Name, LastWriteTime, Length | Format-Table | Out-String | Out-File $out -Append -Encoding utf8
Get-Item C:\Windows\MEMORY.DMP -ErrorAction SilentlyContinue | Select-Object LastWriteTime, @{n='GB';e={[math]::Round($_.Length/1GB,2)}} | Format-Table | Out-String | Out-File $out -Append -Encoding utf8
"-- crash dump setting (0=none 1=complete 2=kernel 3=small 7=automatic)" | Out-File $out -Append -Encoding utf8
(Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl').CrashDumpEnabled | Out-File $out -Append -Encoding utf8
"-- pagefile" | Out-File $out -Append -Encoding utf8
Get-CimInstance Win32_PageFileUsage | Select-Object Name, AllocatedBaseSize, CurrentUsage, PeakUsage | Format-Table | Out-String | Out-File $out -Append -Encoding utf8
(Get-CimInstance Win32_ComputerSystem).AutomaticManagedPagefile | ForEach-Object { "AutomaticManagedPagefile=$_" } | Out-File $out -Append -Encoding utf8
"-- disk health" | Out-File $out -Append -Encoding utf8
Get-PhysicalDisk | Select-Object FriendlyName, MediaType, HealthStatus, OperationalStatus, @{n='GB';e={[math]::Round($_.Size/1GB)}} | Format-Table | Out-String | Out-File $out -Append -Encoding utf8
Get-PhysicalDisk | Get-StorageReliabilityCounter | Select-Object Temperature, Wear, ReadErrorsTotal, WriteErrorsTotal, PowerOnHours | Format-Table | Out-String | Out-File $out -Append -Encoding utf8
Get-PSDrive C | ForEach-Object { "C: free {0} GB" -f [math]::Round($_.Free/1GB,1) } | Out-File $out -Append -Encoding utf8
"-- memory diagnostic results" | Out-File $out -Append -Encoding utf8
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-MemoryDiagnostics-Results'} -MaxEvents 3 | Select-Object TimeCreated, Message | Format-List | Out-String | Out-File $out -Append -Encoding utf8
"-- thermal events" | Out-File $out -Append -Encoding utf8
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-Kernel-Processor-Power'; Id=37; StartTime=(Get-Date).AddDays(-7)} | Select-Object -First 5 TimeCreated, Message | Format-List | Out-String | Out-File $out -Append -Encoding utf8
"-- Windows Update install history (last 5)" | Out-File $out -Append -Encoding utf8
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-WindowsUpdateClient'; Id=19; StartTime=(Get-Date).AddDays(-14)} | Select-Object -First 5 TimeCreated, @{n='Msg';e={$_.Message.Substring(0,[Math]::Min(120,$_.Message.Length))}} | Format-Table -Wrap | Out-String | Out-File $out -Append -Encoding utf8
"-- running python/ollama/plex/docker/openclaw processes now" | Out-File $out -Append -Encoding utf8
Get-Process | Where-Object { $_.Name -match 'python|ollama|Plex|docker|openclaw|wsl|vmmem|BlueStacks|HD-Player' } | Select-Object Name, Id, @{n='MB';e={[math]::Round($_.WorkingSet64/1MB)}} | Sort-Object MB -Descending | Format-Table | Out-String | Out-File $out -Append -Encoding utf8
"-- Luna scheduled task" | Out-File $out -Append -Encoding utf8
Get-ScheduledTask -TaskName Luna | Select-Object TaskName, State | Format-Table | Out-String | Out-File $out -Append -Encoding utf8
"==== done" | Out-File $out -Append -Encoding utf8
