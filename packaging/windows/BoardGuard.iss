#ifndef PortableDir
  #error PortableDir is required. Run build_setup.ps1.
#endif
#ifndef AppVersion
  #define AppVersion "0.1.2"
#endif
#ifndef AppIdValue
  #define AppIdValue "{B8ADE93A-BEF8-49C1-A2C6-DE167A0044B1}"
#endif
#ifndef AppNameValue
  #define AppNameValue "BoardGuard"
#endif
#ifndef DefaultDirNameValue
  #define DefaultDirNameValue "{localappdata}\Programs\BoardGuard"
#endif
#ifndef OutputBaseFilenameValue
  #define OutputBaseFilenameValue "BoardGuard-Setup"
#endif

[Setup]
AppId={{#AppIdValue}
AppName={#AppNameValue}
AppVersion={#AppVersion}
AppPublisher=BoardGuard
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName={#AppNameValue}
VersionInfoProductVersion={#AppVersion}
VersionInfoDescription={#AppNameValue} Windows Setup
DefaultDirName={#DefaultDirNameValue}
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
OutputBaseFilename={#OutputBaseFilenameValue}

[Languages]
Name: "zhcn"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "{#PortableDir}\BoardGuard.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#PortableDir}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\{#AppNameValue}"; Filename: "{app}\BoardGuard.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\{#AppNameValue}"; Filename: "{app}\BoardGuard.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\BoardGuard.exe"; Description: "{cm:LaunchProgram,{#AppNameValue}}"; Flags: nowait postinstall skipifsilent

[Code]
const
  BG_INVALID_FILE_ATTRIBUTES = $FFFFFFFF;
  BG_FILE_ATTRIBUTE_DIRECTORY = $00000010;
  BG_FILE_ATTRIBUTE_REPARSE_POINT = $00000400;
  BG_FILE_SHARE_READ = $00000001;
  BG_FILE_SHARE_WRITE = $00000002;
  BG_FILE_SHARE_DELETE = $00000004;
  BG_OPEN_EXISTING = 3;
  BG_FILE_FLAG_BACKUP_SEMANTICS = $02000000;
  BG_VOLUME_NAME_DOS = $0;
  BG_INVALID_HANDLE_VALUE = -1;

var
  VerifiedUpgrade: Boolean;
  VerifiedUpgradeFinalDir: String;
  VerifiedPreviousVersion: String;

function WinGetFileAttributesW(lpFileName: String): Cardinal;
  external 'GetFileAttributesW@kernel32.dll stdcall';

function WinCreateFileW(
  lpFileName: String;
  dwDesiredAccess: Cardinal;
  dwShareMode: Cardinal;
  lpSecurityAttributes: NativeUInt;
  dwCreationDisposition: Cardinal;
  dwFlagsAndAttributes: Cardinal;
  hTemplateFile: THandle
): THandle;
  external 'CreateFileW@kernel32.dll stdcall';

function WinGetFinalPathNameByHandleW(
  hFile: THandle;
  lpszFilePath: String;
  cchFilePath: Cardinal;
  dwFlags: Cardinal
): Cardinal;
  external 'GetFinalPathNameByHandleW@kernel32.dll stdcall';

function WinCloseHandle(hObject: THandle): BOOL;
  external 'CloseHandle@kernel32.dll stdcall';

function PathExistsAny(const Path: String): Boolean;
begin
  Result := WinGetFileAttributesW(Path) <> BG_INVALID_FILE_ATTRIBUTES;
end;

function IsReparsePointPath(const Path: String): Boolean;
var
  Attrs: Cardinal;
begin
  Attrs := WinGetFileAttributesW(Path);
  Result := (Attrs <> BG_INVALID_FILE_ATTRIBUTES) and ((Attrs and BG_FILE_ATTRIBUTE_REPARSE_POINT) <> 0);
end;

function IsRealDirectory(const Path: String): Boolean;
var
  Attrs: Cardinal;
begin
  Attrs := WinGetFileAttributesW(Path);
  Result :=
    (Attrs <> BG_INVALID_FILE_ATTRIBUTES) and
    ((Attrs and BG_FILE_ATTRIBUTE_DIRECTORY) <> 0) and
    ((Attrs and BG_FILE_ATTRIBUTE_REPARSE_POINT) = 0);
end;

function IsRealRegularFile(const Path: String): Boolean;
var
  Attrs: Cardinal;
begin
  Attrs := WinGetFileAttributesW(Path);
  Result :=
    (Attrs <> BG_INVALID_FILE_ATTRIBUTES) and
    ((Attrs and BG_FILE_ATTRIBUTE_DIRECTORY) = 0) and
    ((Attrs and BG_FILE_ATTRIBUTE_REPARSE_POINT) = 0);
end;

function HasReparsePointInPathChain(const Path: String; var OffendingPath: String): Boolean;
var
  CurrentPath: String;
  ParentPath: String;
begin
  Result := False;
  OffendingPath := '';
  CurrentPath := RemoveBackslashUnlessRoot(Trim(Path));
  while CurrentPath <> '' do
  begin
    if IsReparsePointPath(CurrentPath) then
    begin
      OffendingPath := CurrentPath;
      Result := True;
      Exit;
    end;
    ParentPath := RemoveBackslashUnlessRoot(ExtractFileDir(CurrentPath));
    if (ParentPath = '') or SameText(ParentPath, CurrentPath) then
      Break;
    CurrentPath := ParentPath;
  end;
end;

function ResolveFinalPath(const Path: String; var FinalPath: String): Boolean;
var
  Handle: THandle;
  Buffer: String;
  Len: Cardinal;
begin
  Result := False;
  FinalPath := '';
  Handle := WinCreateFileW(
    Path,
    0,
    BG_FILE_SHARE_READ or BG_FILE_SHARE_WRITE or BG_FILE_SHARE_DELETE,
    0,
    BG_OPEN_EXISTING,
    BG_FILE_FLAG_BACKUP_SEMANTICS,
    0
  );
  if Handle <> THandle(BG_INVALID_HANDLE_VALUE) then
  begin
    try
      SetLength(Buffer, 2048);
      Len := WinGetFinalPathNameByHandleW(Handle, Buffer, Length(Buffer), BG_VOLUME_NAME_DOS);
      if (Len > 0) and (Len < Length(Buffer)) then
      begin
        FinalPath := RemoveBackslashUnlessRoot(Copy(Buffer, 1, Len));
        Result := True;
      end;
    finally
      WinCloseHandle(Handle);
    end;
  end;
end;

function LooksLikeValidPEExecutable(const FilePath: String): Boolean;
var
  Stream: TFileStream;
  Header: AnsiString;
begin
  Result := False;
  if not IsRealRegularFile(FilePath) then
    Exit;
  try
    Stream := TFileStream.Create(FilePath, fmOpenRead or fmShareDenyNone);
    try
      if Stream.Size < 64 then
        Exit;
      SetLength(Header, 2);
      Stream.ReadBuffer(Header, 2);
      Result := (Header[1] = 'M') and (Header[2] = 'Z');
    finally
      Stream.Free;
    end;
  except
    Result := False;
  end;
end;

function ExtractExecutableFromCommand(const Cmd: String): String;
var
  S: String;
  I: Integer;
begin
  S := Trim(Cmd);
  Result := '';
  if S = '' then
    Exit;
  if S[1] = '"' then
  begin
    for I := 2 to Length(S) do
    begin
      if S[I] = '"' then
      begin
        Result := Copy(S, 2, I - 2);
        Break;
      end;
    end;
    if Result = '' then
      Result := RemoveQuotes(S);
  end
  else
  begin
    Result := S;
    for I := 1 to Length(S) do
    begin
      if S[I] = ' ' then
      begin
        Result := Copy(S, 1, I - 1);
        Break;
      end;
    end;
  end;
  Result := Trim(Result);
end;

function ContainsAsciiSubstringCaseInsensitive(const Haystack, NeedleLower: String): Boolean;
var
  LowerHaystack: String;
  I, J, MaxStart, NeedleLen: Integer;
  Matched: Boolean;
begin
  Result := False;
  NeedleLen := Length(NeedleLower);
  if (NeedleLen = 0) or (Length(Haystack) < NeedleLen) then
    Exit;
  LowerHaystack := Lowercase(Haystack);
  MaxStart := Length(LowerHaystack) - NeedleLen + 1;
  for I := 1 to MaxStart do
  begin
    Matched := True;
    for J := 1 to NeedleLen do
    begin
      if LowerHaystack[I + J - 1] <> NeedleLower[J] then
      begin
        Matched := False;
        Break;
      end;
    end;
    if Matched then
    begin
      Result := True;
      Exit;
    end;
  end;
end;

function VerifyExistingBoardGuardInstall(
  const TargetDir: String;
  var FinalTargetDir: String;
  var PrevVersion: String;
  var Detail: String
): Boolean;
var
  UninstallSubKey: String;
  RegInstallDir: String;
  RegPublisher: String;
  RegDisplayName: String;
  RegDisplayVersion: String;
  RegUninstallCmd: String;
  UninsExePath: String;
  UninsDatPath: String;
  UninsNameLower: String;
  RegFinalDir: String;
  UninsDirFinal: String;
  ExePath: String;
  InternalDir: String;
  CoreVerifierPath: String;
  CoreWriteScriptPath: String;
begin
  Result := False;
  FinalTargetDir := '';
  PrevVersion := '';
  Detail := '';

  if not IsRealDirectory(TargetDir) then
  begin
    Detail := '目标路径不是常规目录';
    Exit;
  end;
  if not ResolveFinalPath(TargetDir, FinalTargetDir) then
  begin
    Detail := '无法解析目标目录真实路径';
    Exit;
  end;

  UninstallSubKey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#AppIdValue}_is1';
  if not RegKeyExists(HKEY_CURRENT_USER, UninstallSubKey) then
  begin
    Detail := '未找到当前 AppId 的既有卸载注册项';
    Exit;
  end;

  if not RegQueryStringValue(HKEY_CURRENT_USER, UninstallSubKey, 'InstallLocation', RegInstallDir) then
    RegInstallDir := '';
  RegInstallDir := RemoveBackslashUnlessRoot(Trim(RegInstallDir));
  if RegInstallDir = '' then
  begin
    if RegQueryStringValue(HKEY_CURRENT_USER, UninstallSubKey, 'Inno Setup: App Path', RegInstallDir) then
      RegInstallDir := RemoveBackslashUnlessRoot(Trim(RegInstallDir));
  end;
  if (RegInstallDir = '') or (not IsRealDirectory(RegInstallDir)) then
  begin
    Detail := '已登记的既有安装目录无效或不存在';
    Exit;
  end;
  if not ResolveFinalPath(RegInstallDir, RegFinalDir) then
  begin
    Detail := '无法解析已登记安装目录的真实路径';
    Exit;
  end;
  if not SameText(RegFinalDir, FinalTargetDir) then
  begin
    Detail := '目标目录与已登记的既有 BoardGuard 安装路径不一致';
    Exit;
  end;

  if not RegQueryStringValue(HKEY_CURRENT_USER, UninstallSubKey, 'Publisher', RegPublisher) then
    RegPublisher := '';
  if not SameText(Trim(RegPublisher), 'BoardGuard') then
  begin
    Detail := '既有卸载注册项发布者不匹配';
    Exit;
  end;

  if not RegQueryStringValue(HKEY_CURRENT_USER, UninstallSubKey, 'DisplayName', RegDisplayName) then
    RegDisplayName := '';
  if not RegQueryStringValue(HKEY_CURRENT_USER, UninstallSubKey, 'DisplayVersion', RegDisplayVersion) then
    RegDisplayVersion := '';
  RegDisplayVersion := Trim(RegDisplayVersion);
  if (RegDisplayVersion = '') or (not ContainsAsciiSubstringCaseInsensitive(RegDisplayName, 'boardguard')) then
  begin
    Detail := '既有卸载注册项缺少有效的 BoardGuard 版本信息';
    Exit;
  end;

  if not RegQueryStringValue(HKEY_CURRENT_USER, UninstallSubKey, 'UninstallString', RegUninstallCmd) then
  begin
    Detail := '既有卸载注册项缺少 UninstallString';
    Exit;
  end;
  UninsExePath := ExtractExecutableFromCommand(RegUninstallCmd);
  UninsNameLower := Lowercase(ExtractFileName(UninsExePath));
  if (UninsExePath = '') or
     (Copy(UninsNameLower, 1, 5) <> 'unins') or
     (ExtractFileExt(UninsNameLower) <> '.exe') or
     (not IsRealRegularFile(UninsExePath)) then
  begin
    Detail := '既有卸载程序不存在或路径异常';
    Exit;
  end;
  UninsDatPath := ChangeFileExt(UninsExePath, '.dat');
  if not IsRealRegularFile(UninsDatPath) then
  begin
    Detail := '既有卸载清单文件缺失';
    Exit;
  end;
  if (not ResolveFinalPath(RemoveBackslashUnlessRoot(ExtractFileDir(UninsExePath)), UninsDirFinal)) or
     (not SameText(UninsDirFinal, FinalTargetDir)) then
  begin
    Detail := '既有卸载程序不在目标安装目录内';
    Exit;
  end;

  ExePath := AddBackslash(TargetDir) + 'BoardGuard.exe';
  InternalDir := AddBackslash(TargetDir) + '_internal';
  CoreVerifierPath := AddBackslash(InternalDir) + '核心工具\独立验收.py';
  CoreWriteScriptPath := AddBackslash(InternalDir) + '核心工具\修改原理图属性.js';

  if not LooksLikeValidPEExecutable(ExePath) then
  begin
    Detail := '目标目录中的 BoardGuard.exe 不存在、不是有效可执行文件或包含重解析点';
    Exit;
  end;
  if not IsRealDirectory(InternalDir) then
  begin
    Detail := '目标目录中的 _internal 不是常规目录';
    Exit;
  end;
  if (not IsRealRegularFile(CoreVerifierPath)) or (not IsRealRegularFile(CoreWriteScriptPath)) then
  begin
    Detail := '目标目录缺少 BoardGuard 专有随包核心文件，无法确认其属于旧版 BoardGuard';
    Exit;
  end;

  PrevVersion := RegDisplayVersion;
  Detail := '已核实为当前 AppId 登记的既有 BoardGuard 安装（版本 ' + PrevVersion + '）';
  Result := True;
end;

function ValidateInstallTarget(const RawTargetDir: String; var ErrorMsg: String): Boolean;
var
  TargetDir: String;
  OffendingPath: String;
  FinalTargetDir: String;
  PrevVersion: String;
  VerifyDetail: String;
  Conflicts: String;
begin
  Result := False;
  ErrorMsg := '';
  VerifiedUpgrade := False;
  VerifiedUpgradeFinalDir := '';
  VerifiedPreviousVersion := '';

  TargetDir := RemoveBackslashUnlessRoot(Trim(RawTargetDir));
  if TargetDir = '' then
  begin
    ErrorMsg := '安装目录不能为空，请选择有效的本地目录。';
    Exit;
  end;

  if HasReparsePointInPathChain(TargetDir, OffendingPath) then
  begin
    Log('[BoardGuard Security] Blocked reparse point in target path chain: ' + OffendingPath);
    ErrorMsg :=
      '检测到目标安装路径包含符号链接或目录联接（' + OffendingPath + '）。' + #13#10 +
      '为避免误影响安装目录之外的文件，安装程序已拒绝该位置，请改选常规本地目录。';
    Exit;
  end;

  if not PathExistsAny(TargetDir) then
  begin
    Log('[BoardGuard Security] Fresh install to new target directory: ' + TargetDir);
    Result := True;
    Exit;
  end;

  if not IsRealDirectory(TargetDir) then
  begin
    Log('[BoardGuard Security] Target path exists and is not a regular directory: ' + TargetDir);
    ErrorMsg := '所选安装路径已存在且不是常规文件夹，请选择其他安装目录。';
    Exit;
  end;

  if VerifyExistingBoardGuardInstall(TargetDir, FinalTargetDir, PrevVersion, VerifyDetail) then
  begin
    VerifiedUpgrade := True;
    VerifiedUpgradeFinalDir := FinalTargetDir;
    VerifiedPreviousVersion := PrevVersion;
    Log('[BoardGuard Security] Verified upgrade target: ' + TargetDir + ' | final=' + FinalTargetDir + ' | ' + VerifyDetail);
    Result := True;
    Exit;
  end;

  Log('[BoardGuard Security] Target is not a verified existing installation (' + VerifyDetail + '); checking file conflicts in: ' + TargetDir);

  Conflicts := '';
  if PathExistsAny(AddBackslash(TargetDir) + '_internal') then
    Conflicts := Conflicts + '_internal';
  if PathExistsAny(AddBackslash(TargetDir) + 'BoardGuard.exe') then
  begin
    if Conflicts <> '' then Conflicts := Conflicts + '、';
    Conflicts := Conflicts + 'BoardGuard.exe';
  end;
  if PathExistsAny(AddBackslash(TargetDir) + 'unins000.exe') then
  begin
    if Conflicts <> '' then Conflicts := Conflicts + '、';
    Conflicts := Conflicts + 'unins000.exe';
  end;
  if PathExistsAny(AddBackslash(TargetDir) + 'unins000.dat') then
  begin
    if Conflicts <> '' then Conflicts := Conflicts + '、';
    Conflicts := Conflicts + 'unins000.dat';
  end;

  if Conflicts <> '' then
  begin
    Log('[BoardGuard Security] Blocked conflicting non-verified directory: ' + TargetDir + ' | conflicts=' + Conflicts);
    ErrorMsg :=
      '目标目录 "' + TargetDir + '" 中已存在不属于当前已登记 BoardGuard 安装的冲突文件或目录（' + Conflicts + '）。' + #13#10 +
      '为保护其他应用和您的个人文件，安装程序不会覆盖或清理该目录，请选择空目录或新建子目录。';
    Exit;
  end;

  Log('[BoardGuard Security] Fresh install allowed into non-conflicting existing directory: ' + TargetDir);
  Result := True;
end;

procedure SafeDeleteObsoleteInternalFile(
  const InternalDir: String;
  const InternalFinalDir: String;
  const FileName: String;
  const ExpectedSha256: String
);
var
  CandidatePath: String;
  CandidateFinalPath: String;
  ExpectedFinalPath: String;
  ActualSha256: String;
begin
  CandidatePath := AddBackslash(InternalDir) + FileName;
  if not PathExistsAny(CandidatePath) then
    Exit;

  if not IsRealRegularFile(CandidatePath) then
  begin
    Log('[BoardGuard SafeClean] Preserved non-regular or reparse-point entry: ' + CandidatePath);
    Exit;
  end;

  if not ResolveFinalPath(CandidatePath, CandidateFinalPath) then
  begin
    Log('[BoardGuard SafeClean] Preserved file because final path could not be resolved: ' + CandidatePath);
    Exit;
  end;

  ExpectedFinalPath := AddBackslash(InternalFinalDir) + FileName;
  if not SameText(CandidateFinalPath, ExpectedFinalPath) then
  begin
    Log('[BoardGuard SafeClean] Preserved file whose resolved path escapes _internal: ' + CandidateFinalPath);
    Exit;
  end;

  try
    ActualSha256 := Lowercase(GetSHA256OfFile(CandidatePath));
  except
    Log('[BoardGuard SafeClean] Preserved file because SHA-256 calculation failed: ' + CandidatePath);
    Exit;
  end;

  if ActualSha256 <> Lowercase(ExpectedSha256) then
  begin
    Log('[BoardGuard SafeClean] Preserved non-matching file: ' + CandidatePath + ' | expected=' + ExpectedSha256 + ' | actual=' + ActualSha256);
    Exit;
  end;

  if DeleteFile(CandidatePath) then
    Log('[BoardGuard SafeClean] Removed verified obsolete BoardGuard DLL: ' + CandidatePath + ' | sha256=' + ActualSha256)
  else
    Log('[BoardGuard SafeClean] Failed to delete verified obsolete DLL (preserved): ' + CandidatePath);
end;

procedure CleanupVerifiedObsoleteFiles;
var
  AppDir: String;
  AppFinalDir: String;
  InternalDir: String;
  InternalFinalDir: String;
  ExpectedInternalFinalDir: String;
begin
  if not VerifiedUpgrade then
  begin
    Log('[BoardGuard SafeClean] Skipped obsolete cleanup because this is not a verified upgrade.');
    Exit;
  end;

  AppDir := RemoveBackslashUnlessRoot(ExpandConstant('{app}'));
  if (not IsRealDirectory(AppDir)) or (not ResolveFinalPath(AppDir, AppFinalDir)) then
  begin
    Log('[BoardGuard SafeClean] Aborted cleanup: {app} is not a verifiable regular directory: ' + AppDir);
    Exit;
  end;
  if not SameText(AppFinalDir, VerifiedUpgradeFinalDir) then
  begin
    Log('[BoardGuard SafeClean] Aborted cleanup: {app} final path changed since pre-install verification.');
    Exit;
  end;

  InternalDir := AddBackslash(AppDir) + '_internal';
  if (not IsRealDirectory(InternalDir)) or (not ResolveFinalPath(InternalDir, InternalFinalDir)) then
  begin
    Log('[BoardGuard SafeClean] Aborted cleanup: _internal is not a verifiable regular directory: ' + InternalDir);
    Exit;
  end;
  ExpectedInternalFinalDir := AddBackslash(AppFinalDir) + '_internal';
  if not SameText(InternalFinalDir, ExpectedInternalFinalDir) then
  begin
    Log('[BoardGuard SafeClean] Aborted cleanup: _internal resolved path does not stay within {app}.');
    Exit;
  end;

  // 仅清理在真实 0.1.0 与 0.1.1 载荷中逐字节核实的三个废弃 ApiSet Stub DLL；
  // 任意同名但 SHA-256 不一致的文件，以及 _internal 下其他全部用户文件/子目录一律保留。
  SafeDeleteObsoleteInternalFile(
    InternalDir,
    InternalFinalDir,
    'api-ms-win-core-fibers-l1-1-1.dll',
    '5ef70308bcca628ce6b0e2856b15b1c7ae340c3f9bbbc4c1071d8c191a34a5c3'
  );
  SafeDeleteObsoleteInternalFile(
    InternalDir,
    InternalFinalDir,
    'api-ms-win-core-kernel32-legacy-l1-1-1.dll',
    '5200b16cb2ddc61cfc07373a9a84aa85a3ab50806ca96c879c883275832944c1'
  );
  SafeDeleteObsoleteInternalFile(
    InternalDir,
    InternalFinalDir,
    'api-ms-win-core-sysinfo-l1-2-0.dll',
    '8a0900788859d0eb51c2f48f50cc6ed376a120b518100fa20e11d7702ccde260'
  );
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  ErrorMsg: String;
begin
  Result := True;
  if CurPageID = wpSelectDir then
  begin
    if not ValidateInstallTarget(WizardDirValue, ErrorMsg) then
    begin
      if not WizardSilent then
        MsgBox(ErrorMsg, mbError, MB_OK);
      Result := False;
    end;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ErrorMsg: String;
begin
  Result := '';
  if not ValidateInstallTarget(ExpandConstant('{app}'), ErrorMsg) then
    Result := ErrorMsg;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    CleanupVerifiedObsoleteFiles;
end;
