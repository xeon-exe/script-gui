param(
    [string]$WorkspacePath = "",
    [switch]$SkipToolInstall
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginSource = Join-Path $RepoRoot "plugin"

if (-not (Test-Path $PluginSource)) {
    throw "Plugin directory not found at '$PluginSource'."
}

if (-not $SkipToolInstall) {
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($uvCmd) {
        Write-Host "Installing script-gui CLI via uv..."
        & uv tool install --force $RepoRoot
        if ($LASTEXITCODE -ne 0) {
            throw "uv tool install failed with exit code $LASTEXITCODE."
        }
    } else {
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $pyCmd) {
            throw "Neither 'uv' nor 'python' was found on PATH. Install uv (https://docs.astral.sh/uv/) and try again."
        }
        Write-Host "uv not found; installing script-gui via pip..."
        & python -m pip install --upgrade $RepoRoot
        if ($LASTEXITCODE -ne 0) {
            throw "pip install failed with exit code $LASTEXITCODE."
        }
    }
}

if ($WorkspacePath.Trim()) {
    $TargetDir = Join-Path (Resolve-Path $WorkspacePath).Path ".agents\plugins\script-gui"
} else {
    $TargetDir = Join-Path $env:USERPROFILE ".gemini\config\plugins\script-gui"
}

if (Test-Path $TargetDir) {
    Remove-Item -Path $TargetDir -Recurse -Force
}
New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
Copy-Item -Path (Join-Path $PluginSource "*") -Destination $TargetDir -Recurse -Force

Write-Host "Installed Script GUI plugin files to: $TargetDir"

$cliCmd = Get-Command script-gui -ErrorAction SilentlyContinue
if (-not $cliCmd) {
    $uvLocalBin = Join-Path $env:USERPROFILE ".local\bin\script-gui.exe"
    if (Test-Path $uvLocalBin) {
        Write-Warning "'script-gui' is installed at '$uvLocalBin' but not yet on PATH. Run 'uv tool update-shell' or restart your terminal."
    } else {
        Write-Warning "'script-gui' was not detected on PATH. Ensure your Python/uv scripts folder is on PATH."
    }
}

Write-Host "Done. Reload plugins or restart Antigravity to activate Script GUI."
