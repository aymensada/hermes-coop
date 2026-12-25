# Coop bootstrap for Windows peers.
#   powershell -ExecutionPolicy Bypass -File install.ps1 -From <inviter-ip> -Name <peer-name> [-Port 8130] [-JoinCode <CODE>]
# Installs to C:\Users\<you>\.hermes-coop, registers a Startup .vbs, starts coopd.
# NOTE: --join uses /invite/join; Windows python writes files with LF via this script.
param(
  [Parameter(Mandatory=$true)][string]$From,
  [Parameter(Mandatory=$true)][string]$Name,
  [int]$Port = 8130,
  [string]$JoinCode = ""
)
$ErrorActionPreference = "Stop"
$Py = "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe"
if (-not (Test-Path $Py)) { Write-Error "python3.13 not found at $Py — install via winget first"; }
$Dir = "$env:USERPROFILE\.hermes-coop"
New-Item -ItemType Directory -Force -Path "$Dir\secrets" | Out-Null

Write-Host "[1/4] fetching coopd"
Invoke-WebRequest -UseBasicParsing "http://${From}:${Port}/setup/coopd.py" -OutFile "$Dir\coopd.py"

if (-not (Test-Path "$Dir\config.json")) {
  Write-Host "[2/4] writing config"
  $Bind = (& tailscale ip -4 2>$null)
  if (-not $Bind) { $Bind = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object {$_.IPAddress -like "100.*"} | Select-Object -First 1).IPAddress }
  if (-not $Bind) { Write-Error "cannot detect Tailscale IP" }
  $Token = -join ((1..64) | ForEach-Object { "{0:x}" -f (Get-Random -Max 16) })
  @{ name = $Name; bind = $Bind; port = $Port; local_token = $Token;
     friends = @{}; settings = @{ presence_enabled = $true } } |
    ConvertTo-Json | Out-File "$Dir\config.json" -Encoding ascii -NoNewline
} else { Write-Host "[2/4] config exists — keeping" }

Write-Host "[3/4] startup entry (silent, survives reboots)"
$vbs = @'
Set sh = CreateObject("WScript.Shell")
sh.Run """C:\Users\admin\AppData\Local\Programs\Python\Python313\pythonw.exe"" ""C:\Users\admin\.hermes-coop\coopd.py"" --config ""C:\Users\admin\.hermes-coop\config.json""", 0, False
'@
# rewrite with the ACTUAL user profile path (the heredoc above hardcodes admin)
$vbs = $vbs.Replace("C:\Users\admin", $env:USERPROFILE)
$vbs | Out-File "$Dir\start-coopd.vbs" -Encoding ascii
$startup = [Environment]::GetFolderPath("Startup")
Copy-Item "$Dir\start-coopd.vbs" "$startup\start-coopd.vbs" -Force
# stop any old instance, start fresh
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -like "*coopd*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Process $Py.Replace("python.exe","pythonw.exe") -ArgumentList "`"$Dir\coopd.py`" --config `"$Dir\config.json`""
Start-Sleep -Seconds 5

Write-Host "[4/4] verifying"
$Bind = (Get-Content "$Dir\config.json" | ConvertFrom-Json).bind
$LocalToken = (Get-Content "$Dir\config.json" | ConvertFrom-Json).local_token
(Invoke-WebRequest -UseBasicParsing -Headers @{ Authorization = "Bearer $LocalToken" } `
  -Uri "http://${Bind}:$Port/ping").Content

if ($JoinCode -ne "") {
  $LocalToken = (Get-Content "$Dir\config.json" | ConvertFrom-Json).local_token
  $body = @{ code = $JoinCode } | ConvertTo-Json
  $r = Invoke-WebRequest -UseBasicParsing -Method Post -ContentType "application/json" `
        -Headers @{ Authorization = "Bearer $LocalToken" } `
        -Uri "http://${Bind}:$Port/invite/join" -Body $body
  Write-Host "joined $From — two-way hello verified"
  $r.Content
} else {
  Write-Host "no -JoinCode given. Later:"
  Write-Host '  Invoke-WebRequest -Method Post -ContentType "application/json" -Uri "http://127.0.0.1:'$Port'/invite/join" -Body ''{"code":"<CODE>"}'' '
}
Write-Host "done. peer '$Name' is live."
