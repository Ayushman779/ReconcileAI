param(
    [string]$WheelDirectory = ""
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
$cacheDirectory = Join-Path $projectRoot '.cache\uv'
$runtimeDirectory = Join-Path $projectRoot '.runtime'
$requirementsPath = Join-Path $projectRoot 'requirements-iat.lock.txt'
if (-not (Test-Path -LiteralPath $requirementsPath)) {
    $requirementsPath = Join-Path $projectRoot 'requirements-agent.lock.txt'
}
if (-not (Test-Path -LiteralPath $requirementsPath)) {
    $requirementsPath = Join-Path $projectRoot 'requirements-agent.txt'
}
$uvExecutable = (Get-Command uv -ErrorAction Stop).Source
$previousRuntimeDirectory = $env:UV_PYTHON_INSTALL_DIR

Push-Location -LiteralPath $projectRoot
try {
    if (Test-Path -LiteralPath $venvPython) {
        $versionCheck = & $venvPython -c 'import sys; print(*sys.version_info[:2], sep=chr(46))'
        if ($LASTEXITCODE -ne 0 -or $versionCheck -ne '3.12') {
            throw 'The existing project environment is not a working Python 3.12 environment. It was left unchanged.'
        }
    } else {
        $env:UV_PYTHON_INSTALL_DIR = $runtimeDirectory
        & $uvExecutable python install 3.12 --install-dir $runtimeDirectory --no-bin --no-registry --cache-dir $cacheDirectory --no-config
        if ($LASTEXITCODE -ne 0) { throw 'Python 3.12 could not be downloaded.' }
        & $uvExecutable venv '.venv' --python 3.12 --no-python-downloads --cache-dir $cacheDirectory --no-config
        if ($LASTEXITCODE -ne 0) { throw 'The project environment could not be created.' }
    }

    if ($WheelDirectory) {
        $wheelPath = (Resolve-Path -LiteralPath $WheelDirectory).Path
        & $uvExecutable pip install --python $venvPython --no-index --find-links $wheelPath --requirement $requirementsPath --only-binary ':all:' --cache-dir $cacheDirectory --no-config
    } else {
        & $uvExecutable pip install --python $venvPython --index-url 'https://artifactory.oci.oraclecorp.com/api/pypi/global-release-pypi/simple' --requirement $requirementsPath --only-binary ':all:' --cache-dir $cacheDirectory --no-config
    }
    if ($LASTEXITCODE -ne 0) { throw 'IAT packages could not be installed. Check Oracle network access or supply an approved local wheel folder.' }

    & $venvPython -m reconcile_ai.agent --check
    if ($LASTEXITCODE -ne 0) { throw 'The native IAT configuration check did not pass. No model run was attempted.' }
    & $venvPython -m unittest discover -s tests
    if ($LASTEXITCODE -ne 0) { throw 'Project tests did not pass.' }
    Write-Output 'Python 3.12 and the IAT agent configuration are ready. Setup did not run a model.'
}
finally {
    $env:UV_PYTHON_INSTALL_DIR = $previousRuntimeDirectory
    Pop-Location
}
