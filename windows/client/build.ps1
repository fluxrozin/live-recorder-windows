param(
    [string]$QtPrefix = ""
)

$ErrorActionPreference = 'Stop'
if (-not $QtPrefix) {
    $candidates = Get-ChildItem -Path 'C:\Qt' -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending |
        ForEach-Object { Join-Path $_.FullName 'msvc2022_64' } |
        Where-Object { Test-Path (Join-Path $_ 'bin\windeployqt.exe') }
    $QtPrefix = $candidates | Select-Object -First 1
    if (-not $QtPrefix) { throw 'Qt 6 MSVC x64 kit was not found. Pass -QtPrefix explicitly.' }
}

$qtKit = (Resolve-Path -LiteralPath $QtPrefix).Path
$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
$installation = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $installation) { throw 'MSVC x64 was not found.' }
$devShell = Join-Path $installation 'Common7/Tools/Launch-VsDevShell.ps1'
& $devShell -Arch amd64 -HostArch amd64 -SkipAutomaticLocation
if (-not (Get-Command cl.exe -ErrorAction SilentlyContinue)) { throw 'The MSVC developer shell did not resolve cl.exe.' }

$cmake = Get-Command cmake.exe -ErrorAction SilentlyContinue
if (-not $cmake) {
    $env:PATH = "C:\Qt\Tools\CMake_64\bin;C:\Qt\Tools\Ninja;$env:PATH"
}

$buildDir = Join-Path $PSScriptRoot 'build'
cmake -S $PSScriptRoot -B $buildDir -G Ninja "-DCMAKE_PREFIX_PATH=$qtKit" -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release
if ($LASTEXITCODE) { exit $LASTEXITCODE }
cmake --build $buildDir --target LiveRecorder
if ($LASTEXITCODE) { exit $LASTEXITCODE }

$exe = Join-Path $buildDir 'run\LiveRecorder.exe'
if (-not (Test-Path $exe)) { throw "Expected build artifact not found: $exe" }
$deploy = Join-Path $qtKit 'bin\windeployqt.exe'
& $deploy --no-translations --no-system-d3d-compiler --no-opengl-sw $exe
exit $LASTEXITCODE
