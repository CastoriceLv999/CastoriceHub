<#
.SYNOPSIS
Runs the offline checks: backend tests, frontend tests and desktop bridge tests.

.DESCRIPTION
No model is called and no API quota is used: the backend tests mock every model
request and run with a placeholder API key, even if a real key is set.
Run scripts\setup.ps1 first.

.PARAMETER Build
Also run the production frontend build.
#>
[CmdletBinding()]
param([switch]$Build)
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot -Parent
$venvPython = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPython)) { throw 'The .venv folder is missing. Run scripts\setup.ps1 first.' }
if (-not (Test-Path -LiteralPath (Join-Path $root 'castorice_vue\node_modules'))) { throw 'Frontend packages are missing. Run scripts\setup.ps1 first.' }
$npm = (Get-Command npm.cmd -ErrorAction Stop).Source
$node = (Get-Command node.exe -ErrorAction Stop).Source

$failed = New-Object System.Collections.Generic.List[string]
# Test runners report on stderr. Windows PowerShell turns captured stderr into errors, so
# stderr is shown as plain text and only the exit code decides success.
function Invoke-Suite([string]$Name, [string]$Folder, [scriptblock]$Command) {
    Write-Host "==> $Name" -ForegroundColor Cyan
    Push-Location (Join-Path $root $Folder)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Command 2>&1 | ForEach-Object { "$_" }
        if ($LASTEXITCODE -ne 0) { $failed.Add($Name) }
    } finally {
        $ErrorActionPreference = $previous
        Pop-Location
    }
}

$savedKey = [Environment]::GetEnvironmentVariable('DASHSCOPE_API_KEY', 'Process')
$env:DASHSCOPE_API_KEY = 'offline-test-key'
try {
    Invoke-Suite 'Backend tests' 'castorice_backend' { & $venvPython -m unittest discover -p 'test_*.py' }
} finally {
    [Environment]::SetEnvironmentVariable('DASHSCOPE_API_KEY', $savedKey, 'Process')
}
Invoke-Suite 'Frontend tests' 'castorice_vue' { & $npm test }
Invoke-Suite 'Desktop bridge tests' 'desktop' { & $node --test static-server.test.cjs }
if ($Build) { Invoke-Suite 'Frontend build' 'castorice_vue' { & $npm run build } }

if ($failed.Count -gt 0) { throw "Failed: $($failed -join ', ')" }
Write-Host 'All checks passed.' -ForegroundColor Green
