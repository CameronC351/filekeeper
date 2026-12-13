; Inno Setup script: builds the Windows installer.  python packaging/build.py runs it for you.
; Defines passed on the command line: AppVersion, Arch (x64 or arm64), SourceDir, OutDir.
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef Arch
  #define Arch "x64"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\dist\FileKeeper"
#endif
#ifndef OutDir
  #define OutDir "..\..\dist\release"
#endif

[Setup]
AppId={{6F1D2B8E-4C7A-4E59-9A0B-3D5C8E21F7A4}
AppName=FileKeeper
AppVersion={#AppVersion}
AppPublisher=FileKeeper
AppPublisherURL=https://github.com/
DefaultDirName={autopf}\FileKeeper
DefaultGroupName=FileKeeper
DisableProgramGroupPage=yes
; installs for the current user with no administrator prompt (choose "all users" in the dialog if wanted)
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#OutDir}
OutputBaseFilename=FileKeeper-{#AppVersion}-windows-{#Arch}-setup
SetupIconFile=..\icons\filekeeper.ico
UninstallDisplayIcon={app}\FileKeeper.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
; FileKeeper reopens itself after an update it started (see [Run] below), so don't let Windows do it twice
RestartApplications=no
#if Arch == "arm64"
ArchitecturesAllowed=arm64
ArchitecturesInstallIn64BitMode=arm64
#else
; x64 also installs on Windows 11 ARM PCs, which run it through built-in emulation
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#endif
MinVersion=10.0.17763

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\FileKeeper"; Filename: "{app}\FileKeeper.exe"
Name: "{autodesktop}\FileKeeper"; Filename: "{app}\FileKeeper.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\FileKeeper.exe"; Description: "Open FileKeeper now"; Flags: nowait postinstall skipifsilent

; after an update started from inside FileKeeper (/relaunch=1), open it again
Filename: "{app}\FileKeeper.exe"; Flags: nowait runasoriginaluser; Check: RelaunchAfterUpdate

[UninstallRun]
; stops the background checks; your settings and saved files are left alone
Filename: "{app}\FileKeeper.exe"; Parameters: "uninstall"; Flags: runhidden; RunOnceId: "RemoveFileKeeperTasks"

[Code]
function RelaunchAfterUpdate: Boolean;
begin
  Result := ExpandConstant('{param:relaunch|0}') = '1';
end;
