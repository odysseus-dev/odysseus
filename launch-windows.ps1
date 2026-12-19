#Requires -Version 5.1
<#
  Odysseus - native Windows launcher (no Docker).

  One command to: create a virtualenv, install dependencies, run first-time
  setup (prints an admin password on first run), and start the server.
  Safe to re-run - it skips whatever already exists.

  Usage:
    powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1
    powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1 -Port 7000 -BindHost 127.0.0.1
#>
param(
    [int]$Port = 7000,
    [string]$BindHost = "127.0.0.1"
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Write-Step($msg) { Write-Host ""; Write-Host ("==> " + $msg) -ForegroundColor Cyan }
function Fail($msg) {
    Write-Host ""
    Write-Host ("ERROR: " + $msg) -ForegroundColor Red
    Write-Host ""
    Read-Host "Press Enter to exit"
    exit 1
}

function Test-WindowsBashStub($path) {
    if (-not $path) { return $false }
    $lowered = $path.ToLowerInvariant()
    foreach ($stub in @("system32\bash.exe", "sysnative\bash.exe", "windowsapps\bash.exe")) {
        if ($lowered.Contains($stub)) { return $true }
    }
    return $false
}

function Find-GitBash {
    $cmd = Get-Command bash -ErrorAction SilentlyContinue
    if ($cmd -and -not (Test-WindowsBashStub $cmd.Source)) { return $cmd.Source }

    $roots = @()
    foreach ($name in @("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LocalAppData")) {
        $base = [Environment]::GetEnvironmentVariable($name)
        if ($base) {
            $roots += (Join-Path $base "Git")
            if ($name -eq "LocalAppData") { $roots += (Join-Path $base "Programs\Git") }
        }
    }
    $roots += @("C:\Program Files\Git", "C:\Program Files (x86)\Git")

    foreach ($root in ($roots | Select-Object -Unique)) {
        foreach ($relative in @("bin\bash.exe", "usr\bin\bash.exe")) {
            $candidate = Join-Path $root $relative
            if (Test-Path $candidate) { return $candidate }
        }
    }
    return $null
}

# 1. Locate a Python interpreter (3.11.5+ required; current maintained patch release recommended)
Write-Step "Checking for Python"
function Get-PythonVersionText($launcher, $launcherArgs) {
    try {
        $output = & $launcher @launcherArgs -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $output) { return $null }
        $candidate = ($output | Select-Object -Last 1).ToString().Trim()
        if ($candidate -match '^\d+\.\d+\.\d+$') { return $candidate }
        return $null
    } catch {
        return $null
    }
}

function Test-SupportedPythonVersion($ver) {
    if (-not $ver) { return $false }
    $parts = $ver.Split('.')
    if ($parts.Length -lt 3) { return $false }
    try {
        $major = [int]$parts[0]
        $minor = [int]$parts[1]
        $patch = [int]$parts[2]
    } catch {
        return $false
    }
    return ($major -gt 3) -or ($major -eq 3 -and $minor -gt 11) -or ($major -eq 3 -and $minor -eq 11 -and $patch -ge 5)
}

$pyExe = $null
$pyArgs = @()
$pyVersion = $null

$pyLauncher = Get-Command py -ErrorAction SilentlyContinue
if ($pyLauncher) {
    foreach ($v in @("-3.14", "-3.13", "-3.12", "-3.11")) {
        $ver = Get-PythonVersionText $pyLauncher.Source @($v)
        if (Test-SupportedPythonVersion $ver) {
            $pyExe = $pyLauncher.Source
            $pyArgs = @($v)
            $pyVersion = $ver
            break
        }
    }
}

if (-not $pyExe) {
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) {
        $ver = Get-PythonVersionText $pythonCmd.Source @()
        if (Test-SupportedPythonVersion $ver) {
            $pyExe = $pythonCmd.Source
            $pyVersion = $ver
        }
    }
}

if ($pyExe -like "*WindowsApps*python.exe") {
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) {
        $ver = Get-PythonVersionText $pyCmd.Source @("-3.11")
        if (Test-SupportedPythonVersion $ver) {
            $pyExe = $pyCmd.Source
            $pyArgs = @("-3.11")
            $pyVersion = $ver
        }
    }
}

# Graceful fallback: If Python still isn't found, use winget instead of legacy py install
if (-not $pyExe) {
    Write-Host "Python 3.11+ not found. Attempting automatic installation via winget..." -ForegroundColor Yellow
    winget install -e --id Python.Python.3.11 --silent --accept-package-agreements --accept-source-agreements 2>$null
    
    # Refresh environment path variables for the current session
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")
    
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        $pyVersion = Get-PythonVersionText $pyLauncher.Source @("-3.11")
        if ($pyVersion) {
            $pyExe = $pyLauncher.Source
            $pyArgs = @("-3.11")
        }
    }
}

