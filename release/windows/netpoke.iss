; Netpoke for Windows: the installer (Inno Setup 6). Built by build-installer.ps1:
;   iscc /DAppVersion=0.7.0 /DStage=<unzipped netpoke-windows\netpoke> /DIcon=<netpoke.ico> /DOutDir=<dist> netpoke.iss
;
; Installs for the current user only (no administrator rights), to the same folder the zip
; bundle's Install.cmd uses, so an older zip install is upgraded in place. The installer is
; NOT code-signed: Windows SmartScreen shows "Windows protected your PC" (More info > Run anyway).

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef Stage
  #define Stage "stage"
#endif
#ifndef Icon
  #define Icon "netpoke.ico"
#endif
#ifndef OutDir
  #define OutDir "."
#endif

[Setup]
AppId={{A41C7E52-0D3B-4F86-8B19-5E2D90C6F7B3}
AppName=Netpoke
AppVersion={#AppVersion}
AppVerName=Netpoke {#AppVersion}
AppPublisher=Netpoke
AppComments=Run apps through a connection that works.
DefaultDirName={localappdata}\Programs\netpoke
; Fixed folder: sign-in entries and the netpoke command refer to it.
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutDir}
OutputBaseFilename=Netpoke-Setup-{#AppVersion}
SetupIconFile={#Icon}
UninstallDisplayIcon={app}\netpoke.ico
UninstallDisplayName=Netpoke
VersionInfoVersion={#AppVersion}
VersionInfoDescription=Netpoke setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
SetupLogging=yes

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked
Name: "cli"; Description: "Add the ""netpoke"" command for terminals (for advanced users)"; GroupDescription: "Advanced:"; Flags: unchecked

[InstallDelete]
; The previous version's code: removed first, so no stale module is left behind.
Type: filesandordirs; Name: "{app}\app"

[Files]
Source: "{#Stage}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\Netpoke"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m netpoke.gui"; WorkingDir: "{app}"; IconFilename: "{app}\netpoke.ico"; Comment: "Run apps through a connection that works"
Name: "{userdesktop}\Netpoke"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m netpoke.gui"; WorkingDir: "{app}"; IconFilename: "{app}\netpoke.ico"; Comment: "Run apps through a connection that works"; Tasks: desktopicon

[Run]
Filename: "{app}\python\python.exe"; Parameters: "-m netpoke register {code:PathFlag}"; WorkingDir: "{app}"; Flags: runhidden waituntilterminated; StatusMsg: "Finishing setup..."
Filename: "{app}\python\pythonw.exe"; Parameters: "-m netpoke.gui"; WorkingDir: "{app}"; Description: "Open Netpoke"; Flags: postinstall nowait skipifsilent

[UninstallRun]
; Stops running sessions, puts the Windows proxy setting back, removes sign-in entries, the
; relay certificate (Windows may ask to confirm), the netpoke command, logs and working files.
Filename: "{app}\python\python.exe"; Parameters: "-m netpoke unregister"; WorkingDir: "{app}"; Flags: runhidden waituntilterminated; RunOnceId: "NetpokeUnregister"

[UninstallDelete]
; Python writes __pycache__ folders at run time.
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\python"
Type: dirifempty; Name: "{app}"

[Code]
function PathFlag(Param: String): String;
begin
  if WizardIsTaskSelected('cli') then
    Result := '--path'
  else
    Result := '';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
  Py: String;
begin
  { An older Netpoke may be running: ask it to stop its apps (which puts their settings back)
    and close, before its files are replaced. }
  Py := ExpandConstant('{app}\python\python.exe');
  if FileExists(Py) then
    Exec(Py, '-m netpoke.gui --quit', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Settings: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    Settings := ExpandConstant('{userappdata}\netpoke');
    if DirExists(Settings) and not UninstallSilent() then
      if MsgBox('Also remove your Netpoke settings (your list of blocked sites and preferences)?' + #13#10#13#10 +
                'Choose No to keep them for a later install.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(Settings, True, True, True);
  end;
end;
