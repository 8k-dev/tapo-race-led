#define AppName "Tapo Race LED"
#define AppVersion "0.2.0-beta"
#define AppPublisher "8k-dev"
#define AppExeName "TapoRaceLED.exe"

[Setup]
AppId={{32BA6062-69FB-4B35-B8EA-7BDFF70FBDBB}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL=https://github.com/8k-dev/tapo-race-led
AppSupportURL=https://github.com/8k-dev/tapo-race-led/issues
AppUpdatesURL=https://github.com/8k-dev/tapo-race-led/releases
DefaultDirName={localappdata}\Programs\TapoRaceLED
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=dist\installer
OutputBaseFilename=TapoRaceLED-Setup-{#AppVersion}
SetupIconFile=app.ico
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "dist\TapoRaceLED\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "config.example.json"; DestDir: "{app}"; Flags: ignoreversion
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "app.ico"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent

[Code]
var
  ConfigPage: TInputQueryWizardPage;

procedure InitializeWizard;
begin
  ConfigPage := CreateInputQueryPage(wpSelectTasks,
    'Tapo device setup', 'Connect your Tapo L900',
    'Enter your TP-Link Tapo account and the local IP address of the LED strip. You can edit these later in config.json.');
  ConfigPage.Add('Tapo account email:', False);
  ConfigPage.Add('Tapo account password:', True);
  ConfigPage.Add('Device IP address:', False);
  ConfigPage.Add('Brightness (1-100):', False);
  ConfigPage.Values[3] := '100';
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if (PageID = ConfigPage.ID) and FileExists(ExpandConstant('{app}\config.json')) then
    Result := True;
end;

function JsonEscape(S: String): String;
var
  I: Integer;
  C: Char;
begin
  Result := '';
  for I := 1 to Length(S) do
  begin
    C := S[I];
    if C = '\' then
      Result := Result + '\\'
    else if C = '"' then
      Result := Result + '\"'
    else
      Result := Result + C;
  end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if (not WizardSilent) and (CurPageID = ConfigPage.ID) then
  begin
    if Trim(ConfigPage.Values[0]) = '' then
    begin
      MsgBox('Please enter your Tapo account email.', mbError, MB_OK);
      Result := False;
      Exit;
    end;
    if Trim(ConfigPage.Values[1]) = '' then
    begin
      MsgBox('Please enter your Tapo account password.', mbError, MB_OK);
      Result := False;
      Exit;
    end;
    if Trim(ConfigPage.Values[2]) = '' then
    begin
      MsgBox('Please enter the local IP address of the LED strip.', mbError, MB_OK);
      Result := False;
      Exit;
    end;
  end;
end;

procedure WriteConfigFile;
var
  Brightness: Integer;
  Json: String;
begin
  // Silent/unattended installs skip the wizard; do not write a broken config.
  if (Trim(ConfigPage.Values[0]) = '') or (Trim(ConfigPage.Values[1]) = '') or (Trim(ConfigPage.Values[2]) = '') then
    Exit;

  Brightness := StrToIntDef(Trim(ConfigPage.Values[3]), 100);
  if (Brightness < 1) or (Brightness > 100) then
    Brightness := 100;

  Json := '{' + #13#10 +
    '  "backend": "tapo",' + #13#10 +
    '  "tapo_email": "' + JsonEscape(Trim(ConfigPage.Values[0])) + '",' + #13#10 +
    '  "tapo_password": "' + JsonEscape(Trim(ConfigPage.Values[1])) + '",' + #13#10 +
    '  "tapo_device_ip": "' + JsonEscape(Trim(ConfigPage.Values[2])) + '",' + #13#10 +
    '  "brightness": ' + IntToStr(Brightness) + #13#10 +
    '}';

  SaveStringToFile(ExpandConstant('{app}\config.json'), Json, False);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if not FileExists(ExpandConstant('{app}\config.json')) then
      WriteConfigFile;
  end;
end;
