param(
    [string]$QtPrefix = "",
    # トレイ判定ロジックの単体試験（Qt6::Test）を作って CTest で実行する。製品の exe は作り直さない。
    [switch]$Test
)

$ErrorActionPreference = 'Stop'
# Qt 6 MSVC x64 キットの探し方（上から順）：-QtPrefix、環境変数 QT_PREFIX、PATH 上の qtpaths6/qtpaths、
# C:\Qt と %LOCALAPPDATA%\Qt の msvc2022_64。MSVC x64 以外（MinGW 等）は対象外（tray-spec）。
function Test-QtKit([string]$Prefix) {
    return $Prefix -and (Test-Path (Join-Path $Prefix 'bin\windeployqt.exe')) -and ((Split-Path $Prefix -Leaf) -like 'msvc*_64')
}
if (-not $QtPrefix -and $env:QT_PREFIX) {
    if (-not (Test-QtKit $env:QT_PREFIX)) { throw "QT_PREFIX is not a Qt 6 MSVC x64 kit: $env:QT_PREFIX" }
    $QtPrefix = $env:QT_PREFIX
}
if (-not $QtPrefix) {
    foreach ($name in @('qtpaths6.exe', 'qtpaths.exe')) {
        $tool = Get-Command $name -ErrorAction SilentlyContinue
        if (-not $tool) { continue }
        $prefix = (& $tool.Source --query QT_INSTALL_PREFIX 2>$null | Select-Object -First 1)
        if ($LASTEXITCODE -eq 0 -and (Test-QtKit $prefix)) { $QtPrefix = $prefix; break }
    }
}
if (-not $QtPrefix) {
    $roots = @('C:\Qt', (Join-Path $env:LOCALAPPDATA 'Qt')) | Where-Object { $_ -and (Test-Path $_) }
    $candidates = foreach ($root in $roots) {
        Get-ChildItem -Path $root -Directory -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending |
            ForEach-Object { Join-Path $_.FullName 'msvc2022_64' } |
            Where-Object { Test-QtKit $_ }
    }
    $QtPrefix = $candidates | Select-Object -First 1
    if (-not $QtPrefix) { throw 'Qt 6 MSVC x64 kit was not found. Pass -QtPrefix or set QT_PREFIX.' }
} elseif (-not (Test-QtKit $QtPrefix)) {
    throw "Not a Qt 6 MSVC x64 kit: $QtPrefix"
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
if ($Test) {
    cmake --build $buildDir --target tray_logic_test
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    $env:PATH = "$(Join-Path $qtKit 'bin');$env:PATH"
    ctest --test-dir $buildDir --output-on-failure
    exit $LASTEXITCODE
}
cmake --build $buildDir --target LiveRecorder
if ($LASTEXITCODE) { exit $LASTEXITCODE }

$exe = Join-Path $buildDir 'run\LiveRecorder.exe'
if (-not (Test-Path $exe)) { throw "Expected build artifact not found: $exe" }
$deploy = Join-Path $qtKit 'bin\windeployqt.exe'
& $deploy --no-translations --no-system-d3d-compiler --no-opengl-sw $exe
exit $LASTEXITCODE
