param([int]$Port = 8014)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $projectRoot
try {
    & '.\.venv\Scripts\python.exe' -m reconcile_ai.service --serve --port $Port
    if ($LASTEXITCODE -ne 0) { throw 'The local API did not start or exited with an error.' }
}
finally {
    Pop-Location
}
