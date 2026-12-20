$AriadnePythonCommand = $null
$AriadnePythonPrefixArguments = @()

$pythonCandidates = @(
    $env:ARIADNE_PYTHON
) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) }

if ($pythonCandidates) {
    $selectedPython = $pythonCandidates | Select-Object -First 1
    $AriadnePythonCommand = (Resolve-Path -LiteralPath $selectedPython).Path
}
else {
    $pyCommand = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyCommand) {
        $AriadnePythonCommand = $pyCommand.Source
        $AriadnePythonPrefixArguments = @('-3')
    }
    else {
        $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($pythonCommand) {
            $AriadnePythonCommand = $pythonCommand.Source
        }
    }
}

if (-not $AriadnePythonCommand) {
    throw 'No usable Python runtime was found. Set ARIADNE_PYTHON or install Python.'
}
