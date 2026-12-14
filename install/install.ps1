# CCTV Bridge installer for Windows 10 / 11 / Server 2016+ (64-bit). Open source (Apache-2.0).
# Run in PowerShell as Administrator (the portal shows the exact one-line command):
#   iex ((New-Object Net.WebClient).DownloadString('<portal>/api/bridge/install.ps1?code=123456'))
# Remove:  & "$env:ProgramFiles\CCTVBridge\uninstall.ps1"
#
# What it does: puts a private Python (official python.org build, checksum checked) in Program Files\CCTVBridge,
# downloads the bridge release and checks its signature + SHA-256, and registers a Windows scheduled task that
# runs the bridge at boot as SYSTEM and restarts it if it stops. Only outgoing HTTPS - nothing opened on the router.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Server = "__SERVER_URL__"
$Code = "__PAIR_CODE__"
$SigningPub = "__SIGNING_PUB__"
$PyVersion = "3.12.8"
$PySha256 = "8d3f33be9eb810f23c102f08475af2854e50484b8e4e06275e937be61ce3d2fb"
$App = Join-Path $env:ProgramFiles "CCTVBridge"
$Data = Join-Path $env:ProgramData "CCTVBridge"
$Task = "CCTV Bridge"

function Say($m) { Write-Host "==> $m" -ForegroundColor Yellow }
function Die($m) { Write-Host "Error: $m" -ForegroundColor Red; throw $m }

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Die "Open PowerShell with 'Run as administrator' and paste the command again." }
if (-not [Environment]::Is64BitOperatingSystem) { Die "64-bit Windows is needed." }

