<#
.SYNOPSIS
Install optional local MCP profiles. Run scripts/setup.ps1 first.
.DESCRIPTION
Uses an isolated managed CPython for Windows-MCP and the installed Node.js
and Edge or Chrome for Playwright. No service is registered with Windows.
#>
[CmdletBinding()]
param(
    [ValidateSet('all','playwright','windows','filesystem','office','git','time')][string]$Service = 'all',
    [string]$Destination
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $Destination) { $Destination = Join-Path $root '.mcp' }
$Destination = [System.IO.Path]::GetFullPath($Destination)
if ((Split-Path -Leaf $Destination) -ne '.mcp') { throw 'Destination must be a dedicated .mcp directory.' }
$files = Join-Path $PSScriptRoot 'mcp'
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Run scripts/setup.ps1 first.' }
function Invoke-McpInstaller([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "MCP setup failed with exit code $LASTEXITCODE." }
}
foreach ($name in 'playwright','filesystem') {
    if ($Service -notin 'all',$name) { continue }
    $node = (Get-Command node.exe -ErrorAction Stop).Source
    $npm = (Get-Command npm.cmd -ErrorAction Stop).Source
    Invoke-McpInstaller $node @('-e','process.exit(Number(parseInt(process.versions.node))<20?1:0)')
    $folder = Join-Path $Destination $name
    $source = $files
    if ($name -eq 'filesystem') { $source = Join-Path $files $name }
    New-Item -ItemType Directory -Force -Path $folder | Out-Null
    foreach ($manifest in @('package.json','package-lock.json')) {
        Copy-Item -LiteralPath (Join-Path $source $manifest) -Destination $folder -Force
    }
    Invoke-McpInstaller $npm @('install','--prefix',$folder,'--ignore-scripts','--no-audit','--no-fund')
}
foreach ($name in 'office','git','time') {
    if ($Service -notin 'all',$name) { continue }
    if ($name -eq 'git') { Get-Command git.exe -ErrorAction Stop | Out-Null }
    $folder = Join-Path $Destination $name
    $hostPython = Join-Path $folder 'Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $hostPython -PathType Leaf)) {
        Invoke-McpInstaller $python @('-m','venv','--without-pip',$folder)
    }
    Invoke-McpInstaller $python @('-m','pip','--python',$hostPython,'install','--only-binary=:all:','--no-input',
        '--disable-pip-version-check','--no-compile','-r',(Join-Path $files "$name-lock.txt"))
    Invoke-McpInstaller $python @('-m','pip','--python',$hostPython,'check')
}
if ($Service -in 'all','windows') {
    $uv = (Get-Command uv.exe -ErrorAction Stop).Source
    $folder = Join-Path $Destination 'windows'
    $hostPython = Join-Path $folder 'Scripts\python.exe'
    $previous = $env:UV_PYTHON_INSTALL_DIR
    try {
        $env:UV_PYTHON_INSTALL_DIR = Join-Path $Destination 'py'
        if (-not (Test-Path -LiteralPath $hostPython -PathType Leaf)) {
            Invoke-McpInstaller $uv @('python','install','3.14.5','--no-bin')
            Invoke-McpInstaller $uv @('venv','--managed-python','--python','3.14.5','--link-mode','copy',$folder)
        }
        Invoke-McpInstaller $python @('-m','pip','--python',$hostPython,'install','--only-binary=:all:','--no-input',
            '--disable-pip-version-check','--no-compile','-r',(Join-Path $files 'windows-lock.txt'))
        Invoke-McpInstaller $python @('-m','pip','--python',$hostPython,'check')
    } finally {
        $env:UV_PYTHON_INSTALL_DIR = $previous
    }
}
Write-Host 'Restart Castorice and use the MCP settings panel to check the connection.'
