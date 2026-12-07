; CCTV Bridge - Windows setup (Inno Setup 6). Open source, Apache-2.0.
; Build:  iscc /DAppVersion=2.0.0 windows\CCTVBridge.iss      (expects windows\dist\CCTVBridgeTray.exe + windows\cctv.ico)
; Silent: CCTVBridgeSetup.exe /VERYSILENT /PORTAL=https://portal.example /CODE=123456
; One-click: the portal's personal download is named CCTVBridgeSetup-123456.exe - the 6-digit one-time code in the
; file name is used (nothing to type; the portal page is skipped). Without it, the code is asked for as before.
;
; The setup asks for the portal address and an optional pairing code, then runs the portal's own install script
; (the same one as the PowerShell one-liner: private Python, signed + checksum-checked bridge, service at boot),
; and adds a tray icon that shows the bridge state. Uninstall removes the service, program and tray icon.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define DefaultPortal "https://cctv-agent.welovegoogle.ai"

[Setup]
AppId={{6C1D3E2A-7B4F-4C59-9A0E-CC7B1D9E2F41}
AppName=CCTV Bridge
AppVersion={#AppVersion}
AppPublisher=CCTV Bridge (open source)
AppPublisherURL=https://github.com/jattin01/cctv-bridge
DefaultDirName={autopf}\CCTVBridge Tray
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=dist
OutputBaseFilename=CCTVBridgeSetup-{#AppVersion}
SetupIconFile=cctv.ico
UninstallDisplayIcon={app}\CCTVBridgeTray.exe
UninstallDisplayName=CCTV Bridge
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
LicenseFile=..\LICENSE
CloseApplications=force

[Files]
Source: "dist\CCTVBridgeTray.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Registry]
Root: HKLM; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "CCTV Bridge Tray"; \
  ValueData: """{app}\CCTVBridgeTray.exe"""; Flags: uninsdeletevalue

[Icons]
Name: "{commonprograms}\CCTV Bridge tray"; Filename: "{app}\CCTVBridgeTray.exe"

[Run]
Filename: "{app}\CCTVBridgeTray.exe"; Description: "Show the CCTV Bridge tray icon"; \
  Flags: postinstall nowait runasoriginaluser skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/IM CCTVBridgeTray.exe /F"; Flags: runhidden; RunOnceId: "KillTray"
Filename: "powershell.exe"; \
  Parameters: "-NoProfile -ExecutionPolicy Bypass -Command ""if (Test-Path '{commonpf64}\CCTVBridge\uninstall.ps1') {{ & '{commonpf64}\CCTVBridge\uninstall.ps1' }"""; \
  Flags: runhidden waituntilterminated; RunOnceId: "RemoveService"

[Code]
var
  PortalPage: TInputQueryWizardPage;

function ParamOr(const Name, Default: String): String;
begin
  Result := ExpandConstant('{param:' + Name + '|' + Default + '}');
end;

function SafePortal(const S: String): Boolean;
var i: Integer; c: Char;
begin
  Result := ((Pos('https://', S) = 1) or (Pos('http://localhost', S) = 1)) and (Length(S) <= 200);
  if not Result then Exit;
  for i := 1 to Length(S) do begin
    c := S[i];
    if not (((c >= 'a') and (c <= 'z')) or ((c >= 'A') and (c <= 'Z')) or ((c >= '0') and (c <= '9'))
            or (c = '.') or (c = '-') or (c = ':') or (c = '/') or (c = '_')) then begin
      Result := False; Exit;
    end;
  end;
end;

function SafeCode(const S: String): Boolean;
var i: Integer;
begin
  Result := (S = '') or (Length(S) = 6);
  if not Result then Exit;
  for i := 1 to Length(S) do
    if (S[i] < '0') or (S[i] > '9') then begin Result := False; Exit; end;
end;

{ 6 digits after a '-' in the setup's own file name: CCTVBridgeSetup-123456.exe, also "... (1).exe" from browsers }
function FileCode: String;
var
  N: String;
  i, j: Integer;
  Good: Boolean;
begin
  Result := '';
  N := ExtractFileName(ExpandConstant('{srcexe}'));
  for i := 1 to Length(N) - 6 do begin
    if N[i] = '-' then begin
      Good := True;
      for j := i + 1 to i + 6 do
        if (N[j] < '0') or (N[j] > '9') then Good := False;
      if Good and (i + 7 <= Length(N)) then
        if (N[i + 7] >= '0') and (N[i + 7] <= '9') then Good := False;
      if Good then begin
        Result := Copy(N, i + 1, 6);
        Exit;
      end;
    end;
  end;
end;

function Portal: String;
begin
  if WizardSilent then Result := ParamOr('PORTAL', '{#DefaultPortal}') else Result := Trim(PortalPage.Values[0]);
  while (Length(Result) > 0) and (Result[Length(Result)] = '/') do Delete(Result, Length(Result), 1);
end;

function PairCode: String;
begin
  if WizardSilent then Result := ParamOr('CODE', FileCode) else Result := Trim(PortalPage.Values[1]);
  StringChangeEx(Result, ' ', '', True);
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  { personal download: portal address is the default one and the code is in the file name - nothing to ask }
  Result := (PageID = PortalPage.ID) and (FileCode <> '') and (ParamOr('PORTAL', '') = '');
end;

procedure InitializeWizard;
begin
  PortalPage := CreateInputQueryPage(wpLicense, 'Connect to your CCTV portal',
    'Where should this bridge send the cameras?',
    'Portal -> My cameras -> Install a bridge shows a 6-digit pairing code (valid 15 minutes). ' +
    'Leave the code empty to get a code from the bridge instead and type it into the portal.');
  PortalPage.Add('Portal address:', False);
  PortalPage.Add('Pairing code (optional):', False);
  PortalPage.Values[0] := ParamOr('PORTAL', '{#DefaultPortal}');
  PortalPage.Values[1] := ParamOr('CODE', FileCode);
  if FileCode <> '' then Log('Pairing code taken from the file name');
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = PortalPage.ID then begin
    if not SafePortal(Portal) then begin
      MsgBox('Enter the portal address starting with https:// (for example {#DefaultPortal}).', mbError, MB_OK);
      Result := False;
    end else if not SafeCode(PairCode) then begin
      MsgBox('The pairing code has 6 digits. Leave it empty if you do not have one.', mbError, MB_OK);
      Result := False;
    end;
  end;
end;

function InitializeSetup: Boolean;
begin
  Result := True;
  if WizardSilent and (not SafePortal(ParamOr('PORTAL', '{#DefaultPortal}')) or not SafeCode(ParamOr('CODE', FileCode))) then begin
    Log('Invalid /PORTAL or /CODE');
    Result := False;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Url, Cmd, LogFile: String;
  Rc: Integer;
  Show: Integer;
begin
  if CurStep <> ssPostInstall then Exit;
  Url := Portal + '/api/bridge/install.ps1';
  if PairCode <> '' then Url := Url + '?code=' + PairCode;
  LogFile := ExpandConstant('{commonappdata}\CCTVBridge-setup.log');
  { Windows PowerShell 5.1 must not inherit PowerShell 7 module paths (Get-FileHash etc. then fail to load). }
  Cmd := '-NoProfile -ExecutionPolicy Bypass -Command "$env:PSModulePath = [Environment]::GetEnvironmentVariable(''PSModulePath'', ''Machine''); ' +
         'Start-Transcript -Path ''' + LogFile + ''' -Force | Out-Null; ' +
         '[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; ' +
         '$s = $null; foreach ($i in 1..4) { try { $s = (New-Object Net.WebClient).DownloadString(''' + Url + '''); break } catch { Write-Host $_; Start-Sleep 10 } }; ' +
         '$rc = 0; try { if (-not $s) { throw ''Portal not reachable'' }; iex $s } ' +
         'catch { Write-Host $_; $rc = 1 }; Stop-Transcript | Out-Null; exit $rc"';
  if WizardSilent then Show := SW_HIDE else Show := SW_SHOWNORMAL;
  WizardForm.StatusLabel.Caption := 'Installing the bridge service (downloads about 60 MB, a few minutes)...';
  Log('Running portal install script: ' + Url);
  if not Exec('powershell.exe', Cmd, '', Show, ewWaitUntilTerminated, Rc) or (Rc <> 0) then begin
    Log('Install script failed, code ' + IntToStr(Rc));
    if not WizardSilent then
      MsgBox('The bridge service could not be installed (code ' + IntToStr(Rc) + ').' + #13#10 +
             'Check the internet connection and the portal address, then run this setup again.' + #13#10 +
             'Details: ' + LogFile, mbError, MB_OK);
  end;
end;
