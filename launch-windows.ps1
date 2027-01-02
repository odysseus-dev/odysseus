#Requires -Version 5.1
<#
  Odysseus - native Windows launcher (no Docker).

  One command to: create a virtualenv, install dependencies, run first-time
  setup, and start the server. You create your account in the browser.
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

# 2. Create the virtualenv if missing (and verify existing venv meets 3.11.5+ and has no deprecated orjson/chromadb packages)
$venvDir = Join-Path $PSScriptRoot "venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"

# --- BEGIN_APP_VENV_HELPERS ---
function Invoke-NoOrjsonGuard($targetPy) {
    $guardScript = Join-Path "scripts" "check_no_orjson.py"
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $global:LASTEXITCODE = 0
        $out = & $targetPy $guardScript --installed 2>&1
        $rc = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    return @{ ExitCode = $rc; Output = (($out | Out-String).Trim()) }
}

function Get-Sha256($path) {
    # Not Get-FileHash: Windows PowerShell cannot load it when started from PowerShell 7.
    $algorithm = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($path)
    try { return [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace("-", "") }
    finally { $stream.Dispose(); $algorithm.Dispose() }
}

# Identifies the requirements a venv was installed from, as start-macos.sh does.
function Get-RequirementsHash {
    return (@("requirements.txt", "requirements-bootstrap.txt") | ForEach-Object { Get-Sha256 (Resolve-Path $_).ProviderPath }) -join ""
}

function Install-AppRequirements($targetPy) {
    $global:LASTEXITCODE = 0
    & $targetPy -m pip install --quiet --require-hashes --only-binary=:all: --no-deps -r requirements-bootstrap.txt | Out-Host
    $bootstrapExit = $LASTEXITCODE
    if ($bootstrapExit -ne 0) {
        return @{ Ok = $false; Error = "TLS dependency bootstrap failed." }
    }
    $global:LASTEXITCODE = 0
    & $targetPy -m pip install -r requirements.txt | Out-Host
    $installExit = $LASTEXITCODE
    if ($installExit -ne 0) {
        return @{ Ok = $false; Error = "Dependency install failed. Scroll up for the pip error." }
    }
    return @{ Ok = $true; Error = $null }
}

function Ensure-AppVenv($basePy, $basePyArgs, $venvDir, $venvPy) {
    $venvRebuilt = $false
    $reqHashFile = Join-Path $venvDir ".requirements_hash"
    $reqHash = Get-RequirementsHash
    if (Test-Path $venvPy) {
        $venvVer = Get-PythonVersionText $venvPy @()
        if (-not (Test-SupportedPythonVersion $venvVer)) {
            $detected = if ($venvVer) { $venvVer } else { "unknown" }
            Fail ("Existing venv uses Python {0}, which is below the minimum supported 3.11.5 (required for patched soupsieve>=4.0.0). Remove the venv folder and re-run this script with a current maintained Python release." -f $detected)
        }
        $guard = Invoke-NoOrjsonGuard $venvPy
        if ($guard.ExitCode -eq 0) {
            Write-Host ("venv already exists (Python {0}) - skipping creation." -f $venvVer)
        } elseif ($guard.ExitCode -eq 3) {
            $venvBackup = Join-Path (Split-Path -Parent $venvDir) ("venv.backup." + $PID + "." + [guid]::NewGuid().ToString("N").Substring(0, 8))
            Write-Step "Rebuilding app-managed virtual environment at its final path (removing forbidden chromadb/orjson packages while preserving .env, data, and logs)"
            Move-Item -Path $venvDir -Destination $venvBackup
            $rebuildError = $null
            try {
                $global:LASTEXITCODE = 0
                & $basePy @basePyArgs -m venv $venvDir | Out-Host
                $venvExit = $LASTEXITCODE
                if ($venvExit -ne 0 -or -not (Test-Path $venvPy)) {
                    $rebuildError = "Failed to create replacement virtual environment."
                } else {
                    $installResult = Install-AppRequirements $venvPy
                    if (-not $installResult.Ok) {
                        $rebuildError = $installResult.Error
                    } else {
                        $post = Invoke-NoOrjsonGuard $venvPy
                        if ($post.ExitCode -ne 0) {
                            $rebuildError = ("Replacement venv failed dependency guard (exit {0}): {1}" -f $post.ExitCode, $post.Output)
                        }
                    }
                }
            } catch {
                $rebuildError = $_.Exception.Message
            }
            if ($rebuildError) {
                $cleanupError = $null
                if (Test-Path $venvDir) {
                    try {
                        Remove-Item -Recurse -Force $venvDir -ErrorAction Stop
                    } catch {
                        $cleanupError = $_.Exception.Message
                    }
                }
                if (Test-Path $venvDir) {
                    $cleanupNote = if ($cleanupError) { " Partial venv cleanup also failed ($cleanupError)." } else { " Partial venv directory still exists." }
                    Fail ("{0}{1} Could not restore backup from {2} because {3} is still present; backup remains on disk and .env, data, and logs were untouched. Odysseus will not launch with a contaminated environment." -f $rebuildError, $cleanupNote, $venvBackup, $venvDir)
                }
                try {
                    Move-Item -Path $venvBackup -Destination $venvDir -ErrorAction Stop
                } catch {
                    Fail ("{0} Additionally, failed to restore backup from {1} ({2}); backup remains on disk and .env, data, and logs were untouched. Odysseus will not launch with a contaminated environment." -f $rebuildError, $venvBackup, $_.Exception.Message)
                }
                Fail ("{0} Previous venv was restored and .env, data, and logs were untouched. Odysseus will not launch with a contaminated environment." -f $rebuildError)
            }
            Remove-Item -Recurse -Force $venvBackup
            Set-Content -Path $reqHashFile -Value $reqHash
            $venvRebuilt = $true
        } else {
            Fail ("Dependency guard failed unexpectedly (exit {0}); leaving venv untouched. Output: {1}" -f $guard.ExitCode, $guard.Output)
        }
    }

    if (-not $venvRebuilt) {
        if (-not (Test-Path $venvPy)) {
            Write-Step "Creating virtual environment (venv)"
            $global:LASTEXITCODE = 0
            & $basePy @basePyArgs -m venv $venvDir | Out-Host
            $venvExit = $LASTEXITCODE
            if ($venvExit -ne 0 -or -not (Test-Path $venvPy)) { Fail "Failed to create the virtual environment." }
        }

        # 3. Install / update dependencies (skipped while the requirements are unchanged)
        $installedHash = if (Test-Path $reqHashFile) { "$(Get-Content $reqHashFile -Raw)".Trim() } else { "" }
        if ($installedHash -eq $reqHash) {
            Write-Host "Dependencies are up to date - skipping install."
        } else {
            Write-Step "Installing dependencies (first run can take a few minutes)"
            # Removed first, so an interrupted install is never taken for a complete one.
            if (Test-Path $reqHashFile) { Remove-Item -Force $reqHashFile }
            $installResult = Install-AppRequirements $venvPy
            if (-not $installResult.Ok) { Fail $installResult.Error }
            Set-Content -Path $reqHashFile -Value $reqHash
        }
        $final = Invoke-NoOrjsonGuard $venvPy
        if ($final.ExitCode -ne 0) {
            Fail ("Dependency verification failed (exit {0}): {1}" -f $final.ExitCode, $final.Output)
        }
    }
}
# --- END_APP_VENV_HELPERS ---

Ensure-AppVenv $pyExe $pyArgs $venvDir $venvPy

# 4. First-time setup (creates data dirs, DB, .env, admin user)
Write-Step "Running first-time setup"
# On loopback the browser creates the first account; setup.py reads the address here.
$env:APP_BIND = $BindHost
& $venvPy setup.py
if ($LASTEXITCODE -ne 0) { Fail "setup.py failed." }

# Opening web pages needs its own small program and the ungoogled-chromium browser (about 200 MB, first run only).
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

# Looking at videos and hearing the browser need ffmpeg (about 100 MB, first run only).
# winget changes PATH for new windows only, so its folders are added here.
function Find-Ffmpeg {
    if (Get-Command ffmpeg, ffprobe -ErrorAction SilentlyContinue | Select-Object -Skip 1) { return $true }
    $winget = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet"
    $found = Get-ChildItem "$winget\Packages\Gyan.FFmpeg*\*\bin\ffmpeg.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) { $env:PATH = "$($found.DirectoryName);$env:PATH" }
    return [bool]$found
}
if (-not (Find-Ffmpeg)) {
    Write-Step "Installing ffmpeg, for videos"
    $ErrorActionPreference = "Continue"
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install --id Gyan.FFmpeg -e --silent --disable-interactivity --accept-package-agreements --accept-source-agreements --source winget | Out-Host
    }
    $ErrorActionPreference = "Stop"
    if (-not (Find-Ffmpeg)) {
        Write-Host "Odysseus works without it, but cannot look at videos. Get it from https://ffmpeg.org/download.html, then run this script again." -ForegroundColor Yellow
    }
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
# --- BEGIN_CHROMA_HELPERS ---
# The standalone server program, the same release start-macos.sh uses. The
# Python package would bring back orjson, which the launcher refuses.
function Get-StandaloneChroma($targetDir) {
    if ($env:ODYSSEUS_CHROMA_BIN -and (Test-Path $env:ODYSSEUS_CHROMA_BIN)) { return $env:ODYSSEUS_CHROMA_BIN }
    $tag = "cli-1.4.4"
    $sha = "8697D3F5F55C4F982C6E114AC01CF006DAA0C68D87E791D9B5558B8670F89D05"
    $target = Join-Path $targetDir "chroma.exe"
    if ((Test-Path $target) -and (Get-Sha256 $target) -eq $sha) { return $target }
    $part = Join-Path $targetDir ("chroma.tmp." + [guid]::NewGuid().ToString("N"))
    try {
        New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        # Windows PowerShell 5.1 downloads many times slower with its progress bar.
        $ProgressPreference = "SilentlyContinue"
        Invoke-WebRequest -UseBasicParsing "https://github.com/chroma-core/chroma/releases/download/$tag/chroma-windows.exe" -OutFile $part
        if ((Get-Sha256 $part) -ne $sha) { throw "the download does not match its checksum" }
        Move-Item -Force $part $target
        return $target
    } catch {
        Write-Host ("ChromaDB is not available: " + $_.Exception.Message) -ForegroundColor Yellow
        Write-Host "Odysseus works without it, but memory and document search only match words. Run this script again to retry." -ForegroundColor Yellow
        return $null
    } finally {
        if (Test-Path $part) { Remove-Item -Force $part }
    }
}
# --- END_CHROMA_HELPERS ---
$chroma = $null
$chromaHost = if ($env:CHROMADB_HOST) { $env:CHROMADB_HOST } else { "localhost" }
$chromaPort = if ($env:CHROMADB_PORT) { [int]$env:CHROMADB_PORT } else { 8100 }
$chromaExe = $null
if (@("localhost", "127.0.0.1") -contains $chromaHost -and -not (Test-LocalPort $chromaPort)) {
    Write-Step "Starting ChromaDB in the background (the first run downloads it, about 55 MB)"
    $chromaExe = Get-StandaloneChroma (Join-Path $PSScriptRoot "data\bin")
}
if ($chromaExe) {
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
    if ($chroma -and -not $chroma.HasExited) { & taskkill /PID $chroma.Id /T /F | Out-Null }
    if (-not $searxng.HasExited) { & taskkill /PID $searxng.Id /T /F | Out-Null }
}
