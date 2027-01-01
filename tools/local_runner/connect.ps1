# Connects this Windows laptop to QTXpert for all projects of one user.
#
# The file that QTXpert's "Connect local phone" button creates runs this script.
# It installs what Android testing needs and the laptop does not have, connects
# the laptop, and starts the runner now and whenever the user signs in to
# Windows. Everything goes into %LOCALAPPDATA%\QTXpert; no administrator rights.
param(
    [Parameter(Mandatory)][string]$SiteUrl,
    [Parameter(Mandatory)][string]$ApiUrl,
    # Install every tool, even if the laptop already has it.
    [switch]$OwnTools
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"  # The progress bar makes downloads many times slower.
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
Add-Type -AssemblyName System.IO.Compression.FileSystem

foreach ($address in @($SiteUrl, $ApiUrl)) {
    $uri = [Uri]$address
    if ($uri.Scheme -ne "https" -and $uri.Host -notin @("localhost", "127.0.0.1")) { throw "QTXpert must be reached over HTTPS." }
}

$root = Join-Path $env:LOCALAPPDATA "QTXpert"
$runnerDir = Join-Path $root "runner"
$toolsDir = Join-Path $root "tools"
$appiumDir = Join-Path $root "android-runner"
$appiumEntry = Join-Path $appiumDir "node_modules\appium\build\lib\main.js"
$runnerPython = Join-Path $runnerDir ".venv\Scripts\python.exe"
$agent = Join-Path $runnerDir "agent.py"
New-Item -ItemType Directory -Force -Path $runnerDir, $toolsDir | Out-Null

function Install-Archive {
    # Unpacks one folder of a checked download to tools\<Name>.
    param([string]$Name, [string]$Url, [string]$Sha256, [string]$Folder)
    $target = Join-Path $toolsDir $Name
    $work = Join-Path $toolsDir "new"
    if (Test-Path -LiteralPath $work) { Remove-Item -LiteralPath $work -Recurse -Force }
    New-Item -ItemType Directory -Path $work | Out-Null
    $archive = Join-Path $work "a.zip"
    Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $archive
    # Get-FileHash is missing when PowerShell 7 started this window.
    $stream = [IO.File]::OpenRead($archive)
    try { $hash = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($stream)) -replace "-" } finally { $stream.Dispose() }
    if ($hash -ne $Sha256) { throw "The download of $Name was damaged. Open the QTXpert file again." }
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, (Join-Path $work "x"))
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
    if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
    Move-Item -LiteralPath (Join-Path $work "x\$Folder") -Destination $target
    Remove-Item -LiteralPath $work -Recurse -Force
}

function Get-CommandOutput {
    # Windows PowerShell turns a program's error output into a script error.
    param([string]$Program, [string[]]$Arguments)
    $ErrorActionPreference = "Continue"
    try { $output = & $Program @Arguments 2>$null } catch { return "" }
    if ($LASTEXITCODE -ne 0) { return "" }
    return ($output -join "").Trim()
}

Write-Host "Connecting this laptop to QTXpert. Please keep this window open."
Write-Host "1 of 4  Getting the QTXpert runner"
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
    Where-Object { $_.CommandLine -and $_.CommandLine.Contains($agent) } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
foreach ($file in @("agent.py", "autopilot_android.py", "requirements.txt", "start.ps1")) {
    Invoke-WebRequest -UseBasicParsing -Uri "$($SiteUrl.TrimEnd('/'))/laptop/$file" -OutFile (Join-Path $runnerDir $file)
}

if (-not (Test-Path -LiteralPath $runnerPython)) {
    $python = ""
    if (-not $OwnTools) {
        $probe = "import sys; print(sys.executable if sys.version_info >= (3, 10) else '')"
        foreach ($candidate in @(@("py", "-3"), @("python"))) {
            $found = Get-CommandOutput $candidate[0] (@($candidate | Select-Object -Skip 1) + @("-c", $probe))
            if ($found -and (Test-Path -LiteralPath $found)) { $python = $found; break }
        }
    }
    if (-not $python) {
        Install-Archive "python" "https://api.nuget.org/v3-flatcontainer/python/3.12.10/python.3.12.10.nupkg" "0eb85c2dfccccf1b17352de4c397f69194035b7d37149eacc16f1147d93de3b8" "tools"
        $python = Join-Path $toolsDir "python\python.exe"
    }
    & $python -m venv (Join-Path $runnerDir ".venv")
    if ($LASTEXITCODE -ne 0) { throw "Python could not be prepared." }
}
& $runnerPython -m pip install --isolated --disable-pip-version-check --quiet --timeout 30 --retries 3 -r (Join-Path $runnerDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "The runner's Python packages could not be downloaded. Check the internet connection." }

