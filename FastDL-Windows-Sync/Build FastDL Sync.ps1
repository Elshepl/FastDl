param([string] $OutputPath = $PSScriptRoot)
$ErrorActionPreference = 'Stop'
$build = Join-Path (Split-Path -Parent $PSScriptRoot) '.fastdl-windows-build'
$deps = Join-Path $build 'deps'
if (-not (Test-Path -LiteralPath (Join-Path $deps 'PyInstaller'))) {
    & python -m pip --disable-pip-version-check install --target $deps 'PyInstaller==6.22.3' 'pystray==0.19.5' 'Pillow==13.0.0'
    if ($LASTEXITCODE) { throw 'Installing build dependencies failed.' }
}
$previousPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = "$deps;$PSScriptRoot"
    $icon = Join-Path $build 'fastdl-sync.ico'
    & python -B -c "from fastdl_tray import icon_image; import sys; icon_image().save(sys.argv[1], sizes=[(n,n) for n in (16,20,24,32,40,48,64,96,128)])" $icon
    if ($LASTEXITCODE) { throw 'Creating the application icon failed.' }
    $bundle = @(
        '--noconfirm', '--onefile', '--windowed', '--noupx',
        '--name', 'FastDL Sync', '--icon', $icon, '--distpath', $OutputPath,
        '--add-data', "$(Join-Path $PSScriptRoot 'fastdl-icon.png'):.",
        '--workpath', (Join-Path $build 'work'), '--specpath', $build,
        '--hidden-import', 'pystray._win32', '--exclude-module', 'pystray._appindicator',
        '--exclude-module', 'pystray._darwin', '--exclude-module', 'pystray._gtk', '--exclude-module', 'pystray._xorg',
        (Join-Path $PSScriptRoot 'fastdl_tray.py')
    )
    & python -B -m PyInstaller @bundle
    if ($LASTEXITCODE) { throw 'Building FastDL Sync failed.' }
} finally {
    $env:PYTHONPATH = $previousPath
}
