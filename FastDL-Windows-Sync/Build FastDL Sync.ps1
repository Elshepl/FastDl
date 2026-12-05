param([string] $OutputPath = $PSScriptRoot, [string] $Version = '1.0.1')
$ErrorActionPreference = 'Stop'
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw 'Version must look like 1.2.3.' }

$build = Join-Path (Split-Path -Parent $PSScriptRoot) '.fastdl-windows-build'
$deps = Join-Path $build 'deps'
if (-not (Test-Path -LiteralPath (Join-Path $deps 'PyInstaller'))) {
    & python -m pip --disable-pip-version-check install --target $deps 'PyInstaller==6.22.3' 'pystray==0.19.5' 'Pillow==13.0.0'
    if ($LASTEXITCODE) { throw 'Installing build dependencies failed.' }
}

function Find-InnoCompiler {
    $cmd = Get-Command iscc -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
        (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe')
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) { return $candidate }
    }
    throw 'Inno Setup 6 (ISCC.exe) was not found.'
}

$iscc = Find-InnoCompiler
New-Item -ItemType Directory -Force -Path $OutputPath | Out-Null
$OutputPath = (Resolve-Path -LiteralPath $OutputPath).Path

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
  kids=[StringFileInfo([StringTable('040904B0', [StringStruct('CompanyName', 'FastDL'), StringStruct('FileDescription', 'FastDL Sync'), StringStruct('FileVersion', '$Version'), StringStruct('InternalName', 'FastDL Sync'), StringStruct('OriginalFilename', 'FastDL Sync.exe'), StringStruct('ProductName', 'FastDL Sync'), StringStruct('ProductVersion', '$Version')])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])]
)
"@
    [System.IO.File]::WriteAllText($versionInfoPath, $versionInfo, [System.Text.Encoding]::ASCII)
    & python -B -c "from fastdl_tray import icon_image; import sys; icon_image().save(sys.argv[1], sizes=[(n,n) for n in (16,20,24,32,40,48,64,96,128)])" $icon
    if ($LASTEXITCODE) { throw 'Creating the application icon failed.' }

    $distDir = Join-Path $build 'dist'
    $appDir = Join-Path $distDir 'FastDL Sync'
    if (Test-Path -LiteralPath $appDir) {
        Remove-Item -LiteralPath $appDir -Recurse -Force
    }

    $bundle = @(
        '--noconfirm', '--onedir', '--windowed', '--noupx', '--contents-directory', '_internal',
        '--name', 'FastDL Sync', '--icon', $icon, '--version-file', $versionInfoPath, '--distpath', $distDir,
        '--add-data', "$(Join-Path $PSScriptRoot 'fastdl-icon.png'):.",
        '--add-data', "$($updateChannel):.",
        '--workpath', (Join-Path $build 'work'), '--specpath', $build,
        '--hidden-import', 'pystray._win32', '--exclude-module', 'pystray._appindicator',
        '--exclude-module', 'pystray._darwin', '--exclude-module', 'pystray._gtk', '--exclude-module', 'pystray._xorg',
        (Join-Path $PSScriptRoot 'fastdl_tray.py')
    )
    & python -B -m PyInstaller @bundle
    if ($LASTEXITCODE) { throw 'Building FastDL Sync failed.' }

    $issPath = Join-Path $build 'fastdl-sync.iss'
    $iss = @"
[Setup]
AppId={{8B6D2E41-5C9A-4B3D-9E12-7A4F8C3D2E10}
AppName=FastDL Sync
AppVersion=$Version
AppPublisher=FastDL
DefaultDirName={localappdata}\Programs\FastDL Sync
DisableDirPage=auto
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupIconFile=$icon
UninstallDisplayIcon={app}\FastDL Sync.exe
OutputDir=$OutputPath
OutputBaseFilename=FastDL-Sync-Setup-$Version
VersionInfoVersion=$Version.0
VersionInfoCompany=FastDL
VersionInfoDescription=FastDL Sync Installer
VersionInfoProductName=FastDL Sync
VersionInfoProductVersion=$Version
CloseApplications=no

[Files]
Source: "$appDir\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\FastDL Sync"; Filename: "{app}\FastDL Sync.exe"

[Run]
Filename: "{app}\FastDL Sync.exe"; Description: "Launch FastDL Sync"; Flags: nowait postinstall skipifsilent
Filename: "{app}\FastDL Sync.exe"; Parameters: "--startup"; Flags: nowait; Check: WizardSilent

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  StateDir: String;
  SignalFile: String;
  Tries: Integer;
  ResultCode: Integer;
begin
  Result := '';
  if CheckForMutexes('FastDLWindowsSyncRunning') then begin
    StateDir := ExpandConstant('{localappdata}\FastDL-Windows-Sync');
    ForceDirectories(StateDir);
    SignalFile := StateDir + '\stop.signal';
    SaveStringToFile(SignalFile, 'stop', False);
    for Tries := 1 to 48 do begin
      if not CheckForMutexes('FastDLWindowsSyncRunning') then break;
      Sleep(250);
    end;
    if CheckForMutexes('FastDLWindowsSyncRunning') then begin
      Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM "FastDL Sync.exe"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
      Sleep(800);
    end;
    DeleteFile(SignalFile);
  end;
end;
"@
    [System.IO.File]::WriteAllText($issPath, $iss, [System.Text.Encoding]::UTF8)
    & $iscc $issPath
    if ($LASTEXITCODE) { throw 'Building FastDL Sync installer failed.' }
} finally {
    $env:PYTHONPATH = $previousPath
}
