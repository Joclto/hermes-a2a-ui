# Runs the hermes-a2a-ui test suite against a Hermes checkout (the official contribution
# workflow: tests import the real core code via PYTHONPATH):
#   1. the Python backend suite (pytest, includes the desktop-plugin tests), and
#   2. the desktop/plugin.js registration + render smoke harness (Node vm, stub SDK).
#
# Required environment (no machine-specific paths are hard-coded in this repo):
#   HERMES_AGENT_REPO   path to a hermes-agent checkout (becomes PYTHONPATH)
#   HERMES_VENV_PYTHON  the Hermes venv interpreter (has fastapi/pydantic/httpx)
#
# Optional:
#   HERMES_TEST_DEPS    where pytest is installed for the tests (default <repo>/.test-deps)
#
# Usage:  powershell -ExecutionPolicy Bypass -File scripts\test.ps1 [pytest args...]

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$HermesRepo = $env:HERMES_AGENT_REPO
$VenvPython = $env:HERMES_VENV_PYTHON
if (-not $HermesRepo) {
    Write-Error "Set HERMES_AGENT_REPO to your hermes-agent checkout path."
}
if (-not $VenvPython) {
    Write-Error "Set HERMES_VENV_PYTHON to the Hermes venv python.exe path."
}

$TestDeps = if ($env:HERMES_TEST_DEPS) { $env:HERMES_TEST_DEPS } else { Join-Path $RepoRoot ".test-deps" }
if (-not (Test-Path (Join-Path $TestDeps "pytest"))) {
    & $VenvPython -m pip install --target $TestDeps pytest
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$env:PYTHONPATH = "$HermesRepo$([System.IO.Path]::PathSeparator)$TestDeps"
# Never write __pycache__ into the Hermes checkout the tests import.
$env:PYTHONDONTWRITEBYTECODE = "1"

Set-Location $RepoRoot
& $VenvPython -m pytest -q @args
$PytestExit = $LASTEXITCODE
if ($PytestExit -ne 0) { exit $PytestExit }

# Desktop half: registration + render smoke over desktop/plugin.js (Node vm, stub SDK).
# The pytest suite runs the same harness; this direct run keeps it runnable standalone.
$DesktopPlugin = Join-Path $RepoRoot "desktop\plugin.js"
$SmokeHarness = Join-Path $RepoRoot "tests\desktop_plugin_smoke.mjs"
if ((Test-Path $DesktopPlugin) -and (Test-Path $SmokeHarness)) {
    & node --experimental-vm-modules $SmokeHarness $DesktopPlugin
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
exit 0
