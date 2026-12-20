[CmdletBinding()]
param([switch]$DryRun, [string]$ControlFile)

$ErrorActionPreference = 'Stop'
$Vault = if ($env:ARIADNE_VAULT_ROOT) { (Resolve-Path -LiteralPath $env:ARIADNE_VAULT_ROOT).Path } else { Split-Path -Parent $PSScriptRoot }
Push-Location $Vault
try {
    . (Join-Path $PSScriptRoot 'Resolve-AriadnePython.ps1')
    $Arguments = @((Join-Path $PSScriptRoot 'full_vault_rebuild.py'), '--vault', $Vault)
    if ($DryRun) { $Arguments += '--dry-run' }
    if ($ControlFile) { $Arguments += @('--control-file', $ControlFile) }
    & $AriadnePythonCommand @AriadnePythonPrefixArguments @Arguments
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
