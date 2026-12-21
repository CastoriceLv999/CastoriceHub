$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$backendRoot = Join-Path $projectRoot 'castorice_backend'
$frontendRoot = Join-Path $projectRoot 'castorice_vue'
$logRoot = Join-Path $projectRoot '.dev-logs'
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null

function Test-Backend {
    try {
        $health = Invoke-RestMethod 'http://127.0.0.1:8000/' -TimeoutSec 2
        return $health.status -eq 'running'
    } catch { return $false }
}

function Test-Frontend {
    try {
        $page = Invoke-WebRequest 'http://127.0.0.1:5173/' -TimeoutSec 2 -UseBasicParsing
        return $page.Content -match '@vite/client'
    } catch { return $false }
}

$backendProcess = $null
$frontendProcess = $null
if (-not (Test-Backend)) {
    $pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $pythonPath)) {
        throw 'The .venv folder is missing. Run scripts\setup.ps1 first. See README.md.'
    }
    $backendProcess = Start-Process -FilePath $pythonPath `
        -ArgumentList @('-m', 'uvicorn', 'main:app', '--host', '127.0.0.1', '--port', '8000') `
        -WorkingDirectory $backendRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $logRoot 'backend.out.log') `
        -RedirectStandardError (Join-Path $logRoot 'backend.err.log')
}

if (-not (Test-Frontend)) {
    $vitePath = Join-Path $frontendRoot 'node_modules\vite\bin\vite.js'
    if (-not (Test-Path -LiteralPath $vitePath)) { throw 'Frontend packages are missing. Run scripts\setup.ps1 first.' }
    $nodePath = (Get-Command node.exe -ErrorAction Stop).Source
    $frontendProcess = Start-Process -FilePath $nodePath `
        -ArgumentList @(('"{0}"' -f $vitePath), '--host', '127.0.0.1', '--port', '5173', '--strictPort') `
        -WorkingDirectory $frontendRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $logRoot 'frontend.out.log') `
        -RedirectStandardError (Join-Path $logRoot 'frontend.err.log')
}

for ($attempt = 0; $attempt -lt 30; $attempt++) {
    if ((Test-Backend) -and (Test-Frontend)) {
        Write-Host 'Frontend and backend are ready: http://127.0.0.1:5173/'
        Write-Host "Logs: $logRoot"
        return
    }
    if (($backendProcess -and $backendProcess.HasExited) -or ($frontendProcess -and $frontendProcess.HasExited)) { break }
    Start-Sleep -Milliseconds 500
}
throw "Services did not start successfully. Check $logRoot\backend.err.log and frontend.err.log."
