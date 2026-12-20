[CmdletBinding()]
param([string]$Stamp = (Get-Date -Format 'yyyyMMdd'), [switch]$DryRun)

$ErrorActionPreference = 'Stop'
$Vault = if ($env:ARIADNE_VAULT_ROOT) { (Resolve-Path -LiteralPath $env:ARIADNE_VAULT_ROOT).Path } else { Split-Path -Parent $PSScriptRoot }
Push-Location $Vault
try {
    . (Join-Path $PSScriptRoot 'Resolve-AriadnePython.ps1')
    $Arguments = @((Join-Path $PSScriptRoot 'audit_v2_failures.py'), '--vault', $Vault, '--stamp', $Stamp)
    if ($DryRun) { $Arguments += '--dry-run' }
    & $AriadnePythonCommand @AriadnePythonPrefixArguments @Arguments
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
