# Coop plugin installer for Windows — adds the "Party" pane to the Hermes
# desktop app, pointed at THIS machine's own coopd. Run AFTER install.ps1.
#   powershell -ExecutionPolicy Bypass -File install-plugin.ps1
$ErrorActionPreference = "Stop"
$From = "https://raw.githubusercontent.com/aymensada/hermes-coop/main"

$Dir = "$env:USERPROFILE\.hermes-coop"
if (-not (Test-Path "$Dir\config.json")) { Write-Error "no config — run install.ps1 first" }
$cfg = Get-Content "$Dir\config.json" | ConvertFrom-Json
$Base = "http://$($cfg.bind):$($cfg.port)"
$Token = $cfg.local_token

$PluginDir = "$env:LOCALAPPDATA\hermes\desktop-plugins\coop"
New-Item -ItemType Directory -Force -Path $PluginDir | Out-Null

Write-Host "[1/2] fetching the Party pane template"
$tmp = "$env:TEMP\coop-plugin.template.js"
Invoke-WebRequest -UseBasicParsing "$From/coop-plugin.template.js" -OutFile $tmp
$src = (Get-Content $tmp -Raw).Replace("__BASE__", $Base).Replace("__TOKEN__", $Token)
if ($src -like "*__BASE__*" -or $src -like "*__TOKEN__*") { Write-Error "templating failed" }
$src | Out-File "$PluginDir\plugin.js" -Encoding utf8 -NoNewline
Remove-Item $tmp
Write-Host "  pane -> $Base | wrote $PluginDir\plugin.js"

Write-Host "[2/2] done. Open Hermes desktop -> Ctrl+K -> 'Reload desktop plugins'."
Write-Host "The Party icon appears in the status bar (lower bar)."
