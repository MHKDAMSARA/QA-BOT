# Real-phone checks of QA Bot's virtual Android phone on Windows (a desktop or laptop). Read README.md next to it.
#
#   powershell -ExecutionPolicy Bypass -File tests\real_phone\run.ps1             # every check
#   powershell -ExecutionPolicy Bypass -File tests\real_phone\run.ps1 kill e2e    # some checks
#   powershell -ExecutionPolicy Bypass -File tests\real_phone\run.ps1 e2e -Rounds 3
#
# It needs Python 3.12 or newer. The first time it sets up its own Python environment (with uv and the
# locked packages of uv.lock) in %LOCALAPPDATA%\qa-bot\real-phone, so the .venv of the project is not touched.
param(
    [Parameter(Position = 0, ValueFromRemainingArguments = $true)][string[]]$Checks = @(),
    [int]$Rounds = 1
)
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$kit = Join-Path $env:LOCALAPPDATA "qa-bot\real-phone"
$tools = Join-Path $kit "tools"
$uv = Join-Path $tools "Scripts\uv.exe"

# An active virtual environment (also a broken one) is not the Python of this kit.
Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue

function Find-Python {
    $tries = @(@("py", "-3"), @("python"), @("python3"))
    foreach ($try in $tries) {
        if (-not (Get-Command $try[0] -ErrorAction SilentlyContinue)) { continue }
        $rest = @($try | Select-Object -Skip 1)
        try {
            $exe = & $try[0] @rest -c "import sys; print(sys.executable if sys.version_info >= (3, 12) else '')" 2>$null
        } catch {
            continue
        }
        if ($LASTEXITCODE -eq 0 -and "$exe".Trim()) { return "$exe".Trim() }
    }
    return ""
}

$python = Find-Python
if (-not $python) {
    Write-Host "Python 3.12 or newer is needed: get it from https://www.python.org/downloads/ and run this again."
    exit 2
}
Write-Host "Python: $python"

if (-not (Test-Path $uv)) {
    Write-Host "Setting up the tools of the kit in $tools (once)..."
    & $python -m venv $tools
    if ($LASTEXITCODE -ne 0) { Write-Host "Python could not make a virtual environment."; exit 2 }
    & (Join-Path $tools "Scripts\python.exe") -m pip install --disable-pip-version-check --quiet uv
    if ($LASTEXITCODE -ne 0) { Write-Host "uv could not be installed (is there a network?)."; exit 2 }
}

$env:UV_PROJECT_ENVIRONMENT = Join-Path $kit "env"
$env:UV_LINK_MODE = "copy"
$arguments = @("run", "--project", $repo, "--frozen", "--python", $python, "python", (Join-Path $PSScriptRoot "realcheck.py")) + $Checks + @("--rounds", "$Rounds")
& $uv @arguments
exit $LASTEXITCODE
