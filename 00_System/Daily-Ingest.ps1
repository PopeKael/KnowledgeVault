[CmdletBinding()]
param([switch]$DryRun, [switch]$Pause, [string]$ResumeRun, [string]$ControlFile, [switch]$Background)

$ErrorActionPreference = 'Stop'
$Vault = if ($env:ARIADNE_VAULT_ROOT) { (Resolve-Path -LiteralPath $env:ARIADNE_VAULT_ROOT).Path } else { Split-Path -Parent $PSScriptRoot }
$env:ARIADNE_VAULT_ROOT = $Vault
Push-Location $Vault
try {
    . (Join-Path $PSScriptRoot 'Resolve-AriadnePython.ps1')
    $Arguments = @((Join-Path $PSScriptRoot 'daily_rebuild_ingest.py'), '--vault', $Vault)
    if ($DryRun) { $Arguments += '--dry-run' }
    if ($Pause) { $Arguments += '--pause' }
    if ($ResumeRun) { $Arguments += @('--resume', $ResumeRun) }
    if ($ControlFile) { $Arguments += @('--control-file', $ControlFile) }
    if ($Background) { $Arguments += '--background' }
    & $AriadnePythonCommand @AriadnePythonPrefixArguments @Arguments
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
