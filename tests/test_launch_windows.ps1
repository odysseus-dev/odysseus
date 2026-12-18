#Requires -Version 5.1
<#
  Regression suite for launch-windows.ps1 venv provisioning, pip stdout
  isolation, and non-destructive stale-venv recovery.

  Runs under PowerShell 7+ (Linux/macOS/Windows) and Windows PowerShell 5.1.
#>
param(
    [string]$RepoRoot = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = "Stop"

$runtimeVersion = $PSVersionTable.PSVersion.ToString()
$runtimeEdition = $PSVersionTable.PSEdition
$runtimeOs = if ($PSVersionTable.OS) { $PSVersionTable.OS } else { [System.Environment]::OSVersion.VersionString }
$isUnix = ($PSVersionTable.Platform -eq "Unix")
Write-Host ("PowerShell runtime: {0} ({1}) on {2}" -f $runtimeVersion, $runtimeEdition, $runtimeOs)

$launcherPath = Join-Path $RepoRoot "launch-windows.ps1"
if (-not (Test-Path $launcherPath)) {
    throw "launch-windows.ps1 not found at $launcherPath"
}

# 1. Verify full launch-windows.ps1 parses with zero syntax errors.
$parseTokens = $null
$parseErrors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile($launcherPath, [ref]$parseTokens, [ref]$parseErrors)
if ($parseErrors -and $parseErrors.Count -gt 0) {
    $details = ($parseErrors | ForEach-Object { $_.Message }) -join "; "
    throw "launch-windows.ps1 syntax parse failed: $details"
}
Write-Host "PASS: AST syntax check (0 parse errors)"

# 2. Extract real helper functions from launch-windows.ps1.
$launcherText = Get-Content -Raw -Encoding UTF8 $launcherPath
$beginMarker = "# --- BEGIN_APP_VENV_HELPERS ---"
$endMarker = "# --- END_APP_VENV_HELPERS ---"
$startIdx = $launcherText.IndexOf($beginMarker)
$endIdx = $launcherText.IndexOf($endMarker)
if ($startIdx -lt 0 -or $endIdx -lt 0 -or $endIdx -le $startIdx) {
    throw "Could not locate app venv helper markers in launch-windows.ps1"
}
$helpersCode = $launcherText.Substring($startIdx, ($endIdx + $endMarker.Length) - $startIdx)

function Assert-True($condition, $message) {
    if (-not $condition) {
        throw "ASSERTION FAILED: $message"
    }
}

function Write-StubScript($path, $unixBody, $winBody) {
    if ($isUnix) {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($path, $unixBody.Replace("`r`n", "`n"), $utf8NoBom)
        & chmod +x $path
        if ($LASTEXITCODE -ne 0) { throw "chmod +x failed for $path" }
    } else {
        $ascii = New-Object System.Text.ASCIIEncoding
        [System.IO.File]::WriteAllText($path, $winBody.Replace("`n", "`r`n"), $ascii)
    }
}

function New-FakePythonStub($path, $logFile, $guardExitCode, $bootstrapExitCode, $reqExitCode, $venvMode) {
    $unixBody = @"
#!/bin/sh
printf '%s\n' "`$*" >> '$logFile'
if [ "`$1" = "-c" ]; then
    echo "3.12.8"
    exit 0
fi
if [ "`$1" = "-m" ] && [ "`$2" = "venv" ]; then
    target="`$3"
    mkdir -p "`$target/Scripts"
    printf 'rebuilt\n' > "`$target/.marker"
    printf 'partial\n' > "`$target/.partial-marker"
    cp '$venvMode' "`$target/Scripts/python.exe"
    chmod +x "`$target/Scripts/python.exe"
    echo "created venv at `$target"
    exit 0
fi
if [ "`$1" = "-m" ] && [ "`$2" = "pip" ] && [ "`$3" = "install" ]; then
    case "`$*" in
        *requirements-bootstrap.txt*)
            echo "Collecting bootstrap-pkg==1.0.0"
            echo "Requirement already satisfied: bootstrap-pkg in ./venv"
            exit $bootstrapExitCode
            ;;
        *requirements.txt*)
            echo "Collecting httpx==0.28.1"
            echo "Requirement already satisfied: httpx in ./venv/lib/site-packages"
            echo "Successfully installed odysseus-deps"
            exit $reqExitCode
            ;;
    esac
