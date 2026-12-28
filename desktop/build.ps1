param(
    [ValidateSet('Auto','Lite','Full','Both')][string]$Edition = 'Auto',
    [switch]$RequireBackground
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'The .venv folder is missing. Run scripts\setup.ps1 first.' }

$background = Join-Path $root 'castorice_vue\public\media\Castorice.mp4'
$hasBackground = Test-Path -LiteralPath $background -PathType Leaf
if ($RequireBackground -and -not $hasBackground) { throw "Required background missing: $background" }

# Build tools log to stderr. Windows PowerShell turns captured stderr into errors, so stderr
# is shown as plain text and only the exit code decides success.
function Invoke-Native([string]$File, [string[]]$Arguments, [string]$Failure) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $File @Arguments 2>&1 | ForEach-Object { "$_" } }
    finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0) { throw $Failure }
}

Push-Location $root
try {
    $exclude = @('PyQt5','PyQt6','PySide2','PySide6','torch','tensorflow','matplotlib','scipy','IPython','notebook','pytest','pyarrow','numba','llvmlite','dask','distributed','xarray','bokeh','panel','plotly','altair','sphinx','statsmodels','sklearn','skimage','nbconvert','nbformat','jupyter','botocore','boto3','intake','h5py','tables','sympy','seaborn') | ForEach-Object { '--exclude-module'; $_ }
    # Pydantic AI and several of its dependencies read their own package metadata when imported.
    $monty = Join-Path $root '.venv\Scripts\monty.exe'
    if (-not (Test-Path -LiteralPath $monty)) { throw 'Missing Python sandbox. Run scripts\setup.ps1.' }
    $pyInstallerArguments = @('-m', 'PyInstaller', '--clean', '--noconfirm', '--onedir', '--name', 'CastoriceHub', '--distpath', 'desktop-build', '--workpath', 'desktop-build/work', '--paths', 'castorice_backend', '--collect-data', 'jieba', '--recursive-copy-metadata', 'pydantic_ai_slim', '--recursive-copy-metadata', 'mcp', '--collect-data', 'jsonschema_specifications', '--add-data', "$root\castorice_backend\skills;skills", '--add-binary', "$monty;.") + $exclude + @('--exclude-module', 'cv2', '--specpath', 'desktop-build', 'desktop/hub_entry.py')
    # The optional Windows reader loads this DLL dynamically from its own bin directory.
    $automationDll = Join-Path $root '.venv\Lib\site-packages\uiautomation\bin\UIAutomationClient_VC140_X64.dll'
    if (Test-Path -LiteralPath $automationDll -PathType Leaf) {
        $pyInstallerArguments += @('--add-binary', "$automationDll;uiautomation/bin")
    }
    $name = 'CastoriceHub'
    # A source edit during an earlier build can leave a stale PYZ newer than
    # the sources. Clean only this build's cache, never the user's global cache.
    $previousCache = $env:PYINSTALLER_CONFIG_DIR
    try {
        $env:PYINSTALLER_CONFIG_DIR = Join-Path $root 'desktop-build\pyinstaller-cache'
        Invoke-Native $python $pyInstallerArguments 'Backend build failed'
    } finally {
        $env:PYINSTALLER_CONFIG_DIR = $previousCache
    }
    # The runtime installer only accepts the fixed profiles and locked dependencies shipped here.
    $locks = Join-Path $root "desktop-build\$name\_internal\mcp-locks"
    New-Item -ItemType Directory -Force -Path (Join-Path $locks 'filesystem') | Out-Null
    foreach ($file in 'package.json','package-lock.json','filesystem\package.json','filesystem\package-lock.json',
            'git-lock.txt','office-lock.txt','time-lock.txt','windows-lock.txt') {
        Copy-Item -LiteralPath (Join-Path $root "scripts\mcp\$file") -Destination (Join-Path $locks $file) -Force
    }
    $pythonBase = & $python -c 'import sys; print(sys.base_prefix)'
    foreach ($dll in @('libssl-3-x64.dll', 'libcrypto-3-x64.dll')) {
        $source = Join-Path $pythonBase "Library\bin\$dll"
        if (Test-Path -LiteralPath $source) { Copy-Item -LiteralPath $source -Destination "desktop-build\$name\_internal\$dll" -Force }
    }
    Push-Location castorice_vue
    $previousStandalone = $env:CASTORICE_DESKTOP_BUILD
    try {
        $env:CASTORICE_DESKTOP_BUILD = '1'
        Invoke-Native 'npm.cmd' @('run', 'build') 'Frontend build failed'
    } finally {
        $env:CASTORICE_DESKTOP_BUILD = $previousStandalone
        Pop-Location
    }
    $web = Join-Path $root "desktop-build\$name\web"
    New-Item -ItemType Directory -Force -Path $web | Out-Null
    foreach ($item in 'assets','index.html','pdfjs') {
        Copy-Item -LiteralPath (Join-Path $root "castorice_vue\dist\$item") -Destination $web -Recurse
    }
    # Never copy the complete media directory: it can contain personal files.
    $packageArgs = @('scripts/package_hub.py', '--edition', $Edition)
    if ($hasBackground) {
        $media = Join-Path $web 'media'
        New-Item -ItemType Directory -Force -Path $media | Out-Null
        Copy-Item -LiteralPath (Join-Path $root 'castorice_vue\dist\media\Castorice.mp4') -Destination $media
        $packageArgs += '--require-background'
    } else {
        Write-Warning 'Original background unavailable. This build will use the fallback surface.'
    }
    Invoke-Native $python $packageArgs 'Hub packaging failed'
    Write-Host 'See desktop-build\releases for the standalone hub ZIP archives.'
} finally { Pop-Location }
