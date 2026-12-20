[CmdletBinding(SupportsShouldProcess)]
param([Parameter(Mandatory = $true)][string]$Message)
$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
& git -C $Repo diff --cached --quiet
if ($LASTEXITCODE -eq 0) { throw 'Stage reviewed framework changes first.' }
if ($LASTEXITCODE -ne 1) { throw 'Unable to inspect staged changes.' }
& python (Join-Path $PSScriptRoot 'privacy_check.py') --staged --repo $Repo
if ($LASTEXITCODE -ne 0) { throw 'Privacy check failed.' }
if ($PSCmdlet.ShouldProcess($Repo, 'Commit reviewed staged changes')) {
    & git -C $Repo commit -m $Message
    if ($LASTEXITCODE -ne 0) { throw 'Commit failed.' }
}