fi
case "`$1" in
    *check_no_orjson.py)
        echo "guard-checked exit=$guardExitCode"
        exit $guardExitCode
        ;;
esac
echo "unexpected invocation: `$*" >&2
exit 99
"@

    $winBody = @"
@echo off
setlocal enabledelayedexpansion
echo %*>>"$logFile"
if "%~1"=="-c" (
    echo 3.12.8
    exit /b 0
)
if "%~1"=="-m" if "%~2"=="venv" (
    set "target=%~3"
    mkdir "!target!\Scripts" 2>nul
    echo rebuilt>"!target!\.marker"
    echo partial>"!target!\.partial-marker"
    copy /y "$venvMode" "!target!\Scripts\python.exe.cmd" >nul
    echo created venv at !target!
    exit /b 0
)
if "%~1"=="-m" if "%~2"=="pip" if "%~3"=="install" (
    echo %* | findstr /c:"requirements-bootstrap.txt" >nul
    if not errorlevel 1 (
        echo Collecting bootstrap-pkg==1.0.0
        echo Requirement already satisfied: bootstrap-pkg in ./venv
        exit /b $bootstrapExitCode
    )
    echo %* | findstr /c:"requirements.txt" >nul
    if not errorlevel 1 (
        echo Collecting httpx==0.28.1
        echo Requirement already satisfied: httpx in ./venv/lib/site-packages
        echo Successfully installed odysseus-deps
        exit /b $reqExitCode
    )
)
echo %~1 | findstr /c:"check_no_orjson.py" >nul
if not errorlevel 1 (
    echo guard-checked exit=$guardExitCode
    exit /b $guardExitCode
)
echo unexpected invocation: %* 1>&2
exit /b 99
"@
    Write-StubScript $path $unixBody $winBody
}

