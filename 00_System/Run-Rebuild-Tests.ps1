[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$Vault = Split-Path -Parent $PSScriptRoot
Push-Location $PSScriptRoot
try {
    . (Join-Path $PSScriptRoot 'Resolve-AriadnePython.ps1')
    Write-Host 'Knowledge Vault v2 regression tests (temporary fixtures; no live ingestion).'
    & $AriadnePythonCommand @AriadnePythonPrefixArguments -m unittest `
        (Join-Path $PSScriptRoot 'test_ollama_adapter.py') `
        (Join-Path $PSScriptRoot 'test_rebuild_lock.py') `
        (Join-Path $PSScriptRoot 'test_rebuild_foundation.py') `
        (Join-Path $PSScriptRoot 'test_rebuild_safeguards.py') `
        (Join-Path $PSScriptRoot 'test_full_vault_rebuild.py') `
        (Join-Path $PSScriptRoot 'test_chronology_retrieval.py') `
        (Join-Path $PSScriptRoot 'test_daily_v2_selection.py') `
        (Join-Path $PSScriptRoot 'test_source_lifecycle.py') `
        (Join-Path $PSScriptRoot 'test_daily_source_coverage.py') `
        (Join-Path $PSScriptRoot 'test_daily_pause.py') `
        (Join-Path $PSScriptRoot 'test_ingest_boundaries.py') `
        (Join-Path $PSScriptRoot 'test_daily_catalogue_chronology.py') `
        (Join-Path $PSScriptRoot 'test_daily_revision_integration.py') `
        (Join-Path $PSScriptRoot 'test_daily_catalogue_schema.py') `
        (Join-Path $PSScriptRoot 'test_daily_outcome_reporting.py') `
        (Join-Path $PSScriptRoot 'test_embedding_publication.py') `
        (Join-Path $PSScriptRoot 'test_vault_v2_operations.py') `
        (Join-Path $PSScriptRoot 'test_citations.py') `
        (Join-Path $PSScriptRoot 'test_retrieval_evaluation.py')
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