New-Item -ItemType Directory -Force -Path $App, "$App\versions", $Data | Out-Null
$tmp = Join-Path $env:TEMP ("cctvbridge-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null

try {
  # ------------------------------------------------------------ private Python
  $py = "$App\python\python.exe"
  if (-not (Test-Path $py)) {
    Say "Downloading Python $PyVersion (python.org)"
    $zip = "$tmp\python.zip"
    Invoke-WebRequest "https://www.python.org/ftp/python/$PyVersion/python-$PyVersion-embed-amd64.zip" -OutFile $zip -UseBasicParsing
    if ((Get-FileHash $zip -Algorithm SHA256).Hash.ToLower() -ne $PySha256) { Die "Python download checksum mismatch - not installed." }
    Expand-Archive $zip -DestinationPath "$App\python" -Force
    $pth = Get-ChildItem "$App\python\python*._pth" | Select-Object -First 1
    (Get-Content $pth.FullName) -replace '^#\s*import site', 'import site' | Set-Content $pth.FullName -Encoding ascii
    Add-Content $pth.FullName "Lib\site-packages"
    Say "Installing pip"
    Invoke-WebRequest "https://bootstrap.pypa.io/get-pip.py" -OutFile "$tmp\get-pip.py" -UseBasicParsing
    & $py "$tmp\get-pip.py" --no-warn-script-location -q
    if ($LASTEXITCODE -ne 0) { Die "pip could not be installed" }
  }
  Say "Installing packages (OpenCV, requests, cryptography, psutil)"
  & $py -m pip install -q --no-warn-script-location --upgrade "opencv-python-headless>=4.8" "numpy>=1.24" "requests>=2.31" "cryptography>=41" "psutil>=5.9"
  if ($LASTEXITCODE -ne 0) { Die "package install failed" }
  # The embedded Python ignores PYTHONPATH (it has a ._pth file); this .pth line makes it use PYTHONPATH again,
  # which the launcher and cctv-bridge.cmd set to the active version folder.
  Set-Content "$App\python\Lib\site-packages\cctvbridge-path.pth" `
    "import os, sys; sys.path[0:0] = [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p and p not in sys.path]" -Encoding ascii

  # ------------------------------------------------------------ release (signed)
  Say "Downloading the bridge from $Server"
  $rel = Invoke-RestMethod "$Server/api/bridge/releases" -UseBasicParsing
  $ver = $rel.releases.stable.version
  Invoke-WebRequest "$Server/api/bridge/download/cctvbridge-$ver.json" -OutFile "$tmp\manifest.json" -UseBasicParsing
  Invoke-WebRequest "$Server/api/bridge/download/cctvbridge-$ver.zip" -OutFile "$tmp\pkg.zip" -UseBasicParsing
  $check = @'
import base64, hashlib, json, sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
m, pkg, pub, ver = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3], sys.argv[4]
d = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
data = json.dumps(m["doc"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
Ed25519PublicKey.from_public_bytes(d(pub)).verify(d(m["sig"]), data)
assert m["doc"]["version"] == ver, "version mismatch"
assert hashlib.sha256(open(pkg, "rb").read()).hexdigest() == m["doc"]["sha256"], "checksum mismatch"
print("Signature and checksum OK")
'@
  Set-Content "$tmp\check.py" $check -Encoding ascii
  & $py "$tmp\check.py" "$tmp\manifest.json" "$tmp\pkg.zip" $SigningPub $ver
  if ($LASTEXITCODE -ne 0) { Die "The download is not signed by the portal - not installed." }
  $vdir = "$App\versions\$ver"
  if (Test-Path $vdir) { Remove-Item $vdir -Recurse -Force }
  Expand-Archive "$tmp\pkg.zip" -DestinationPath $vdir -Force
  Copy-Item "$vdir\launcher.py" "$App\launcher.py" -Force
  if (Test-Path "$App\current") { Copy-Item "$App\current" "$App\previous" -Force }
  Set-Content "$App\current" $ver -NoNewline -Encoding ascii
  if (-not (Test-Path "$Data\identity.json")) { Set-Content "$Data\identity.json" ("{""server"": ""$Server""}") -Encoding ascii }

  # data folder: only SYSTEM and Administrators (pairing token + keys live here)
  icacls $Data /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" | Out-Null

  # command line helper
  @"
@echo off
set /p V=<"$App\current"
set PYTHONPATH=$App\versions\%V%
"$py" -m cctvbridge %*
"@ | Set-Content "$App\cctv-bridge.cmd" -Encoding ascii
  $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
  if ($machinePath -notlike "*$App*") { [Environment]::SetEnvironmentVariable("Path", "$machinePath;$App", "Machine") }

  # uninstaller
  @"
`$ErrorActionPreference = 'SilentlyContinue'
Stop-ScheduledTask -TaskName '$Task'; Unregister-ScheduledTask -TaskName '$Task' -Confirm:`$false
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { `$_.CommandLine -like '*CCTVBridge*' } | ForEach-Object { Stop-Process -Id `$_.ProcessId -Force }
# cctv-lid-restore: put back the lid-close action (on charger) that CCTV Bridge changed (battery settings untouched)
`$lg = '$Data\lid_guard.json'
if (Test-Path `$lg) {
  # the bridge itself runs as pythonw.exe: stopped first, or it would set the lid action again
  Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object { `$_.CommandLine -like '*CCTVBridge*' } | ForEach-Object { Stop-Process -Id `$_.ProcessId -Force }
  Start-Sleep 2
  try {
    `$j = Get-Content `$lg -Raw | ConvertFrom-Json
    foreach (`$p in `$j.schemes.PSObject.Properties) { powercfg /setacvalueindex `$p.Name SUB_BUTTONS LIDACTION ([int]`$p.Value) | Out-Null }
    powercfg /setactive SCHEME_CURRENT | Out-Null
    Remove-Item `$lg -Force
  } catch {}
}
Start-Sleep 3
foreach (`$i in 1..5) { Remove-Item '$App' -Recurse -Force; if (-not (Test-Path '$App')) { break }; Start-Sleep 3 }
Remove-Item "`$env:ProgramData\Microsoft\Windows\Start Menu\Programs\CCTV Bridge.url" -Force
Write-Host 'CCTV Bridge removed. Its data (pairing, log) is in $Data - delete that folder to remove it too.'
Write-Host 'Also remove the bridge in the portal (Bridges -> Remove).'
"@ | Set-Content "$App\uninstall.ps1" -Encoding utf8

  # ------------------------------------------------------------ pair + service
  if ($Code) {
    Say "Pairing with code $Code"
    $env:PYTHONPATH = $vdir
    & $py -m cctvbridge pair $Code --server $Server
    if ($LASTEXITCODE -ne 0) { Write-Host "Pairing failed - the bridge will show a code to type in the portal instead." }
    Remove-Item Env:PYTHONPATH
  }
  $action = New-ScheduledTaskAction -Execute "$App\python\pythonw.exe" -Argument "`"$App\launcher.py`"" -WorkingDirectory $App
  $trigger = New-ScheduledTaskTrigger -AtStartup
  $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
              -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
  $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
  Stop-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
  Register-ScheduledTask -TaskName $Task -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "CCTV Bridge: sends this network's cameras to the CCTV portal (open source)." -Force | Out-Null
  Start-ScheduledTask -TaskName $Task

  # Start menu entry -> local status page
  Set-Content "$env:ProgramData\Microsoft\Windows\Start Menu\Programs\CCTV Bridge.url" "[InternetShortcut]`r`nURL=http://localhost:47652/" -Encoding ascii

  Say "CCTV Bridge $ver is installed and running (starts with Windows)."
  Start-Sleep 8
  & "$App\cctv-bridge.cmd" status
  Write-Host ""
  Write-Host "  Status page:  http://localhost:47652   (Start menu -> CCTV Bridge)"
  Write-Host "  Remove:       & '$App\uninstall.ps1'"
  Start-Process "http://localhost:47652/"
}
finally {
  Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
