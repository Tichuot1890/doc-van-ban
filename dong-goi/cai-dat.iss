#define Ten "Đọc Văn Bản"
[Setup]
AppId={{6B0E2C7B-61B5-4E0C-9B7F-3E1B7A0D5C21}
AppName={#Ten}
AppVersion={#PhienBan}
AppPublisher=Tichuot1890
AppPublisherURL=https://github.com/Tichuot1890/doc-van-ban
DefaultDirName={localappdata}\Programs\DocVanBan
PrivilegesRequired=lowest
DisableWelcomePage=yes
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\ra
OutputBaseFilename=DocVanBan-Setup
SetupIconFile=bieu-tuong.ico
UninstallDisplayIcon={app}\DocVanBan.exe
UninstallDisplayName={#Ten}
Compression=lzma2/fast
SolidCompression=no
WizardStyle=modern
CloseApplications=no

[Messages]
SetupAppTitle=Cài đặt
SetupWindowTitle=Cài đặt %1
WizardReady=Sẵn sàng cài đặt
ReadyLabel1=[name] sẽ được cài vào máy của bạn.
ReadyLabel2a=Bấm Cài đặt để bắt đầu.
ReadyLabel2b=Bấm Cài đặt để bắt đầu.
ButtonInstall=&Cài đặt
ButtonNext=&Tiếp
ButtonBack=&Quay lại
ButtonCancel=Huỷ
ButtonFinish=&Xong
WizardInstalling=Đang cài đặt
InstallingLabel=Vui lòng chờ trong lúc [name] được cài vào máy.
StatusExtractFiles=Đang chép file...
StatusCreateIcons=Đang tạo biểu tượng...
StatusRunProgram=Đang hoàn tất...
FinishedHeadingLabel=Đã cài xong [name]
FinishedLabel=Mở chương trình bằng biểu tượng ngoài màn hình chính hoặc trong menu Start.
FinishedLabelNoIcons=Đã cài xong [name].
ClickFinish=Bấm Xong để đóng.
RunEntryExec=Mở %1 ngay
ExitSetupTitle=Thoát cài đặt
ExitSetupMessage=Chưa cài xong. Bạn có chắc muốn thoát không?
ConfirmUninstall=Gỡ %1 khỏi máy? Các file âm thanh đã tạo vẫn được giữ lại.
UninstalledAll=Đã gỡ %1 khỏi máy.

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\app"

[Files]
Source: "..\dist\DocVanBan\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
Source: "..\DocVanBan\*"; DestDir: "{app}\app"; Excludes: "KetQua,__pycache__,data"; Flags: recursesubdirs ignoreversion
Source: "GIAY-PHEP.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\models\*"; DestDir: "{app}\models"; Flags: recursesubdirs ignoreversion nocompression

[Icons]
Name: "{userprograms}\{#Ten}"; Filename: "{app}\DocVanBan.exe"
Name: "{userdesktop}\{#Ten}"; Filename: "{app}\DocVanBan.exe"

[Run]
Filename: "{app}\DocVanBan.exe"; Description: "{#Ten}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"

[Code]
procedure DongChuongTrinh;
var
  Ma: Integer;
begin
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM DocVanBan.exe', '', SW_HIDE, ewWaitUntilTerminated, Ma);
  Sleep(800);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  DongChuongTrinh;
  Result := '';
end;

procedure CurUninstallStepChanged(Buoc: TUninstallStep);
begin
  if Buoc = usUninstall then DongChuongTrinh;
end;
