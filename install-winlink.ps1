#Requires -Version 5.1
$ErrorActionPreference = "Stop"

Write-Host "==============================================" -ForegroundColor Cyan
Write-Host "  WinLink Installer (HA MQTT + Tray Sliders)  " -ForegroundColor Cyan
Write-Host "==============================================" -ForegroundColor Cyan

$installDir = Join-Path $env:USERPROFILE "winlink"
New-Item -ItemType Directory -Force -Path $installDir | Out-Null
$dstScript = Join-Path $installDir "winlink.py"
$srcScript = if ($PSScriptRoot) { Join-Path $PSScriptRoot "winlink.py" } else { "" }
if ($srcScript -and (Test-Path $srcScript)) {
    Copy-Item -Path $srcScript -Destination $dstScript -Force
} else {
    Write-Host "[0/6] Pobieranie winlink.py z GitHub..." -ForegroundColor Yellow
    Invoke-WebRequest -Uri "https://raw.githubusercontent.com/mocher512/winlink/main/winlink.py" -OutFile $dstScript -UseBasicParsing
}

# 1. Verify or install Python 3.11+ via winget
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) {
    Write-Host "[1/5] Instalacja Python 3.11 przez winget..." -ForegroundColor Yellow
    winget install --id Python.Python.3.11 -e --source winget --accept-package-agreements --accept-source-agreements
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pyCmd) {
        Write-Error "Zainstaluj Python 3.11+ i uruchom instalator ponownie."
        exit 1
    }
}
Write-Host "[1/5] Python OK: $($pyCmd.Source)" -ForegroundColor Green

# 2. Stop previous WinLink instance if running
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" |
    Where-Object { $_.CommandLine -like '*winlink*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

# 3. Create isolated venv
$venvDir = Join-Path $installDir ".venv"
if (-not (Test-Path (Join-Path $venvDir "Scripts\python.exe"))) {
    Write-Host "[2/5] Tworzenie środowiska Python (.venv)..." -ForegroundColor Yellow
    python -m venv $venvDir
}

Write-Host "[3/5] Instalacja zależności (paho-mqtt, pycaw, DDC/CI, pystray, Pillow, psutil)..." -ForegroundColor Yellow
& (Join-Path $venvDir "Scripts\pip.exe") install --quiet --upgrade paho-mqtt pycaw comtypes screen-brightness-control psutil pywin32 pystray Pillow

# 4. MQTT configuration
$cfgPath = Join-Path $installDir "config.json"
$defaultHost = "192.168.1.70"
$defaultPort = "1883"
$defaultUser = "mqtt"

$mqttHost = Read-Host "Adres brokera MQTT [$defaultHost]"
if ([string]::IsNullOrWhiteSpace($mqttHost)) { $mqttHost = $defaultHost }
$mqttPort = Read-Host "Port MQTT [$defaultPort]"
if ([string]::IsNullOrWhiteSpace($mqttPort)) { $mqttPort = $defaultPort }
$mqttUser = Read-Host "Użytkownik MQTT [$defaultUser]"
if ([string]::IsNullOrWhiteSpace($mqttUser)) { $mqttUser = $defaultUser }
$secPass = Read-Host "Hasło MQTT" -AsSecureString
$bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secPass)
$mqttPass = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
[System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)

$cfgObj = @{
    host = $mqttHost
    port = [int]$mqttPort
    user = $mqttUser
    password = $mqttPass
} | ConvertTo-Json
[System.IO.File]::WriteAllText($cfgPath, $cfgObj, [System.Text.UTF8Encoding]::new($false))
Write-Host "[4/6] Zapisano konfigurację w $cfgPath" -ForegroundColor Green

# 5. Optional/Auto LibreHardwareMonitor for CPU/GPU/Disk Temp, Fan RPM & CPU Power (W) on AC!
Write-Host "[5/6] Sprawdzanie LibreHardwareMonitor (temperatury, wentylator, moc CPU)..." -ForegroundColor Yellow
$lhmFound = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\*LibreHardwareMonitor*", "$env:ProgramFiles\LibreHardwareMonitor*", "$env:LOCALAPPDATA\Programs\LibreHardwareMonitor*" -Filter "LibreHardwareMonitor.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $lhmFound) {
    Write-Host "Instalowanie LibreHardwareMonitor przez winget..." -ForegroundColor Yellow
    winget install --id LibreHardwareMonitor.LibreHardwareMonitor --silent --accept-package-agreements --accept-source-agreements 2>$null
    $lhmFound = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\*LibreHardwareMonitor*", "$env:ProgramFiles\LibreHardwareMonitor*" -Filter "LibreHardwareMonitor.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
}
if ($lhmFound) {
    $lhmCfg = Join-Path $lhmFound.DirectoryName "LibreHardwareMonitor.config"
    if (-not (Test-Path $lhmCfg)) {
        @'
<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <appSettings>
    <add key="minTrayMenuItem" value="true" />
    <add key="startMinMenuItem" value="true" />
    <add key="startupMenuItem" value="true" />
    <add key="runWebServerMenuItem" value="true" />
    <add key="listenerPort" value="8085" />
  </appSettings>
</configuration>
'@ | Set-Content -Path $lhmCfg -Encoding UTF8
    }
    Write-Host "LibreHardwareMonitor gotowy ($($lhmFound.FullName)) — serwer JSON na porcie 8085." -ForegroundColor Green
}

# 6. Create Startup & Desktop shortcuts & launch detached via Explorer
$wsh = New-Object -ComObject WScript.Shell
$startup = [Environment]::GetFolderPath('Startup')
$desktop = [Environment]::GetFolderPath('Desktop')

foreach ($dir in @($startup, $desktop)) {
    $p = Join-Path $dir 'WinLink.lnk'
    $s = $wsh.CreateShortcut($p)
    $s.TargetPath = Join-Path $venvDir 'Scripts\pythonw.exe'
    $s.Arguments = "`"$(Join-Path $installDir 'winlink.py')`""
    $s.WorkingDirectory = $installDir
    $s.Description = 'WinLink Tray & Home Assistant Agent'
    $s.IconLocation = "$env:SystemRoot\System32\shell32.dll,21"
    $s.WindowStyle = 7
    $s.Save()
}
$lnkPath = Join-Path $startup 'WinLink.lnk'

Write-Host "[5/5] Uruchamianie WinLink w zasobniku systemowym..." -ForegroundColor Yellow
explorer.exe $lnkPath
Start-Sleep -Seconds 3

Write-Host ""
Write-Host "GOTOWE! WinLink działa w zasobniku (sprawdź strzałkę '^' obok zegara i przeciągnij ikonę z liczbą jasności na pasek zadań)." -ForegroundColor Green
Write-Host "Nowe urządzenie pojawi się automatycznie w Home Assistant jako: $env:COMPUTERNAME WinLink" -ForegroundColor Cyan
