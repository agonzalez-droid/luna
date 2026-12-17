$ErrorActionPreference='SilentlyContinue'
$out="$PSScriptRoot\..\..\data\logs\plex_report.txt"
function SizeGB($p){ $s=(Get-ChildItem -LiteralPath $p -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum; [math]::Round(($s/1GB),2) }
"==== Plex $(Get-Date)" | Out-File $out -Encoding utf8
$plex="$env:LOCALAPPDATA\Plex"
Get-ChildItem -LiteralPath $plex -Directory -Force | ForEach-Object { "{0,8} GB  {1}" -f (SizeGB $_.FullName), $_.FullName.Replace($env:LOCALAPPDATA,'LOCAL') } | Out-File $out -Append -Encoding utf8
"-- depth 2" | Out-File $out -Append -Encoding utf8
Get-ChildItem -LiteralPath $plex -Directory -Force -Recurse -Depth 2 | ForEach-Object { [pscustomobject]@{GB=(SizeGB $_.FullName); P=$_.FullName.Replace($env:LOCALAPPDATA,'LOCAL')} } | Sort-Object GB -Descending | Select-Object -First 25 | ForEach-Object { "{0,8} GB  {1}" -f $_.GB, $_.P } | Out-File $out -Append -Encoding utf8
"-- largest files" | Out-File $out -Append -Encoding utf8
Get-ChildItem -LiteralPath $plex -Recurse -File -Force | Sort-Object Length -Descending | Select-Object -First 20 | ForEach-Object { "{0,8} MB  {1}  {2}" -f [math]::Round($_.Length/1MB,1), $_.LastWriteTime.ToString('yyyy-MM-dd'), $_.FullName.Replace($env:LOCALAPPDATA,'LOCAL') } | Out-File $out -Append -Encoding utf8
"-- file types" | Out-File $out -Append -Encoding utf8
Get-ChildItem -LiteralPath $plex -Recurse -File -Force | Group-Object Extension | ForEach-Object { [pscustomobject]@{GB=[math]::Round((($_.Group | Measure-Object Length -Sum).Sum)/1GB,2); N=$_.Count; Ext=$_.Name} } | Sort-Object GB -Descending | Select-Object -First 12 | ForEach-Object { "{0,8} GB {1,7} files  {2}" -f $_.GB, $_.N, $_.Ext } | Out-File $out -Append -Encoding utf8
"-- Plex running?" | Out-File $out -Append -Encoding utf8
Get-Process | Where-Object { $_.Name -like 'Plex*' } | Select-Object Name, Id | Out-String | Out-File $out -Append -Encoding utf8
"-- OpenClawTray" | Out-File $out -Append -Encoding utf8
Get-ChildItem -LiteralPath "$env:LOCALAPPDATA\OpenClawTray" -Directory -Force -Recurse -Depth 1 | ForEach-Object { [pscustomobject]@{GB=(SizeGB $_.FullName); P=$_.FullName.Replace($env:LOCALAPPDATA,'LOCAL')} } | Sort-Object GB -Descending | Select-Object -First 10 | ForEach-Object { "{0,8} GB  {1}" -f $_.GB, $_.P } | Out-File $out -Append -Encoding utf8
"-- Claude package" | Out-File $out -Append -Encoding utf8
Get-ChildItem -LiteralPath "$env:LOCALAPPDATA\Packages\Claude_pzs8sxrjxfjjc" -Directory -Force -Recurse -Depth 2 | ForEach-Object { [pscustomobject]@{GB=(SizeGB $_.FullName); P=$_.FullName.Replace($env:LOCALAPPDATA,'LOCAL')} } | Sort-Object GB -Descending | Select-Object -First 10 | ForEach-Object { "{0,8} GB  {1}" -f $_.GB, $_.P } | Out-File $out -Append -Encoding utf8
"==== done" | Out-File $out -Append -Encoding utf8
