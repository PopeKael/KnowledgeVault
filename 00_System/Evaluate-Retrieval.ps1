[CmdletBinding()]
param([int]$Limit = 5)

$ErrorActionPreference = 'Stop'
$Vault = if ($env:ARIADNE_VAULT_ROOT) { (Resolve-Path -LiteralPath $env:ARIADNE_VAULT_ROOT).Path } else { Split-Path -Parent $PSScriptRoot }
Push-Location $Vault
try {
    . (Join-Path $PSScriptRoot 'Resolve-AriadnePython.ps1')
    & $AriadnePythonCommand @AriadnePythonPrefixArguments (Join-Path $PSScriptRoot 'evaluate_retrieval.py') --limit $Limit
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
