# Shares a folder of this PC with an Odysseus container, or stops sharing.
# The Workspace window shows the command that runs this in PowerShell on the PC itself.
param([Parameter(Mandatory)][string]$Container)
$ErrorActionPreference = 'Stop'

$details = (& docker inspect $Container | Out-String | ConvertFrom-Json)
$labels = @($details)[0].Config.Labels
$install = $labels.'com.docker.compose.project.working_dir'
$project = $labels.'com.docker.compose.project'
$files = $labels.'com.docker.compose.project.config_files'
if (-not $files -or -not $install -or -not (Test-Path -LiteralPath (Join-Path $install 'docker\host-workspace.yml'))) {
    Write-Host 'Could not find the Odysseus folder on this PC. Update Odysseus, start it with docker compose up -d, then copy the command again.'
    return
}

Write-Host 'Odysseus runs in Docker and only sees its own files. You can share one folder with it.'
Write-Host 'The agent can then read, change and delete everything in that folder, including any passwords or keys kept there.'
$folder = (Read-Host "Folder to share, or none to stop sharing [$HOME]").Trim().Trim('"')
if (-not $folder) { $folder = $HOME }

$overlay = 'docker/host-workspace.yml'
$list = @($files -split ',' | ForEach-Object {
    $file = $_
    if ($file.StartsWith("$install\", [StringComparison]::OrdinalIgnoreCase)) { $file = $file.Substring($install.Length + 1) }
    $file.Replace('\', '/')
} | Where-Object { $_ -ne $overlay })

if ($folder -eq 'none') {
    $folder = ''
} else {
    if (-not (Test-Path -LiteralPath $folder -PathType Container)) { Write-Host 'That folder does not exist. Nothing was changed.'; return }
    $folder = (Resolve-Path -LiteralPath $folder).ProviderPath.TrimEnd('\')
    if ($folder -notmatch '^[A-Za-z]:\\') { Write-Host 'Choose a folder on this PC, not a whole disk or a network folder. Nothing was changed.'; return }
    if ($folder.Contains("'")) { Write-Host 'That folder has a quote in its name, which Docker cannot use. Nothing was changed.'; return }
    $list += $overlay
    if ((Read-Host "Share $folder and restart Odysseus? [y/N]") -notmatch '^\s*y') { Write-Host 'Nothing was changed.'; return }
}

$settings = Join-Path $install '.env'
$before = if (Test-Path -LiteralPath $settings) { [IO.File]::ReadAllText($settings) } else { '' }
$lines = @($before -split '\r?\n' | Where-Object { $_ -notmatch '^\s*(COMPOSE_FILE|ODYSSEUS_HOST_WORKSPACE_DIR)\s*=' })
$text = ($lines -join "`n").TrimEnd()
if ($text) { $text += "`n" }
$text += "COMPOSE_FILE='$($list -join ';')'`n"
if ($folder) { $text += "ODYSSEUS_HOST_WORKSPACE_DIR='$($folder.Replace('\', '/'))'`n" }

function Start-Odysseus {
    # Docker reports progress on stderr, which Windows PowerShell would treat as a failure.
    $ErrorActionPreference = 'Continue'
    Remove-Item Env:COMPOSE_FILE, Env:ODYSSEUS_HOST_WORKSPACE_DIR -ErrorAction SilentlyContinue
    & docker compose -p $project up -d --no-deps odysseus 2>&1 | ForEach-Object { Write-Host "$_" }
    $LASTEXITCODE -eq 0
}
Push-Location -LiteralPath $install
try {
    [IO.File]::WriteAllText($settings, $text)
    if (-not (Start-Odysseus)) {
        [IO.File]::WriteAllText($settings, $before)
        $null = Start-Odysseus
        Write-Host 'Docker could not share that folder, so the old settings are back. The reason is shown above.'
        return
    }
} finally { Pop-Location }
if (-not $folder) { Write-Host 'Done. Nothing on this PC is shared any more.'; return }
Write-Host "Done. Go back to Odysseus, new chats start in $folder."
Write-Host 'To stop sharing, run the same command and type none.'
