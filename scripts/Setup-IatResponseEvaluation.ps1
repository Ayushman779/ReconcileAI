$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$environment = Join-Path $project '.venv-response-evaluation'
$python = Join-Path $environment 'Scripts\python.exe'
$runtime = Join-Path $project '.runtime'
$cache = Join-Path $project '.cache\uv'
$index = 'https://artifactory.oci.oraclecorp.com/api/pypi/global-release-pypi/simple'
$previousRuntime = $env:UV_PYTHON_INSTALL_DIR

try {
    $env:UV_PYTHON_INSTALL_DIR = $runtime
    if (-not (Test-Path -LiteralPath $python)) {
        uv python install 3.13 --no-bin --no-registry --cache-dir $cache --no-config
        if ($LASTEXITCODE -ne 0) { throw 'Python 3.13 could not be installed.' }
        uv venv $environment --python 3.13 --no-python-downloads --cache-dir $cache --no-config
        if ($LASTEXITCODE -ne 0) { throw 'The response evaluation environment could not be created.' }
    }
    $version = & $python -c 'import sys; print(*sys.version_info[:2], sep=chr(46))'
    if ($LASTEXITCODE -ne 0 -or $version -ne '3.13') { throw 'The evaluation environment requires Python 3.13.' }

    uv pip install --python $python --index-url $index --cache-dir $cache --no-config --only-binary ':all:' -r (Join-Path $project 'requirements-response-evaluation.txt')
    if ($LASTEXITCODE -ne 0) { throw 'The response evaluation dependencies could not be installed.' }

    # Only the local RAG scorer is used from IAT. Its hosted dependencies have
    # incompatible pins with Jishnu and are outside this isolated command.
    uv pip install --python $python --index-url $index --cache-dir $cache --no-config --no-deps -r (Join-Path $project 'requirements-evaluation.txt')
    if ($LASTEXITCODE -ne 0) { throw 'The IAT scorer could not be installed.' }
}
finally {
    $env:UV_PYTHON_INSTALL_DIR = $previousRuntime
}
