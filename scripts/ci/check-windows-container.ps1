# Exercise the candidate download and uvx wheel in a clean Windows Docker container.
param([switch]$Inside)

$ErrorActionPreference = 'Stop'
if ($Inside) {
    $env:TOOLFRAME_RUNTIME_ROOT = 'C:\runtime'
    $env:TOOLFRAME_WHEELHOUSE = 'C:\inputs\packages'
    $env:UV_INDEX = 'file:///C:/inputs/index'
    $env:UV_INDEX_STRATEGY = 'first-index'
    $binary = 'C:\inputs\toolframe.exe'
    & $binary --home 'C:\bootstrap' init
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    if (!(Test-Path 'C:\runtime\uv\uv.exe')) { throw 'Expected the launcher to install its pinned uv' }
    $python = @(Get-ChildItem 'C:\runtime\core\*\Scripts\python.exe')
    $wheel = @(Get-ChildItem 'C:\inputs\toolframe-*.whl')
    if ($python.Count -ne 1 -or $wheel.Count -ne 1) { throw 'Expected one Core runtime and launcher wheel' }
    $uvx = 'C:\runtime\uv\uvx.exe'
    Copy-Item 'C:\inputs\uvx.exe' $uvx
    & $python[0].FullName 'C:\inputs\scripts\ci\check-windows-startup.py' --binary $binary --wheel $wheel[0].FullName --uvx $uvx --wheelhouse $env:TOOLFRAME_WHEELHOUSE --python $python[0].FullName
    exit $LASTEXITCODE
}

$root = (Resolve-Path "$PSScriptRoot\..\..").Path
$stage = Join-Path ([System.IO.Path]::GetTempPath()) ("toolframe-container-" + [guid]::NewGuid())
try {
    New-Item -ItemType Directory -Path "$stage\scripts\ci" -Force | Out-Null
    Copy-Item "$root\build\launcher-dist\release\toolframe.exe" $stage
    Copy-Item "$root\build\launcher-dist\wheels\toolframe-*.whl" $stage
    Copy-Item "$root\build\launcher-inputs\validation-wheels" "$stage\packages" -Recurse
    Copy-Item "$root\build\launcher-inputs\index" "$stage\index" -Recurse
    Copy-Item (Get-Command uvx.exe).Source "$stage\uvx.exe"
    Copy-Item "$root\scripts\native_console.py" "$stage\scripts"
    Copy-Item "$PSScriptRoot\check-windows-startup.py" "$stage\scripts\ci"
    Copy-Item $PSCommandPath "$stage\scripts\ci"
    docker run --rm --isolation=process --mount "type=bind,source=$stage,target=C:\inputs,readonly" mcr.microsoft.com/windows/servercore:ltsc2022 powershell.exe -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File C:\inputs\scripts\ci\check-windows-container.ps1 -Inside
    if ($LASTEXITCODE -ne 0) { throw "Windows container acceptance failed ($LASTEXITCODE)" }
} finally {
    if (Test-Path $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
}
