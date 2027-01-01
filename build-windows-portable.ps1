#Requires -Version 5.1
<#
  Build a portable Windows distribution for Odysseus.

  Output layout:
    dist\Odysseus\Odysseus.exe
    dist\Odysseus\static\...
    dist\Odysseus\scripts\...
    dist\Odysseus\mcp_servers\...
    dist\Odysseus\services\hwfit\data\...

  The app then keeps using its normal filesystem layout when frozen.

  Usage:
    powershell -ExecutionPolicy Bypass -File .\build-windows-portable.ps1
#>

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Write-Step($msg) { Write-Host ""; Write-Host ("==> " + $msg) -ForegroundColor Cyan }
function Fail($msg) {
    Write-Host ""
    Write-Host ("ERROR: " + $msg) -ForegroundColor Red
    exit 1
}

Write-Step "Checking for Python"
$pyExe = $null
if (Test-Path ".\.venv\Scripts\python.exe") {
    $pyExe = (Resolve-Path ".\.venv\Scripts\python.exe").Path
} else {
    foreach ($c in @("py", "python")) {
        $cmd = Get-Command $c -ErrorAction SilentlyContinue
        if ($cmd) { $pyExe = $cmd.Source; break }
    }
    if ($pyExe -like "*WindowsApps*python.exe") {
        $pyCmd = Get-Command py -ErrorAction SilentlyContinue
        if ($pyCmd) {
            $pyExe = $pyCmd.Source
        }
    }
}
if (-not $pyExe) {
    Fail "Python not found on PATH. Install Python 3.11.5+ (current maintained patch release recommended) first."
}
$pyVer = (& $pyExe -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>$null)
if ($pyVer) { $pyVer = $pyVer.Trim() }
& $pyExe -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11, 5) else 1)" 2>$null
if ($LASTEXITCODE -ne 0) {
    Fail ("Python {0} is below the minimum supported 3.11.5 (required for patched soupsieve>=4.0.0). Install a current maintained Python patch release." -f $pyVer)
}
Write-Host ("Using Python {0}: {1}" -f $pyVer, $pyExe)

Write-Step "Installing build dependencies"
& $pyExe -m pip install --quiet --require-hashes --only-binary=:all: --no-deps -r requirements-bootstrap.txt
if ($LASTEXITCODE -ne 0) { Fail "TLS build dependency bootstrap failed." }
& $pyExe -m pip install -r requirements.txt pyinstaller pystray Pillow
if ($LASTEXITCODE -ne 0) { Fail "Dependency install failed." }

Write-Step "Building portable exe bundle"
Remove-Item -Recurse -Force build, dist -ErrorAction SilentlyContinue

$dataArgs = @(
    "--add-data", "licenses;licenses",
    "--add-data", "THIRD_PARTY_PROVENANCE.json;.",
    "--add-data", "ACKNOWLEDGMENTS.md;.",
    "--add-data", "static;static",
    "--add-data", "scripts;scripts",
    "--add-data", "mcp_servers;mcp_servers",
    "--add-data", "services/hwfit/data;services/hwfit/data",
    "--add-data", "config;config",
    "--add-data", ".env.example;.env.example",
    # Modules below are also read or started as files at runtime.
    "--add-data", "HARNESS_VERSION;.",
    "--add-data", "resources;resources",
    "--add-data", "integrations;integrations",
    "--add-data", "routes/cookbook/package_probe.py;routes/cookbook",
    "--add-data", "services/cookbook/llama_prebuilt.py;services/cookbook",
    "--add-data", "services/hwfit/kv_cache.py;services/hwfit",
    "--add-data", "src/containment_worker.py;src",
    "--add-data", "src/landlock_launcher.py;src",
    "--add-data", "src/live_browser_stealth.js;src",
    "--add-data", "src/realesrgan_wheel_builder.py;src",
    # Only imported by the bundled mcp_servers scripts, which PyInstaller does not scan.
    "--hidden-import", "src.email_attachment_text"
)

& $pyExe -m PyInstaller --noconfirm --clean --onedir --noconsole --icon=static/icon.ico --name Odysseus @dataArgs launcher.py
if ($LASTEXITCODE -ne 0) { Fail "PyInstaller build failed." }

Write-Host ""
Write-Host "Build complete." -ForegroundColor Green
Write-Host "Portable app folder: $PSScriptRoot\dist\Odysseus" -ForegroundColor Green
Write-Host "Distribute the whole folder (or zip it) so static assets and scripts stay with the exe." -ForegroundColor Green