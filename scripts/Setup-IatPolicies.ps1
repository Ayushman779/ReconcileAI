$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'

Push-Location -LiteralPath $projectRoot
try {
    # The agent helper prefers the complete Step 3 lock, validates the actual
    # Python version, imports the SDKs and runs the offline application tests.
    & (Join-Path $PSScriptRoot 'Setup-IatAgent.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'IAT environment setup failed.' }
    & $venvPython -m reconcile_ai.policies --check
    if ($LASTEXITCODE -ne 0) { throw 'Offline policy corpus/SDK checks did not pass.' }
    Write-Output 'Policy SDKs and reviewed demo corpus are ready. Database provisioning and ingestion are separate explicit steps.'
}
finally {
    Pop-Location
}
