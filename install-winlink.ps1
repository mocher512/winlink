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

function Find-RealPython {
    $candidates = @()
    foreach ($cmd in (Get-Command python -All -ErrorAction SilentlyContinue)) {
        if ($cmd.Source -and ($cmd.Source -notlike "*\WindowsApps\*")) {
            $candidates += $cmd.Source
        }
    }
    foreach ($glob in @(
        "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe",
        "$env:ProgramFiles\Python3*\python.exe",
        "C:\Python3*\python.exe"
    )) {
        Get-Item $glob -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object {
            $candidates += $_.FullName
        }
    }
    foreach ($exe in ($candidates | Select-Object -Unique)) {
        if (-not (Test-Path $exe)) { continue }
        try {
            $ver = & $exe -c "import sys; print(sys.version_info.major)" 2>$null
            if ($LASTEXITCODE -eq 0 -and "$ver".Trim() -eq "3") {
                return $exe
            }
        } catch {}
    }
    return $null
}

# 1. Verify or install real Python 3.11+ via winget (ignoring WindowsApps Store stub)
$realPython = Find-RealPython
if (-not $realPython) {
    Write-Host "[1/6] Instalacja Python 3.11 przez winget (może potrwać ~1 min)..." -ForegroundColor Yellow
    winget install --id Python.Python.3.11 -e --source winget --accept-package-agreements --accept-source-agreements
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
    Start-Sleep -Seconds 2
    $realPython = Find-RealPython
    if (-not $realPython) {
        Write-Error "Nie udało się automatycznie znaleźć Pythona 3.11+. Zainstaluj go z python.org i uruchom instalator ponownie."
        return
    }
}
Write-Host "[1/6] Python OK: $realPython" -ForegroundColor Green

# 2. Stop previous WinLink instance if running
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*winlink*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

# 3. Create isolated venv using the verified real Python
$venvDir = Join-Path $installDir ".venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "[2/6] Tworzenie środowiska Python (.venv)..." -ForegroundColor Yellow
    & $realPython -m venv $venvDir
    if (-not (Test-Path $venvPy)) {
        Write-Error "Nie udało się utworzyć środowiska .venv!"
        return
    }
}

Write-Host "[3/6] Instalacja zależności (paho-mqtt, pycaw, DDC/CI, pystray, Pillow, psutil)..." -ForegroundColor Yellow
& $venvPy -m pip install --quiet --upgrade paho-mqtt pycaw comtypes screen-brightness-control psutil pywin32 pystray Pillow

# 4. MQTT configuration
$cfgPath = Join-Path $installDir "config.json"
$defaultHost = "homeassistant.local"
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

# 5. Optional/Auto LibreHardwareMonitor for CPU/GPU/Disk Temp, Fan RPM & CPU Power (W) on AC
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

Write-Host "[6/6] Uruchamianie WinLink w zasobniku systemowym..." -ForegroundColor Yellow
explorer.exe $lnkPath
Start-Sleep -Seconds 3
Write-Host "GOTOWE! Sprawdź ikonę jasności WinLink obok zegara (możesz ją przeciągnąć z ^ na pasek zadań)." -ForegroundColor Green
