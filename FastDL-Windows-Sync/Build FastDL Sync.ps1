param([string] $OutputPath = $PSScriptRoot, [string] $Version = '1.0.1')
$ErrorActionPreference = 'Stop'
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw 'Version must look like 1.2.3.' }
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
    $updateChannel = Join-Path (Split-Path -Parent $PSScriptRoot) 'fastdl-update-channel.json'
    $parts = $Version.Split('.') | ForEach-Object { [int]$_ }
    $versionTuple = '(' + (($parts + 0) -join ', ') + ')'
    $versionInfoPath = Join-Path $build 'fastdl-version-info.txt'
    $versionInfo = @"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=$versionTuple, prodvers=$versionTuple, mask=0x3f, flags=0x0, OS=0x4, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [StringStruct('CompanyName', 'FastDL'), StringStruct('FileDescription', 'FastDL Sync'), StringStruct('FileVersion', '$Version'), StringStruct('InternalName', 'FastDL Sync'), StringStruct('OriginalFilename', 'FastDL-Sync.exe'), StringStruct('ProductName', 'FastDL Sync'), StringStruct('ProductVersion', '$Version')])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])]
)
"@
    [System.IO.File]::WriteAllText($versionInfoPath, $versionInfo, [System.Text.Encoding]::ASCII)
    & python -B -c "from fastdl_tray import icon_image; import sys; icon_image().save(sys.argv[1], sizes=[(n,n) for n in (16,20,24,32,40,48,64,96,128)])" $icon
    if ($LASTEXITCODE) { throw 'Creating the application icon failed.' }
    $bundle = @(
        '--noconfirm', '--onefile', '--windowed', '--noupx',
        '--name', 'FastDL Sync', '--icon', $icon, '--version-file', $versionInfoPath, '--distpath', $OutputPath,
        '--add-data', "$(Join-Path $PSScriptRoot 'fastdl-icon.png'):.",
        '--add-data', "$($updateChannel):.",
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