Write-Host "2 of 4  Connecting the laptop to your QTXpert account"
if ($env:QTXPERT_CODE) {
    & $runnerPython $agent pair --replace --api-url $ApiUrl
    if ($LASTEXITCODE -ne 0) { throw "QTXpert did not accept this file. It works once, for 20 minutes. Press Connect local phone again for a new one." }
    $env:QTXPERT_CODE = ""
} elseif (-not (Test-Path -LiteralPath (Join-Path $root "local-runner.dpapi"))) {
    throw "This laptop is not connected yet. Press Connect local phone in QTXpert."
}

Write-Host "3 of 4  Getting the Android tools. The first time, this can take several minutes."
$sdk = @($env:ANDROID_SDK_ROOT, $env:ANDROID_HOME, (Join-Path $env:LOCALAPPDATA "Android\Sdk")) | Where-Object {
    $_ -and (Test-Path -LiteralPath (Join-Path $_ "platform-tools\adb.exe")) -and (Test-Path -LiteralPath (Join-Path $_ "build-tools"))
} | Select-Object -First 1
if (($OwnTools -or -not $sdk) -and -not (Test-Path -LiteralPath (Join-Path $toolsDir "android-sdk\platform-tools\adb.exe"))) {
    # build-tools first: an interrupted installation is then repeated, because adb.exe marks it complete.
    Install-Archive "android-sdk\build-tools\35.0.1" "https://dl.google.com/android/repository/build-tools_r35.0.1_windows.zip" "79748cb4ab64b61fa678af21639985c7e394d874a4e31f082f4026d5c57e01a3" "android-15"
    Install-Archive "android-sdk\platform-tools" "https://dl.google.com/android/repository/platform-tools_r37.0.4-win.zip" "03970b47fa3fa4115287c1ed1a47226bbee4d7af467abf42b31ddcdbac02722a" "platform-tools"
}
# Android's signing tool needs a recent Java, and older ones are common.
if (-not (Test-Path -LiteralPath (Join-Path $toolsDir "java\bin\java.exe"))) {
    Install-Archive "java" "https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.11%2B10/OpenJDK21U-jre_x64_windows_hotspot_21.0.11_10.zip" "be26677aaa20b39a62edcaab4c8857a8b76673b0f45abc0b6143b142b62717e4" "jdk-21.0.11+10-jre"
}
$node = Join-Path $toolsDir "node\node.exe"
if (-not (Test-Path -LiteralPath $node)) {
    $installedNode = ""
    if (-not $OwnTools) {
        # The versions that Appium 3 supports.
        $check = "const [a,b]=process.versions.node.split('.').map(Number);if(a>=24||(a===22&&b>=12)||(a===20&&b>=19))console.log(process.execPath)"
        $installedNode = Get-CommandOutput "node" @("-e", $check)
    }
    if ($installedNode) { $node = $installedNode } else {
        Install-Archive "node" "https://nodejs.org/dist/v24.24.0/node-v24.24.0-win-x64.zip" "97cde0e6f2bfc44422cdb37ea507ca06f257b8bd70852ee532d44684e46561fc" "node-v24.24.0-win-x64"
    }
}
$env:PATH = "$(Split-Path -Parent $node);$env:PATH"
$env:APPIUM_HOME = Join-Path $appiumDir "appium-home"
if (-not (Test-Path -LiteralPath $appiumEntry)) {
    New-Item -ItemType Directory -Force -Path $appiumDir | Out-Null
    & npm.cmd install --prefix $appiumDir --no-audit --no-fund --loglevel error appium@3.9.1
    if ($LASTEXITCODE -ne 0) { throw "Appium could not be downloaded. Check the internet connection." }
}
if (-not (Test-Path -LiteralPath (Join-Path $env:APPIUM_HOME "node_modules\appium-uiautomator2-driver\package.json"))) {
    New-Item -ItemType Directory -Force -Path $env:APPIUM_HOME | Out-Null
    & $node $appiumEntry driver install uiautomator2@8.7.3
    if ($LASTEXITCODE -ne 0) { throw "Appium's Android driver could not be downloaded. Check the internet connection." }
}

Write-Host "4 of 4  Starting the runner"
$start = Join-Path $runnerDir "start.ps1"
$atSignIn = "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$start`" -AtSignIn"
$runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
# A new Windows account does not have this key yet.
if (-not (Test-Path -LiteralPath $runKey)) { New-Item -Path $runKey | Out-Null }
New-ItemProperty -Path $runKey -Name "QTXpert runner" -Value $atSignIn -PropertyType String -Force | Out-Null
& $start -AtSignIn
Write-Host ""
Write-Host "Done. This laptop is connected to all your QTXpert projects, and reconnects by itself when you sign in to Windows."
Write-Host "Plug in the phone and go back to QTXpert. You can close this window."
