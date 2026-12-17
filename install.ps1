<#
.SYNOPSIS
Install Vigil natively on Windows for one Amplifier Constellation agent.

.DESCRIPTION
Creates a private Vigil home (%LOCALAPPDATA%\vigil\<slug>), isolated Python venv,
pinned Windows agent-runtime.exe, and a per-user Windows Scheduled Task (no admin required).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Name,
    [string]$Slug = "",
    [string]$HomeDir = "",
    [string]$Workspace = "",
    [string]$Owner = "",
    [string]$OsUser = $env:USERNAME,
    [string]$Timezone = "UTC",
    [string[]]$Identity = @(),
    [int]$McpPort = 47821,
    [string]$Profile = "",
    [string]$WorkiqUrl = "",
    [string]$EngineVersion = "",
    [string]$EngineSource = "",
    [switch]$AllowUnpinned,
    [switch]$NoEngine,
    [switch]$NoService,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not $Slug) {
    $Slug = ($Name.ToLower() -replace '[^a-z0-9]+', '-').Trim('-')
    if (-not $Slug) { throw "Name must contain at least one letter or digit." }
}
if (-not $HomeDir) {
    $HomeDir = Join-Path $env:LOCALAPPDATA "vigil\$Slug"
}
if (-not $Owner) {
    $Owner = $env:USERNAME
}
$TaskName = "Vigil-$Slug"

if ($DryRun) {
    Write-Output "Home: $HomeDir"
    Write-Output "Task: $TaskName (per-user Windows Scheduled Task, LogonTrigger + RestartOnFailure)"
    python -c "import sys; sys.path.insert(0, r'$RepoRoot\src'); from pathlib import Path; from vigil.installation import windows_task_xml; sys.stdout.write(windows_task_xml(Path(r'$HomeDir'), '$Slug').decode('utf-16'))"
    exit 0
}

New-Item -ItemType Directory -Force -Path $HomeDir | Out-Null
$VenvDir = Join-Path $HomeDir "venv"
$VigilExe = Join-Path $VenvDir "Scripts\vigil.exe"

if (-not (Test-Path $VigilExe)) {
    $VenvPy = Join-Path $VenvDir "Scripts\python.exe"
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        & uv venv --python 3.12 $VenvDir
        & uv pip install --native-tls --python $VenvPy $RepoRoot
        if ($LASTEXITCODE -ne 0) {
            # Fallback to pip so corporate pip.ini mirrors work seamlessly.
            & $VenvPy -m ensurepip
            & $VenvPy -m pip install $RepoRoot
        }
    } else {
        & python -m venv $VenvDir
        & (Join-Path $VenvDir "Scripts\pip.exe") install $RepoRoot
    }
    if (-not (Test-Path $VigilExe)) { throw "Vigil installation failed: $VigilExe not found." }
}

$InitArgs = @("--home", $HomeDir, "init", "--name", $Name, "--owner-name", $Owner, "--os-user", $OsUser, "--timezone", $Timezone, "--mcp-port", "$McpPort")
if ($Workspace) { $InitArgs += @("--workspace", $Workspace) }
if ($Profile) { $InitArgs += @("--profile", $Profile) }
if ($WorkiqUrl) { $InitArgs += @("--workiq-url", $WorkiqUrl) }
foreach ($id in $Identity) { $InitArgs += @("--identity", $id) }

if (-not (Test-Path (Join-Path $HomeDir "vigil.toml"))) {
    & $VigilExe @InitArgs
    if ($LASTEXITCODE -ne 0) { throw "vigil init failed with exit code $LASTEXITCODE." }
}

if (-not $NoEngine) {
    $EngArgs = @("--home", $HomeDir, "engine", "install")
    if ($EngineVersion) { $EngArgs += @("--version", $EngineVersion) }
    if ($EngineSource) { $EngArgs += @("--source", $EngineSource) }
    if ($AllowUnpinned) { $EngArgs += "--allow-unpinned" }
    & $VigilExe @EngArgs
    if ($LASTEXITCODE -ne 0) { throw "vigil engine install failed with exit code $LASTEXITCODE." }
}

if (-not $NoService) {
    $XmlPath = Join-Path $HomeDir "run\vigil-task.xml"
    $WinUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    & (Join-Path $VenvDir "Scripts\python.exe") -m vigil.installation --home $HomeDir --slug $Slug --platform windows --user $WinUser --output $XmlPath
    if ($LASTEXITCODE -ne 0) { throw "Failed to render Windows Scheduled Task XML (exit $LASTEXITCODE)." }
    & schtasks /Create /F /TN $TaskName /XML $XmlPath | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "schtasks /Create failed for $TaskName (exit $LASTEXITCODE)." }
    Write-Output "Registered Windows Scheduled Task: $TaskName"
}

Write-Output "Vigil installed natively at $HomeDir"
if ($NoService) {
    Write-Output "Run daemon manually: `"$VigilExe`" --home `"$HomeDir`" serve"
} else {
    Write-Output "Start daemon now: schtasks /Run /TN $TaskName"
}
