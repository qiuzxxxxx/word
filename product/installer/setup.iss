; 学习工具安装向导（Inno Setup 6）
; 向导流程：欢迎 → 许可协议（license.txt） → 选择安装路径 → 安装 → 完成
;
; 构建前置：
;   1. 已执行 product/word.spec 生成 product/dist/word.exe
;   2. 本机安装 Inno Setup 6（https://jrsoftware.org/isdl.php）
; 构建命令：ISCC.exe product\installer\setup.iss
; 发布前再用 wrap-setup.ps1 封装安装包，提供独立的临时解包目录。
;
; 维护约定：
;   - MyAppVersion 发布前与 vocab_project/settings.py 的 APP_VERSION 同步
;   - license.txt 与 words/templates/partials/privacy_modal.html 正文保持同步
;     （docs/legal/user-agreement-*.md 归档即对应纯文本）

#define MyAppName "驻留集"
#define MyAppFullName "驻留集（考研英语学习平台）"
#define MyAppVersion "1.1.9"
#define MyAppPublisher "个人开发者"
#define MyAppURL "https://github.com/qiuzxxxxx/word"
#ifndef DesktopExe
  #define DesktopExe "..\dist\word.exe"
#endif

[Setup]
AppId={{7F3A2C5E-9B1D-4E6F-A8C2-5D3E7F9A1B4C}
AppName={#MyAppFullName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppFullName} v{#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases/latest
; 每用户安装：默认装到 %LOCALAPPDATA%\Programs\Lexizx，无需管理员权限。
; 软件的数据目录与自动更新都要求 exe 所在目录可写，故不装 Program Files。
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\Lexizx
DisableDirPage=no
DefaultGroupName={#MyAppFullName}
DisableProgramGroupPage=yes
LicenseFile=license.txt
OutputDir=..\dist\installer
OutputBaseFilename=StudyTool-Setup-{#MyAppVersion}
SetupIconFile=..\..\ioc\图标.ico
UninstallDisplayIcon={app}\word.exe
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
; 覆盖安装前自动关闭运行中的实例
CloseApplications=yes
RestartApplications=no

[Languages]
; 简体中文语言文件随项目自带（源自 Inno 官方 issrc 仓库，6.5.0+ 版，
; 部分 Inno 发行包不内置中文，放项目内保证任何机器都能构建）
Name: "chinesesimplified"; MessagesFile: "ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加图标："; Flags: unchecked

[Files]
Source: "{#DesktopExe}"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppFullName}"; Filename: "{app}\word.exe"; WorkingDir: "{app}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppFullName}"; Filename: "{app}\word.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\word.exe"; WorkingDir: "{app}"; Description: "立即启动 {#MyAppFullName}"; Flags: nowait postinstall skipifsilent

; 卸载仅移除安装的程序文件与快捷方式；data/ 目录中的用户学习数据默认保留，不随卸载删除。

[Code]
function CanWriteInstallDir(const Dir: String): Boolean;
var
  Parent, Probe, ProbeDir: String;
begin
  Result := False;
  Parent := Dir;
  while not DirExists(Parent) do begin
    if FileExists(Parent) or (ExtractFileDir(Parent) = Parent) then
      exit;
    Parent := ExtractFileDir(Parent);
  end;

  ProbeDir := '';
  if not DirExists(Dir) then begin
    ProbeDir := GenerateUniqueName(Parent, '.dir');
    if not CreateDir(ProbeDir) then
      exit;
    Parent := ProbeDir;
  end;
  try
    Probe := GenerateUniqueName(Parent, '.tmp');
    if SaveStringToFile(Probe, 'Lexizx', False) then
      Result := DeleteFile(Probe);
  finally
    if ProbeDir <> '' then
      RemoveDir(ProbeDir);
  end;
end;

function InstallDirError: String;
var
  Dir: String;
begin
  Result := '';
  Dir := WizardDirValue;
  if not CanWriteInstallDir(Dir) then begin
    Log('Install directory is not writable: ' + Dir);
    Result := '当前 Windows 账户无法写入所选安装目录：' + #13#10 + Dir + #13#10#13#10 +
      '请返回选择可写目录，例如：' + #13#10 +
      ExpandConstant('{localappdata}\Programs\Lexizx');
  end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  ErrorText: String;
begin
  Result := True;
  if CurPageID <> wpSelectDir then
    exit;
  ErrorText := InstallDirError;
  if ErrorText <> '' then begin
    SuppressibleMsgBox(ErrorText, mbError, MB_OK, IDOK);
    Result := False;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := InstallDirError;
end;