function Invoke-IsolatedScenario($caseName, $workDir, $scenarioBlock) {
    $runnerScript = Join-Path $workDir "run_case.ps1"
    $scriptText = @"
`$ErrorActionPreference = "Stop"
Set-Location -Path '$workDir'

function Write-Step(`$msg) { Write-Host ("==> " + `$msg) }
function Fail(`$msg) { throw [System.InvalidOperationException]::new("LAUNCHER_FAIL: " + `$msg) }
function Get-PythonVersionText(`$launcher, `$launcherArgs) {
    try {
        return (& `$launcher @launcherArgs -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>`$null).Trim()
    } catch {
        return `$null
    }
}
function Test-SupportedPythonVersion(`$ver) {
    if (-not `$ver) { return `$false }
    `$parts = `$ver.Split('.')
    if (`$parts.Length -lt 3) { return `$false }
    `$major = [int]`$parts[0]; `$minor = [int]`$parts[1]; `$patch = [int]`$parts[2]
    return (`$major -gt 3) -or (`$major -eq 3 -and `$minor -gt 11) -or (`$major -eq 3 -and `$minor -eq 11 -and `$patch -ge 5)
}

$helpersCode

$scenarioBlock
"@
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($runnerScript, $scriptText, $utf8NoBom)

    $pwshBin = (Get-Process -Id $PID).Path
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $global:LASTEXITCODE = 0
        $output = & $pwshBin -NoProfile -NonInteractive -File $runnerScript 2>&1
        $rc = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    return @{
        ExitCode = $rc
        Output   = (($output | Out-String).Trim())
    }
}

function New-CaseWorkspace($rootTmp, $name) {
    $ws = Join-Path $rootTmp $name
    New-Item -ItemType Directory -Force -Path (Join-Path $ws "scripts") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $ws "data") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $ws "logs") | Out-Null
    Set-Content -Path (Join-Path $ws ".env") -Value "KEEP_ENV=1" -NoNewline
    Set-Content -Path (Join-Path $ws "data/keep.txt") -Value "user-data" -NoNewline
    Set-Content -Path (Join-Path $ws "logs/keep.log") -Value "user-log" -NoNewline
    Set-Content -Path (Join-Path $ws "requirements-bootstrap.txt") -Value "pip==26.3"
    Set-Content -Path (Join-Path $ws "requirements.txt") -Value "httpx>=0.27"
    Set-Content -Path (Join-Path $ws "scripts/check_no_orjson.py") -Value "# placeholder"
    return $ws
}

function Assert-UserStateUntouched($ws) {
    Assert-True ((Get-Content -Raw (Join-Path $ws ".env")) -eq "KEEP_ENV=1") ".env modified in $ws"
    Assert-True ((Get-Content -Raw (Join-Path $ws "data/keep.txt")) -eq "user-data") "data/keep.txt modified in $ws"
    Assert-True ((Get-Content -Raw (Join-Path $ws "logs/keep.log")) -eq "user-log") "logs/keep.log modified in $ws"
    $backups = @(Get-ChildItem -Path $ws -Filter "venv.backup.*" -ErrorAction SilentlyContinue)
    Assert-True ($backups.Count -eq 0) "leftover venv.backup.* found in $ws"
}

$tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("odysseus-win-launcher-test-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $tmpRoot | Out-Null
$ext = if ($isUnix) { "" } else { ".cmd" }

try {
    # Scenario A: Direct Install-AppRequirements unit check (pip stdout visible, not in return value; exit code checked per pip call)
    $wsA = New-CaseWorkspace $tmpRoot "case_install_helper"
    $logA = Join-Path $wsA "calls.log"
    $pyOk = Join-Path $wsA ("py_ok" + $ext)
    $pyBootFail = Join-Path $wsA ("py_boot_fail" + $ext)
    $pyReqFail = Join-Path $wsA ("py_req_fail" + $ext)
    New-FakePythonStub $pyOk $logA 0 0 0 $pyOk
    New-FakePythonStub $pyBootFail $logA 0 1 0 $pyBootFail
    New-FakePythonStub $pyReqFail $logA 0 0 2 $pyReqFail

    $resA = Invoke-IsolatedScenario "Install-AppRequirements" $wsA @"
`$rOk = Install-AppRequirements '$pyOk'
if (-not (`$rOk -is [hashtable])) { throw "Expected hashtable result, got `$(`$rOk.GetType().FullName)" }
if (@(`$rOk).Count -ne 1) { throw "Expected single return value, got count `$(@(`$rOk).Count)" }
if (-not `$rOk.Ok) { throw "Expected Ok=true, got `$(`$rOk.Error)" }
if (`$null -ne `$rOk.Error) { throw "Expected null Error, got `$(`$rOk.Error)" }

`$rBoot = Install-AppRequirements '$pyBootFail'
if (`$rBoot.Ok) { throw "Expected bootstrap failure Ok=false" }
if (`$rBoot.Error -ne "TLS dependency bootstrap failed.") { throw "Unexpected bootstrap error: `$(`$rBoot.Error)" }

`$rReq = Install-AppRequirements '$pyReqFail'
if (`$rReq.Ok) { throw "Expected requirements failure Ok=false" }
if (`$rReq.Error -ne "Dependency install failed. Scroll up for the pip error.") { throw "Unexpected req error: `$(`$rReq.Error)" }
Write-Host "DIRECT_HELPER_OK"
"@
    Assert-True ($resA.ExitCode -eq 0) ("Scenario A failed: " + $resA.Output)
    Assert-True ($resA.Output.Contains("DIRECT_HELPER_OK")) ("Missing DIRECT_HELPER_OK: " + $resA.Output)
    Assert-True ($resA.Output.Contains("Requirement already satisfied: httpx in ./venv/lib/site-packages")) ("Pip stdout missing from launcher log: " + $resA.Output)
    $callsA = @(Get-Content $logA)
    # pyOk (2 calls) + pyBootFail (1 call ONLY - requirements.txt must NOT run!) + pyReqFail (2 calls) = 5 calls
    Assert-True ($callsA.Count -eq 5) ("Expected 5 pip invocations (bootstrap failure must stop before requirements.txt), got $($callsA.Count): $($callsA -join ' | ')")
    Write-Host "PASS: Direct Install-AppRequirements stdout isolation and per-call exit-code checks"

    # Scenario B: Fresh install (no existing venv; pip prints stdout and exits 0; reaches final guard + launch)
    $wsB = New-CaseWorkspace $tmpRoot "case_fresh"
    $logB = Join-Path $wsB "calls.log"
    $venvTemplateB = Join-Path $wsB ("venv_py_template" + $ext)
    $basePyB = Join-Path $wsB ("base_py" + $ext)
    New-FakePythonStub $venvTemplateB $logB 0 0 0 $venvTemplateB
    New-FakePythonStub $basePyB $logB 0 0 0 $venvTemplateB
    $venvDirB = Join-Path $wsB "venv"
    $venvPyB = Join-Path (Join-Path $venvDirB "Scripts") ("python.exe" + $ext)

    $resB = Invoke-IsolatedScenario "FreshInstall" $wsB @"
`$launched = `$false
Ensure-AppVenv '$basePyB' @() '$venvDirB' '$venvPyB'
`$launched = `$true
Write-Host ("LAUNCHED=" + `$launched)
"@
    Assert-True ($resB.ExitCode -eq 0) ("Scenario B failed: " + $resB.Output)
    Assert-True ($resB.Output.Contains("LAUNCHED=True")) ("Fresh install did not reach launch: " + $resB.Output)
    Assert-True ($resB.Output.Contains("Requirement already satisfied: httpx in ./venv/lib/site-packages")) ("Fresh install hid pip stdout: " + $resB.Output)
    $callsB = @(Get-Content $logB)
    Assert-True (($callsB | Where-Object { $_ -like "*check_no_orjson.py --installed*" }).Count -eq 1) ("Fresh install did not reach final guard: $($callsB -join ' | ')")
    Assert-True ((Get-Content -Raw (Join-Path $venvDirB ".marker")).Trim() -eq "rebuilt") "Fresh install marker mismatch"
    Assert-UserStateUntouched $wsB
    Write-Host "PASS: Fresh install with pip stdout reaches final dependency guard and launch"

    # Scenario C: Existing-clean install (existing venv guard exit 0; pip prints stdout and exits 0; reaches final guard + launch)
    $wsC = New-CaseWorkspace $tmpRoot "case_existing_clean"
    $logC = Join-Path $wsC "calls.log"
    $venvDirC = Join-Path $wsC "venv"
    New-Item -ItemType Directory -Force -Path (Join-Path $venvDirC "Scripts") | Out-Null
    Set-Content -Path (Join-Path $venvDirC ".marker") -Value "original"
    $venvPyC = Join-Path (Join-Path $venvDirC "Scripts") ("python.exe" + $ext)
    $basePyC = Join-Path $wsC ("base_py" + $ext)
    New-FakePythonStub $venvPyC $logC 0 0 0 $venvPyC
    New-FakePythonStub $basePyC $logC 0 0 0 $venvPyC

    $resC = Invoke-IsolatedScenario "ExistingClean" $wsC @"
`$launched = `$false
Ensure-AppVenv '$basePyC' @() '$venvDirC' '$venvPyC'
`$launched = `$true
Write-Host ("LAUNCHED=" + `$launched)
"@
    Assert-True ($resC.ExitCode -eq 0) ("Scenario C failed: " + $resC.Output)
    Assert-True ($resC.Output.Contains("LAUNCHED=True")) ("Existing-clean install did not reach launch: " + $resC.Output)
    Assert-True ($resC.Output.Contains("Successfully installed odysseus-deps")) ("Existing-clean install hid pip stdout: " + $resC.Output)
    $callsC = @(Get-Content $logC)
    Assert-True (($callsC | Where-Object { $_ -like "*-m venv*" }).Count -eq 0) ("Existing-clean install should not recreate venv: $($callsC -join ' | ')")
    Assert-True (($callsC | Where-Object { $_ -like "*check_no_orjson.py --installed*" }).Count -eq 2) ("Existing-clean install should run initial + final guard: $($callsC -join ' | ')")
    Assert-True ((Get-Content -Raw (Join-Path $venvDirC ".marker")).Trim() -eq "original") "Existing-clean venv was unexpectedly replaced"
    Assert-UserStateUntouched $wsC
    Write-Host "PASS: Existing-clean install with pip stdout reaches final dependency guard and launch"

    # Scenario D: Contaminated-venv rebuild (initial guard exit 3; replacement pip prints stdout and exits 0; reaches post-rebuild guard + launch)
    $wsD = New-CaseWorkspace $tmpRoot "case_contaminated_rebuild"
    $logD = Join-Path $wsD "calls.log"
    $venvDirD = Join-Path $wsD "venv"
    New-Item -ItemType Directory -Force -Path (Join-Path $venvDirD "Scripts") | Out-Null
    Set-Content -Path (Join-Path $venvDirD ".marker") -Value "original"
    $venvPyD = Join-Path (Join-Path $venvDirD "Scripts") ("python.exe" + $ext)
    $cleanTemplateD = Join-Path $wsD ("clean_template" + $ext)
    $basePyD = Join-Path $wsD ("base_py" + $ext)
    New-FakePythonStub $venvPyD $logD 3 0 0 $venvPyD
    New-FakePythonStub $cleanTemplateD $logD 0 0 0 $cleanTemplateD
    New-FakePythonStub $basePyD $logD 0 0 0 $cleanTemplateD

    $resD = Invoke-IsolatedScenario "ContaminatedRebuildOk" $wsD @"
`$launched = `$false
Ensure-AppVenv '$basePyD' @() '$venvDirD' '$venvPyD'
`$launched = `$true
Write-Host ("LAUNCHED=" + `$launched)
"@
    Assert-True ($resD.ExitCode -eq 0) ("Scenario D failed: " + $resD.Output)
    Assert-True ($resD.Output.Contains("LAUNCHED=True")) ("Contaminated rebuild did not reach launch: " + $resD.Output)
    Assert-True ($resD.Output.Contains("Requirement already satisfied: httpx in ./venv/lib/site-packages")) ("Contaminated rebuild hid pip stdout: " + $resD.Output)
    $callsD = @(Get-Content $logD)
    Assert-True (($callsD | Where-Object { $_ -like "*check_no_orjson.py --installed*" }).Count -eq 2) ("Contaminated rebuild must run initial + post-rebuild guard: $($callsD -join ' | ')")
    Assert-True ((Get-Content -Raw (Join-Path $venvDirD ".marker")).Trim() -eq "rebuilt") "Contaminated rebuild did not leave rebuilt venv"
    Assert-UserStateUntouched $wsD
    Write-Host "PASS: Contaminated-venv rebuild with pip stdout reaches post-rebuild guard and launch"

    # Scenario E: Contaminated-venv rebuild with real nonzero pip exit -> restore original venv, discard partial replacement, do NOT launch
    foreach ($failCase in @(
        @{ Name = "case_rebuild_fail_req"; BootRc = 0; ReqRc = 1; ExpectedMsg = "Dependency install failed." },
        @{ Name = "case_rebuild_fail_boot"; BootRc = 1; ReqRc = 0; ExpectedMsg = "TLS dependency bootstrap failed." }
    )) {
        $wsE = New-CaseWorkspace $tmpRoot $failCase.Name
        $logE = Join-Path $wsE "calls.log"
        $venvDirE = Join-Path $wsE "venv"
        New-Item -ItemType Directory -Force -Path (Join-Path $venvDirE "Scripts") | Out-Null
        Set-Content -Path (Join-Path $venvDirE ".marker") -Value "original"
        $venvPyE = Join-Path (Join-Path $venvDirE "Scripts") ("python.exe" + $ext)
        $failTemplateE = Join-Path $wsE ("fail_template" + $ext)
        $basePyE = Join-Path $wsE ("base_py" + $ext)
        New-FakePythonStub $venvPyE $logE 3 0 0 $venvPyE
        New-FakePythonStub $failTemplateE $logE 0 $failCase.BootRc $failCase.ReqRc $failTemplateE
        New-FakePythonStub $basePyE $logE 0 0 0 $failTemplateE

        $resE = Invoke-IsolatedScenario $failCase.Name $wsE @"
`$launched = `$false
try {
    Ensure-AppVenv '$basePyE' @() '$venvDirE' '$venvPyE'
    `$launched = `$true
} catch {
    Write-Host ("CAUGHT=" + `$_.Exception.Message)
}
Write-Host ("LAUNCHED=" + `$launched)
"@
        Assert-True ($resE.ExitCode -eq 0) ("Scenario $($failCase.Name) runner crashed: " + $resE.Output)
        Assert-True ($resE.Output.Contains("LAUNCHED=False")) ("Odysseus launched despite failed rebuild in $($failCase.Name): " + $resE.Output)
        Assert-True ($resE.Output.Contains("LAUNCHER_FAIL:")) ("Fail was not called in $($failCase.Name): " + $resE.Output)
        Assert-True ($resE.Output.Contains($failCase.ExpectedMsg)) ("Missing expected installer error in $($failCase.Name): " + $resE.Output)
        Assert-True ($resE.Output.Contains("Previous venv was restored")) ("Missing restore diagnostic in $($failCase.Name): " + $resE.Output)
        Assert-True ((Get-Content -Raw (Join-Path $venvDirE ".marker")).Trim() -eq "original") "Original venv was not restored in $($failCase.Name)"
        Assert-True (-not (Test-Path (Join-Path $venvDirE ".partial-marker"))) "Partial replacement marker remained in $($failCase.Name)"
        Assert-UserStateUntouched $wsE
        Write-Host ("PASS: Failed rebuild ({0}) restores original venv, discards partial replacement, and blocks launch" -f $failCase.Name)
    }

    # Scenario F: Guard execution error (exit 2) leaves venv untouched and blocks launch
    $wsF = New-CaseWorkspace $tmpRoot "case_guard_error"
    $logF = Join-Path $wsF "calls.log"
    $venvDirF = Join-Path $wsF "venv"
    New-Item -ItemType Directory -Force -Path (Join-Path $venvDirF "Scripts") | Out-Null
    Set-Content -Path (Join-Path $venvDirF ".marker") -Value "original"
    $venvPyF = Join-Path (Join-Path $venvDirF "Scripts") ("python.exe" + $ext)
    $basePyF = Join-Path $wsF ("base_py" + $ext)
    New-FakePythonStub $venvPyF $logF 2 0 0 $venvPyF
    New-FakePythonStub $basePyF $logF 0 0 0 $venvPyF

    $resF = Invoke-IsolatedScenario "GuardError" $wsF @"
`$launched = `$false
try {
    Ensure-AppVenv '$basePyF' @() '$venvDirF' '$venvPyF'
    `$launched = `$true
} catch {
    Write-Host ("CAUGHT=" + `$_.Exception.Message)
}
Write-Host ("LAUNCHED=" + `$launched)
"@
    Assert-True ($resF.ExitCode -eq 0) ("Scenario F runner crashed: " + $resF.Output)
    Assert-True ($resF.Output.Contains("LAUNCHED=False")) ("Odysseus launched on guard execution error: " + $resF.Output)
    Assert-True ($resF.Output.Contains("leaving venv untouched")) ("Missing guard error diagnostic: " + $resF.Output)
    Assert-True ((Get-Content -Raw (Join-Path $venvDirF ".marker")).Trim() -eq "original") "Existing venv was modified on guard execution error"
    Assert-UserStateUntouched $wsF
    Write-Host "PASS: Guard execution error (exit 2) leaves venv untouched and blocks launch"

    Write-Host "ALL_WINDOWS_LAUNCHER_PS_TESTS_PASSED"
} finally {
    if (Test-Path $tmpRoot) {
        Remove-Item -Recurse -Force $tmpRoot -ErrorAction SilentlyContinue
    }
}
