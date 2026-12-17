$ErrorActionPreference = 'SilentlyContinue'
$out = "$PSScriptRoot\..\..\data\logs\disk_report.txt"
function SizeGB($p) { $s = (Get-ChildItem -LiteralPath $p -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum; [math]::Round(($s/1GB),2) }
"==== Disk report $(Get-Date)" | Out-File $out -Encoding utf8
Get-PSDrive C | ForEach-Object { "C: free {0} GB, used {1} GB" -f [math]::Round($_.Free/1GB,1), [math]::Round($_.Used/1GB,1) } | Out-File $out -Append -Encoding utf8
$free=[math]::Round((Get-PSDrive C).Free/1GB,1)
if ($free -lt 20) { "WARNING: only $free GB free on C: (Luna needs 20+ GB headroom; Plex Sync / Docker / OpenClaw are the usual culprits)" | Out-File $out -Append -Encoding utf8; Add-Content "$PSScriptRoot\..\..\data\logs\luna.jsonl" ("{""ts"":""" + (Get-Date -Format o) + """,""level"":""WARNING"",""src"":""disk_report"",""msg"":""low disk: $free GB free""}") }
"" | Out-File $out -Append -Encoding utf8
foreach ($root in @("$env:LOCALAPPDATA", "$env:APPDATA", "$env:LOCALAPPDATA\Packages", "$env:LOCALAPPDATA\Programs")) {
  "---- $root" | Out-File $out -Append -Encoding utf8
  Get-ChildItem -LiteralPath $root -Directory -Force | ForEach-Object { [pscustomobject]@{GB=(SizeGB $_.FullName); Folder=$_.Name} } |
    Sort-Object GB -Descending | Select-Object -First 15 | Format-Table -AutoSize | Out-String | Out-File $out -Append -Encoding utf8
}
"---- known caches" | Out-File $out -Append -Encoding utf8
$known = @(
  "$env:LOCALAPPDATA\Temp", "$env:LOCALAPPDATA\pip\cache", "$env:LOCALAPPDATA\npm-cache", "$env:APPDATA\npm-cache",
  "$env:LOCALAPPDATA\Google\Chrome\User Data\Default\Cache", "$env:LOCALAPPDATA\Google\Chrome\User Data\Default\Code Cache",
  "$env:LOCALAPPDATA\Microsoft\Edge\User Data\Default\Cache", "$env:LOCALAPPDATA\Mozilla\Firefox\Profiles",
  "$env:LOCALAPPDATA\Docker", "$env:LOCALAPPDATA\Docker\wsl", "$env:LOCALAPPDATA\Packages\CanonicalGroupLimited*",
  "$env:LOCALAPPDATA\BlueStacks*", "$env:PROGRAMDATA\BlueStacks_nxt", "$env:LOCALAPPDATA\Programs\Ollama", "$env:USERPROFILE\.ollama",
  "$env:LOCALAPPDATA\Microsoft\WindowsApps", "$env:LOCALAPPDATA\CrashDumps", "$env:LOCALAPPDATA\NVIDIA\DXCache", "$env:LOCALAPPDATA\D3DSCache",
  "$env:APPDATA\Code\Cache", "$env:APPDATA\Code\CachedData", "$env:APPDATA\Code\User\workspaceStorage", "$env:USERPROFILE\.cache", "$env:USERPROFILE\.vscode\extensions",
  "$env:LOCALAPPDATA\Microsoft\Windows\INetCache", "$env:LOCALAPPDATA\Microsoft\Windows\Explorer", "$env:USERPROFILE\AppData\Local\Microsoft\Teams",
  "$env:LOCALAPPDATA\Discord", "$env:LOCALAPPDATA\Spotify", "$env:LOCALAPPDATA\Steam", "C:\Windows\Temp", "C:\Windows\SoftwareDistribution\Download",
  "C:\`$Recycle.Bin", "C:\hiberfil.sys", "C:\pagefile.sys", "C:\swapfile.sys"
)
foreach ($k in $known) { Get-Item -Path $k -Force -ErrorAction SilentlyContinue | ForEach-Object { if ($_.PSIsContainer) { "{0,8} GB  {1}" -f (SizeGB $_.FullName), $_.FullName } else { "{0,8} GB  {1}" -f [math]::Round($_.Length/1GB,2), $_.FullName } } | Out-File $out -Append -Encoding utf8 }
"---- WSL distros" | Out-File $out -Append -Encoding utf8
wsl.exe -l -v 2>$null | Out-String | Out-File $out -Append -Encoding utf8
Get-ChildItem "$env:LOCALAPPDATA\Packages" -Recurse -Filter ext4.vhdx -Force -ErrorAction SilentlyContinue | ForEach-Object { "{0,8} GB  {1}" -f [math]::Round($_.Length/1GB,2), $_.FullName } | Out-File $out -Append -Encoding utf8
Get-ChildItem "$env:LOCALAPPDATA\Docker" -Recurse -Filter *.vhdx -Force -ErrorAction SilentlyContinue | ForEach-Object { "{0,8} GB  {1}" -f [math]::Round($_.Length/1GB,2), $_.FullName } | Out-File $out -Append -Encoding utf8
"---- Downloads / Documents top files" | Out-File $out -Append -Encoding utf8
foreach ($d in @("$env:USERPROFILE\Downloads", "$env:USERPROFILE\Documents")) {
  "-- $d  total $(SizeGB $d) GB" | Out-File $out -Append -Encoding utf8
  Get-ChildItem -LiteralPath $d -Recurse -File -Force | Sort-Object Length -Descending | Select-Object -First 25 | ForEach-Object { "{0,8} MB  {1}  {2}" -f [math]::Round($_.Length/1MB,1), $_.LastWriteTime.ToString('yyyy-MM-dd'), $_.FullName.Replace($env:USERPROFILE,'~') } | Out-File $out -Append -Encoding utf8
}
"==== done" | Out-File $out -Append -Encoding utf8
