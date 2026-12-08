$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
Push-Location -LiteralPath $projectRoot
try {
    & (Join-Path $PSScriptRoot 'Setup-IatAgent.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'IAT environment setup failed.' }
    & $venvPython -m reconcile_ai.service --init
    if ($LASTEXITCODE -ne 0) { throw 'Private local API credentials could not be initialized.' }
    & $venvPython -m reconcile_ai.service --check
    if ($LASTEXITCODE -ne 0) { throw 'Service environment/configuration checks did not pass.' }
    Write-Output 'Service environment and local credentials are ready. No server or model was started by setup.'
}
finally {
    Pop-Location
}
