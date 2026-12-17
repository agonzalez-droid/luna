# Clears only regenerable caches. Nothing of Andres's own data is touched.
$ErrorActionPreference='SilentlyContinue'
$out="$PSScriptRoot\..\..\data\logs\cleanup.txt"
$before=(Get-PSDrive C).Free
"==== cleanup $(Get-Date)  free before: $([math]::Round($before/1GB,2)) GB" | Out-File $out -Encoding utf8
function Nuke($p,$label){ if(Test-Path $p){ $s=(Get-ChildItem -LiteralPath $p -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum; Remove-Item -LiteralPath $p -Recurse -Force -ErrorAction SilentlyContinue; "{0,8:N0} MB  {1}" -f ($s/1MB), $label | Out-File $out -Append -Encoding utf8 } }
function NukeContents($p,$label){ if(Test-Path $p){ $s=(Get-ChildItem -LiteralPath $p -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum; Get-ChildItem -LiteralPath $p -Force -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue; "{0,8:N0} MB  {1}" -f ($s/1MB), $label | Out-File $out -Append -Encoding utf8 } }
# package manager caches (tools regenerate on demand)
python -m pip cache purge 2>&1 | Out-Null; "pip cache purge" | Out-File $out -Append -Encoding utf8
NukeContents "$env:LOCALAPPDATA\pip\cache" "pip cache dir"
NukeContents "$env:LOCALAPPDATA\npm-cache" "npm cache (local)"
NukeContents "$env:APPDATA\npm-cache" "npm cache (roaming)"
NukeContents "$env:LOCALAPPDATA\ms-playwright" "playwright browsers (reinstalls on demand)"
# temp
NukeContents "$env:LOCALAPPDATA\Temp" "user Temp"
NukeContents "$env:LOCALAPPDATA\CrashDumps" "crash dumps"
NukeContents "$env:LOCALAPPDATA\D3DSCache" "DirectX shader cache"
NukeContents "$env:LOCALAPPDATA\NVIDIA\DXCache" "NVIDIA shader cache"
# browser caches (sign-ins untouched: only Cache/Code Cache/GPUCache)
foreach($b in @("$env:LOCALAPPDATA\Google\Chrome\User Data","$env:LOCALAPPDATA\Microsoft\Edge\User Data")){ Get-ChildItem $b -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -eq 'Default' -or $_.Name -like 'Profile*' } | ForEach-Object { foreach($c in @('Cache','Code Cache','GPUCache','Service Worker\CacheStorage')){ NukeContents (Join-Path $_.FullName $c) "$($_.Parent.Parent.Name) $($_.Name) $c" } } }
Get-ChildItem "$env:LOCALAPPDATA\Mozilla\Firefox\Profiles" -Directory -ErrorAction SilentlyContinue | ForEach-Object { NukeContents (Join-Path $_.FullName 'cache2') "Firefox $($_.Name) cache2" }
# plex: update installers + web cache only (NOT the Sync folder with the movies)
NukeContents "$env:LOCALAPPDATA\Plex\cache\updates" "Plex update installers"
NukeContents "$env:LOCALAPPDATA\Plex\cache\QtWebEngine" "Plex web cache"
NukeContents "$env:LOCALAPPDATA\Plex\Plex Media Server\Cache\Transcode" "Plex transcode cache"
# vs code
NukeContents "$env:APPDATA\Code\Cache" "VS Code cache"
NukeContents "$env:APPDATA\Code\CachedData" "VS Code cached data"
NukeContents "$env:APPDATA\Code\CachedExtensionVSIXs" "VS Code cached VSIX"
# zoom
NukeContents "$env:APPDATA\Zoom\data\VideoFaceTracker" "Zoom face tracker models"
NukeContents "$env:APPDATA\Zoom\logs" "Zoom logs"
# windows update download cache (needs admin; silently skipped if not)
NukeContents "C:\Windows\SoftwareDistribution\Download" "Windows Update download cache (admin only)"
# docker: reclaim unused build cache only (keeps images & containers)
if (Get-Command docker -ErrorAction SilentlyContinue) { docker builder prune -af 2>&1 | Select-String 'reclaimed' | Out-String | Out-File $out -Append -Encoding utf8 }
$after=(Get-PSDrive C).Free
"==== free after: $([math]::Round($after/1GB,2)) GB   freed: $([math]::Round(($after-$before)/1GB,2)) GB" | Out-File $out -Append -Encoding utf8
