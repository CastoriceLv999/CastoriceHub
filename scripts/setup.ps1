<#
.SYNOPSIS
Sets up the development environment for Castorice Hub in this folder.

.DESCRIPTION
1. Creates .venv with Python 3.13 and installs the pinned backend packages
   (castorice_backend/requirements-dev.txt, constrained by requirements-lock.txt).
2. Installs the frontend packages (castorice_vue) with npm ci.
3. Checks for Tesseract OCR, which the backend uses for local OCR.

Safe to run again: an existing .venv is reused and brought up to date.
Apart from the usual pip and npm download caches in your user
profile, nothing outside this folder is changed.

.PARAMETER Python
Python 3.13 interpreter used to create .venv. Defaults to $env:CASTORICE_PYTHON,
then the py launcher (py -3.13), then python.exe on PATH.

.PARAMETER Proxy
HTTP proxy for downloads in this run only, for example http://127.0.0.1:7897.
Used by pip and npm. Your shell is left unchanged.

.EXAMPLE
.\scripts\setup.ps1
#>
[CmdletBinding()]
param(
    [string]$Python = $env:CASTORICE_PYTHON,
    [string]$Proxy
)
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot -Parent
$venv = Join-Path $root '.venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'
$backend = Join-Path $root 'castorice_backend'
$requiredPython = '3.13'
$minimumNode = [version]'22.12.0'

function Write-Step([string]$Text) { Write-Host "==> $Text" -ForegroundColor Cyan }

# Native tools such as pip and npm print warnings and progress on stderr. Windows PowerShell
# turns captured stderr into errors, so stderr is shown as plain text and only the exit code
# decides success.
function Invoke-Native([string]$File, [string[]]$Arguments, [string]$Failure) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $File @Arguments 2>&1 | ForEach-Object { "$_" } }
    finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0) { throw "$Failure (exit code $LASTEXITCODE)" }
}

# Runs a native command for its output only. Returns $null if it fails.
function Get-NativeOutput([string]$File, [string[]]$Arguments) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $output = & $File @Arguments 2>$null }
    finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0) { return $null }
    return $output
}

function Get-PythonVersion([string]$Executable) {
    $text = Get-NativeOutput $Executable @('-c', 'import sys; print(sys.version_info[0], sys.version_info[1])')
    if (-not $text) { return $null }
    return ("$text".Trim() -replace ' ', '.')
}

function Resolve-BasePython {
    if ($Python) {
        if (-not (Test-Path -LiteralPath $Python)) { throw "Python not found: $Python" }
        return (Resolve-Path -LiteralPath $Python).Path
    }
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($launcher) {
        $found = Get-NativeOutput $launcher.Source @("-$requiredPython", '-c', 'import sys; print(sys.executable)')
        if ($found) { return "$found".Trim() }
    }
    $onPath = Get-Command python.exe -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notlike '*\WindowsApps\*' } | Select-Object -First 1
    if ($onPath) { return $onPath.Source }
    throw "Python $requiredPython was not found. Pass -Python <path to python.exe> or set CASTORICE_PYTHON."
}

# Proxy settings apply to this script and the tools it starts, and are restored afterwards.
$proxyVariables = 'HTTP_PROXY', 'HTTPS_PROXY'
$savedEnvironment = @{}
foreach ($name in $proxyVariables) { $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }

try {
    if ($Proxy) {
        Write-Step "Using proxy $Proxy for downloads"
        $env:HTTP_PROXY = $Proxy
        $env:HTTPS_PROXY = $Proxy
    }

    # 1. Python environment
    if (Test-Path -LiteralPath $venvPython) {
        Write-Step 'Reusing .venv'
    } else {
        $basePython = Resolve-BasePython
        $baseVersion = Get-PythonVersion $basePython
        if ($baseVersion -ne $requiredPython) {
            throw "Python $requiredPython is required, but $basePython is version $baseVersion."
        }
        Write-Step "Creating .venv with $basePython"
        Invoke-Native $basePython @('-m', 'venv', $venv) 'Could not create .venv'
    }
    $venvVersion = Get-PythonVersion $venvPython
    if ($venvVersion -ne $requiredPython) {
        throw ".venv uses Python $venvVersion, but $requiredPython is required. Delete .venv and run this script again."
    }

    Write-Step 'Installing backend packages'
    $pipArguments = @('-m', 'pip', 'install', '--disable-pip-version-check', '--no-input',
        '-r', (Join-Path $backend 'requirements-dev.txt'))
    $lock = Join-Path $backend 'requirements-lock.txt'
    if (Test-Path -LiteralPath $lock) { $pipArguments += @('-c', $lock) }
    Invoke-Native $venvPython $pipArguments 'Installing backend packages failed'

    # 2. Node packages
    $node = Get-Command node.exe -ErrorAction SilentlyContinue
    if (-not $node) { throw "Node.js $minimumNode or newer is required and was not found on PATH." }
    $nodeVersion = [version]("$(Get-NativeOutput $node.Source @('--version'))".Trim().TrimStart('v'))
    if ($nodeVersion -lt $minimumNode) { throw "Node.js $minimumNode or newer is required; found $nodeVersion." }
    $npm = (Get-Command npm.cmd -ErrorAction Stop).Source

    Write-Step 'Installing the web UI (npm ci)'
    Push-Location (Join-Path $root 'castorice_vue')
    try { Invoke-Native $npm @('ci', '--no-audit', '--no-fund') 'npm ci failed in castorice_vue' }
    finally { Pop-Location }

    # 3. Tesseract (optional, used for local OCR)
    $tesseract = Get-Command tesseract.exe -ErrorAction SilentlyContinue
    if (-not $tesseract) {
        Write-Warning 'Tesseract OCR is not on PATH. Local OCR of images and scanned PDFs will not work.'
    } else {
        $languages = @(Get-NativeOutput $tesseract.Source @('--list-langs')) | ForEach-Object { "$_".Trim() }
        $missing = @('chi_sim', 'eng') | Where-Object { $languages -notcontains $_ }
        if ($missing) { Write-Warning "Tesseract is missing language packs: $($missing -join ', ')." }
    }

    Write-Host ''
    Write-Host 'Setup complete.' -ForegroundColor Green
    Write-Host '  Run the tests:      .\scripts\test.ps1'
    Write-Host '  Start the app:      .\start-dev.ps1   (then open http://127.0.0.1:5173/)'
    Write-Host '  Build the hub:      .\desktop\build.ps1 -Edition Lite'
    Write-Host 'Choose Ollama, ModelBest or Bailian in the hub settings.'
} finally {
    foreach ($name in $proxyVariables) { [Environment]::SetEnvironmentVariable($name, $savedEnvironment[$name], 'Process') }
}
