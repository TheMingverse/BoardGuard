#ifndef PortableDir
  #error PortableDir is required. Run build_setup.ps1.
#endif
#ifndef AppVersion
  #define AppVersion "0.1.2"
#endif

[Setup]
AppId={{B8ADE93A-BEF8-49C1-A2C6-DE167A0044B1}
AppName=BoardGuard
AppVersion={#AppVersion}
AppPublisher=BoardGuard
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName=BoardGuard
VersionInfoProductVersion={#AppVersion}
VersionInfoDescription=BoardGuard Windows Setup
DefaultDirName={localappdata}\Programs\BoardGuard
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
UninstallDisplayIcon={app}\BoardGuard.exe
CloseApplications=yes
RestartApplications=no
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
OutputBaseFilename=BoardGuard-Setup

[Languages]
Name: "zhcn"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#PortableDir}\BoardGuard.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#PortableDir}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\BoardGuard"; Filename: "{app}\BoardGuard.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\BoardGuard"; Filename: "{app}\BoardGuard.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\BoardGuard.exe"; Description: "{cm:LaunchProgram,BoardGuard}"; Flags: nowait postinstall skipifsilent
