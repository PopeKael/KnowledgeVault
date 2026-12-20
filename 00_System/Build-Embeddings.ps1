[CmdletBinding()]
param([switch]$Rebuild, [switch]$Status, [switch]$DryRun, [switch]$CalibrateRuntimeProfile, [string]$Model)

if ($Rebuild -and $Status) { throw 'Use either -Rebuild or -Status, not both.' }
. (Join-Path $PSScriptRoot 'Resolve-AriadnePython.ps1')
$Arguments = @((Join-Path $PSScriptRoot 'build_embeddings.py'))
if ($Rebuild) { $Arguments += '--rebuild' }
if ($Status) { $Arguments += '--status' }
if ($DryRun) { $Arguments += '--dry-run' }
if ($CalibrateRuntimeProfile) { $Arguments += '--calibrate-runtime-profile' }
if ($Model) { $Arguments += @('--model', $Model) }
& $AriadnePythonCommand @AriadnePythonPrefixArguments @Arguments
exit $LASTEXITCODE
