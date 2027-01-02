# Lets an Odysseus container start models on the Windows PC it runs on, over SSH.
# Cookbook shows the command that runs this in PowerShell on the PC itself.
param([Parameter(Mandatory)][string]$Container)
$ErrorActionPreference = 'Stop'

function Confirm-Step($Question) { (Read-Host "$Question [Y/n]") -match '^\s*(y.*)?$' }
function Test-Python { try { & python -c "import sys" 2>$null; $LASTEXITCODE -eq 0 } catch { $false } }
function Test-Ssh {
    $client = New-Object Net.Sockets.TcpClient
    try { $client.Connect('127.0.0.1', 22); $true } catch { $false } finally { $client.Dispose() }
}

$user = $env:USERNAME
if ($user -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$') {
    Write-Host "Odysseus cannot sign in as '$user': the Windows user name has spaces or special characters. Run this from a Windows account with a plain name."
    return
}
$key = (& docker exec $Container cat /app/.ssh/id_ed25519.pub | Out-String).Trim()
if ($key -notmatch '^ssh-ed25519 [A-Za-z0-9+/=]+( [\w@.-]+)?$') {
    Write-Host 'Odysseus has no SSH key yet. Copy the command from Cookbook again.'
    return
}

if (-not (Test-Ssh)) {
    Write-Host 'Odysseus reaches this PC over SSH, which is off.'
    if (-not (Confirm-Step 'Turn it on? Windows asks for permission')) { Write-Host 'Nothing was changed.'; return }
}

# Turning SSH on and allowing a key for an administrator both need elevation.
$setup = @'
$ErrorActionPreference = 'Stop'
try {
    if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
        Write-Host 'Installing the SSH server that comes with Windows. This can take a few minutes.'
        try {
            Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0' | Out-Null
        } catch {
            Write-Host "Windows Update could not install OpenSSH: $_"
        }
        if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
            $winget = $null
            if ($env:LOCALAPPDATA) {
                $candidate = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\winget.exe'
                if (Test-Path $candidate) { $winget = $candidate }
            }
            if (-not $winget) {
                $wingetCommand = Get-Command winget -CommandType Application -ErrorAction SilentlyContinue
                if ($wingetCommand) { $winget = $wingetCommand.Source }
            }
            if (-not $winget) {
                throw 'OpenSSH is not installed. Windows Update failed, and winget is not available for the elevated account. Install OpenSSH Server, then run this command again.'
            }
            Write-Host 'Installing OpenSSH with winget instead. This can take a few minutes.'
            & $winget install --id Microsoft.OpenSSH.Preview -e --source winget --silent --disable-interactivity --accept-source-agreements --accept-package-agreements
            $wingetExit = $LASTEXITCODE
            if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
                if ($wingetExit -eq 3010) {
                    throw 'OpenSSH was installed by winget, but Windows needs a restart before sshd is available. Restart Windows, then run this command again.'
                }
                if ($wingetExit -in 0, -1978335189) {
                    throw "winget reported OpenSSH Preview is already installed (exit $wingetExit), but the sshd service is missing. Repair or reinstall Microsoft.OpenSSH.Preview with the Server feature enabled, then run this command again."
                }
                throw "winget could not install OpenSSH (exit $wingetExit)."
            }
        }
    }
    Set-Service sshd -StartupType Automatic
    Start-Service sshd
    $sid = (New-Object Security.Principal.NTAccount('__ACCOUNT__')).Translate([Security.Principal.SecurityIdentifier])
    $admins = Get-LocalGroupMember -SID 'S-1-5-32-544' -ErrorAction SilentlyContinue | ForEach-Object { $_.SID.Value }
    if ($admins -contains $sid.Value) {
        $file = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
        $grants = '*S-1-5-32-544:F', '*S-1-5-18:F'
    } else {
        $file = Join-Path '__PROFILE__' '.ssh\authorized_keys'
        $grants = "*$($sid.Value):F", '*S-1-5-18:F'
        New-Item -ItemType Directory -Force (Split-Path $file) | Out-Null
    }
    $text = if (Test-Path $file) { [IO.File]::ReadAllText($file) } else { '' }
    if (($text -split '\r?\n') -notcontains '__KEY__') {
        if ($text -and -not $text.EndsWith("`n")) { $text = "`r`n" } else { $text = '' }
        [IO.File]::AppendAllText($file, $text + "__KEY__`r`n")
    }
    & icacls $file /inheritance:r /grant $grants | Out-Null
    if ($LASTEXITCODE) { throw 'Could not set the permissions of the key file.' }
} catch {
    Write-Host "Could not finish: $_"
    if (-not $env:ODYSSEUS_SAME_WINDOW) { Read-Host 'Press Enter to close' }
    exit 1
}
'@
$account = [Security.Principal.WindowsIdentity]::GetCurrent()
$setup = $setup.Replace('__ACCOUNT__', $account.Name.Replace("'", "''")).Replace('__PROFILE__', $env:USERPROFILE.Replace("'", "''")).Replace('__KEY__', $key)
$arguments = '-NoProfile', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($setup))
$elevated = ([Security.Principal.WindowsPrincipal]$account).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($elevated) {
    $env:ODYSSEUS_SAME_WINDOW = '1'
    & powershell @arguments
    $code = $LASTEXITCODE
    Remove-Item Env:ODYSSEUS_SAME_WINDOW
} else {
    try { $code = (Start-Process powershell -Verb RunAs -ArgumentList $arguments -Wait -PassThru).ExitCode }
    catch { Write-Host 'Windows did not get permission, so nothing was changed. Run this command again and choose Yes.'; return }
}
if ($code) { Write-Host 'SSH is not set up. Fix the problem shown above, then run this command again.'; return }

if (-not (Test-Python)) {
    if (Confirm-Step 'Install Python? Cookbook needs it to download and run models') {
        & winget install --id Python.Python.3.12 -e --silent --accept-source-agreements --accept-package-agreements
        if ($LASTEXITCODE) { Write-Host 'Python was not installed. Get it from https://www.python.org/downloads/windows/ and tick "Add python.exe to PATH".' }
        # The SSH service only sees the new PATH after a restart.
        else { Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile', '-Command', 'Restart-Service sshd' -Wait }
    }
}

& docker exec $Container sh -c "umask 022; echo $user windows > /app/data/cookbook_this_computer"
if ($LASTEXITCODE) { Write-Host 'Could not tell Odysseus about this PC. Check that Docker is running, then run this command again.'; return }
Write-Host 'Done. Go back to Cookbook, it connects by itself.'
Write-Host 'To undo this later, remove the odysseus-cookbook line from C:\ProgramData\ssh\administrators_authorized_keys or .ssh\authorized_keys in your user folder.'