if (-not $pyExe) {
    Fail "Couldn't find or install Python 3.11+. Please install Python 3.11+ from https://www.python.org/downloads/, then re-run this script."
}

$pythonLabel = ("Using Python {0}: {1} {2}" -f $pyVersion, $pyExe, ($pyArgs -join ' ')).TrimEnd()
Write-Host $pythonLabel

# 2. Create the virtualenv if missing (and verify existing venv meets 3.11.5+)
$venvPy = Join-Path $PSScriptRoot "venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Step "Creating virtual environment (venv)"
    & $pyExe @pyArgs -m venv venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) { Fail "Failed to create the virtual environment." }
} else {
    $venvVer = Get-PythonVersionText $venvPy @()
    if (-not (Test-SupportedPythonVersion $venvVer)) {
        $detected = if ($venvVer) { $venvVer } else { "unknown" }
        Fail ("Existing venv uses Python {0}, which is below the minimum supported 3.11.5 (required for patched soupsieve>=4.0.0). Remove the venv folder and re-run this script with a current maintained Python release." -f $detected)
    }
    Write-Host ("venv already exists (Python {0}) - skipping creation." -f $venvVer)
}

# 3. Install / update dependencies, but only when requirements.txt /
#    requirements-bootstrap.txt actually changed since the last successful
#    install. pip still spends real time resolving/verifying an already-satisfied
#    environment, so re-running it unconditionally (the old behavior) made every
#    normal startup as slow as a first install. This mirrors the requirements-hash
#    skip that start-macos.sh already uses.
function Get-RequirementsHash {
    $hasher = [System.Security.Cryptography.SHA256]::Create()
    try {
        $allBytes = New-Object System.Collections.Generic.List[byte]
        foreach ($name in @("requirements.txt", "requirements-bootstrap.txt")) {
            $allBytes.AddRange([System.IO.File]::ReadAllBytes((Join-Path $PSScriptRoot $name)))
        }
        return ([BitConverter]::ToString($hasher.ComputeHash($allBytes.ToArray())) -replace '-', '').ToLowerInvariant()
    } finally {
        $hasher.Dispose()
    }
}

$reqHashFile = Join-Path $PSScriptRoot "venv\.requirements_hash"
$reqHash = Get-RequirementsHash
$installedHash = if (Test-Path $reqHashFile) { (Get-Content $reqHashFile -Raw).Trim() } else { $null }

if ($installedHash -eq $reqHash) {
    Write-Host "Dependencies already up to date - skipping install."
} else {
    Write-Step "Installing dependencies (first run can take a few minutes)"
    & $venvPy -m pip install --quiet --require-hashes --only-binary=:all: --no-deps -r requirements-bootstrap.txt
    if ($LASTEXITCODE -ne 0) { Fail "TLS dependency bootstrap failed." }
    & $venvPy -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { Fail "Dependency install failed. Scroll up for the pip error." }
    Set-Content -Path $reqHashFile -Value $reqHash -NoNewline
}

# 4. First-time setup (creates data dirs, DB, .env, admin user)
Write-Step "Running first-time setup"
& $venvPy setup.py
if ($LASTEXITCODE -ne 0) { Fail "setup.py failed." }

# 5. Friendly note about Git Bash
if (-not (Find-GitBash)) {
    Write-Host ""
    Write-Host "NOTE: Git Bash (bash.exe) was not found on PATH." -ForegroundColor Yellow
    Write-Host "      The core app works without it. For full Cookbook background" -ForegroundColor Yellow
    Write-Host "      downloads and the agent shell tool, install Git for Windows:" -ForegroundColor Yellow
    Write-Host "      https://git-scm.com/download/win" -ForegroundColor Yellow
}

# 6. Point CUDA_PATH at a real CUDA toolkit so GPU llama-cpp-python can import.
$cudaBase = "C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA"
if (Test-Path $cudaBase) {
    $cudaBest = Get-ChildItem $cudaBase -Directory -ErrorAction SilentlyContinue |
        Where-Object { Test-Path (Join-Path $_.FullName "bin") } |
        Sort-Object { try { [version]($_.Name -replace "^v", "") } catch { [version]"0.0" } } -Descending |
        Select-Object -First 1
    if ($cudaBest) {
        $env:CUDA_PATH = $cudaBest.FullName
        Write-Host ("Using CUDA_PATH = " + $cudaBest.FullName) -ForegroundColor Cyan
    }
}

# 7. Start the server
$env:APP_PORT = $Port
Write-Step ("Starting Odysseus at http://{0}:{1}" -f $BindHost, $Port)
Write-Host "Press Ctrl+C to stop."
Write-Host ""
& $venvPy -m uvicorn app:app --host $BindHost --port $Port
