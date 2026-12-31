#Requires -Version 5.1
<#
  Odysseus - native Windows launcher (no Docker).

  One command to: create a virtualenv, install dependencies, run first-time
  setup, and start the server. You create your account in the browser.
  Safe to re-run - it skips whatever already exists.

  Usage:
    powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1
    powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1 -Port 7000 -BindHost 127.0.0.1

  Tip: bind 127.0.0.1 (default) for local-only use. Use 0.0.0.0 only when you
  intentionally want other devices on your LAN to reach it.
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
        return (& $launcher @launcherArgs -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>$null).Trim()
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

if (-not $pyExe) {
    Fail "Couldn't find Python 3.11.5+ for Windows setup (required for patched soupsieve>=4.0.0; a current maintained Python patch release is recommended). Install from https://www.python.org/downloads/, then re-run this script."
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

# 3. Install / update dependencies (skipped while the requirements are unchanged)
$reqHashFile = Join-Path $PSScriptRoot "venv\.requirements_hash"
$reqHash = ((Get-FileHash requirements.txt).Hash + (Get-FileHash requirements-bootstrap.txt).Hash)
$oldHash = if (Test-Path $reqHashFile) { (Get-Content $reqHashFile -Raw).Trim() } else { "" }
if ($reqHash -ne $oldHash) {
    Write-Step "Installing dependencies (first run can take a few minutes)"
    & $venvPy -m pip install --quiet --require-hashes --only-binary=:all: --no-deps -r requirements-bootstrap.txt
    if ($LASTEXITCODE -ne 0) { Fail "TLS dependency bootstrap failed." }
    & $venvPy -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { Fail "Dependency install failed. Scroll up for the pip error." }
    # requirements.txt has the HTTP-only client; the local server needs the full
    # package, and the two cannot be installed together.
    & $venvPy -m pip uninstall -y chromadb-client
    & $venvPy -m pip install --force-reinstall chromadb
    if ($LASTEXITCODE -ne 0) { Fail "ChromaDB install failed. Scroll up for the pip error." }
    Set-Content -Path $reqHashFile -Value $reqHash
} else {
    Write-Step "Dependencies are up to date"
}

# 4. First-time setup (creates data dirs, DB, .env, admin user)
Write-Step "Running first-time setup"
# On loopback the browser creates the first account; setup.py reads the address here.
$env:APP_BIND = $BindHost
& $venvPy setup.py
if ($LASTEXITCODE -ne 0) { Fail "setup.py failed." }

# Opening web pages needs its own small program and a Chrome (about 200 MB, first run only).
Write-Step "Checking the web browser tool"
$ErrorActionPreference = "Continue"
$browserBin = & $venvPy scripts\install_agent_browser.py (Join-Path $PSScriptRoot "venv\agent-browser")
$browserExit = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($browserExit -eq 0 -and $browserBin) {
    $env:AGENT_BROWSER_BIN = $browserBin | Select-Object -Last 1
} else {
    Write-Host "Odysseus works without it, but cannot open web pages. Run this script again to retry." -ForegroundColor Yellow
}

# 5. Friendly note about Git Bash (full Cookbook / agent-shell parity)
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

# 7. Start ChromaDB, which backs memory and document search. Skip when one is
# already reachable or CHROMADB_HOST points at another machine.
function Test-LocalPort($p) {
    $client = New-Object System.Net.Sockets.TcpClient
    try { $client.Connect("127.0.0.1", $p); return $true } catch { return $false } finally { $client.Close() }
}
$chroma = $null
$chromaHost = if ($env:CHROMADB_HOST) { $env:CHROMADB_HOST } else { "localhost" }
$chromaPort = if ($env:CHROMADB_PORT) { [int]$env:CHROMADB_PORT } else { 8100 }
$chromaExe = Join-Path $PSScriptRoot "venv\Scripts\chroma.exe"
if (@("localhost", "127.0.0.1") -contains $chromaHost -and (Test-Path $chromaExe) -and -not (Test-LocalPort $chromaPort)) {
    Write-Step "Starting ChromaDB in the background"
    $chromaData = Join-Path $PSScriptRoot "data\chroma"
    $chroma = Start-Process -FilePath $chromaExe -WindowStyle Hidden -PassThru -ArgumentList @(
        "run", "--host", "127.0.0.1", "--port", $chromaPort, "--path", ('"{0}"' -f $chromaData))
    for ($i = 0; $i -lt 30 -and -not (Test-LocalPort $chromaPort) -and -not $chroma.HasExited; $i++) { Start-Sleep -Seconds 1 }
}

# Private web search. The first run downloads it (about a minute, in the background);
# until it is up, web search uses DuckDuckGo.
$searxng = Start-Process -FilePath $venvPy -WindowStyle Hidden -PassThru -ArgumentList @(
    "scripts\local_searxng.py", ('"{0}"' -f (Join-Path $PSScriptRoot "venv\searxng")))

# 8. Start the server (use `python -m uvicorn` - bare `uvicorn` may not be on PATH)
# -Port only reaches uvicorn as a flag. Everything that builds a URL for this
# instance - internal_api_base(), companion pairing, the MCP OAuth callback -
# reads APP_PORT, so set it too or they all assume 7000.
$env:APP_PORT = $Port
Write-Step ("Starting Odysseus at http://{0}:{1}" -f $BindHost, $Port)
Write-Host "Press Ctrl+C to stop."
Write-Host ""
# Open the browser once the server answers. Skip with ODYSSEUS_NO_OPEN=1.
$opener = $null
if (-not $env:ODYSSEUS_NO_OPEN) {
    $urlHost = if ($BindHost -eq "0.0.0.0") { "127.0.0.1" } else { $BindHost }
    $opener = Start-Job -ArgumentList $urlHost, $Port -ScriptBlock {
        param($h, $p)
        for ($i = 0; $i -lt 120; $i++) {
            try { Invoke-WebRequest -UseBasicParsing "http://${h}:$p/login" -TimeoutSec 3 | Out-Null; Start-Process "http://${h}:$p"; return } catch { Start-Sleep -Seconds 1 }
        }
    }
}
try {
    & $venvPy -m uvicorn app:app --host $BindHost --port $Port
} finally {
    if ($opener) { Remove-Job $opener -Force }
    # chroma.exe is a wrapper; /T also stops the server it started.
    if ($chroma -and -not $chroma.HasExited) { & taskkill /PID $chroma.Id /T /F | Out-Null }
    if (-not $searxng.HasExited) { & taskkill /PID $searxng.Id /T /F | Out-Null }
}
