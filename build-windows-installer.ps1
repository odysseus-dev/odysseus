#Requires -Version 5.1
<#
  Build the Windows desktop app and its Inno Setup installer.

  Output:
    dist\Odysseus\Odysseus.exe
    dist\installer\Odysseus-Setup-<version>.exe

  Usage:
    powershell -ExecutionPolicy Bypass -File .\build-windows-installer.ps1
    powershell -ExecutionPolicy Bypass -File .\build-windows-installer.ps1 -SkipBuild
    powershell -ExecutionPolicy Bypass -File .\build-windows-installer.ps1 -InstallInno
#>
param(
    [switch]$SkipBuild,
    [switch]$InstallInno
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Write-Step($msg) { Write-Host ""; Write-Host ("==> " + $msg) -ForegroundColor Cyan }
function Fail($msg) {
    Write-Host ""
    Write-Host ("ERROR: " + $msg) -ForegroundColor Red
    exit 1
}

function Find-InnoCompiler {
    $cmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    )
    foreach ($path in $candidates) {
        if ($path -and (Test-Path $path)) { return $path }
    }
    return $null
}

if (-not $SkipBuild) {
    Write-Step "Building portable app bundle"
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "build-windows-portable.ps1")
    if ($LASTEXITCODE -ne 0) { Fail "Portable build failed." }
}

$appSource = Join-Path $PSScriptRoot "dist\Odysseus"
if (-not (Test-Path (Join-Path $appSource "Odysseus.exe"))) {
    Fail "dist\Odysseus\Odysseus.exe not found. Run the portable build first."
}

$iscc = Find-InnoCompiler
if (-not $iscc -and $InstallInno) {
    Write-Step "Installing Inno Setup 6 with winget"
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $winget) { Fail "winget is not available. Install Inno Setup 6 from https://jrsoftware.org/isinfo.php" }
    & winget install --id JRSoftware.InnoSetup -e --silent --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) { Fail "Inno Setup installation failed." }
    $iscc = Find-InnoCompiler
}
if (-not $iscc) {
    Fail "Inno Setup 6 is required. Install it from https://jrsoftware.org/isinfo.php or rerun with -InstallInno."
}

$version = (git describe --tags --always 2>$null)
if (-not $version) { $version = "0.0.0" }
$version = ($version -replace '[^0-9A-Za-z._-]', '-')

$outputDir = Join-Path $PSScriptRoot "dist\installer"
New-Item -ItemType Directory -Force -Path $outputDir | Out-Null

Write-Step "Compiling installer $version"
& $iscc "/DAppSource=$appSource" "/DAppOutput=$outputDir" "/DAppVersion=$version" (Join-Path $PSScriptRoot "installer\Odysseus.iss")
if ($LASTEXITCODE -ne 0) { Fail "Inno Setup compilation failed." }

Write-Host ""
Write-Host "Installer complete." -ForegroundColor Green
Write-Host "Output: $outputDir\Odysseus-Setup-$version.exe" -ForegroundColor Green
