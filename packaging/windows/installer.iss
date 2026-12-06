#ifndef AppVersion
  #error AppVersion must be supplied by the build
#endif
#ifndef Flavor
  #error Flavor must be supplied by the build
#endif
#ifndef BundleDir
  #error BundleDir must be supplied by the build
#endif
#ifndef OutputRoot
  #error OutputRoot must be supplied by the build
#endif

; Install directory of Neuron Graph RAG, the name before the rename (#361).
#define LegacyAppDir "{localappdata}\Programs\Neuron Graph RAG"

[Setup]
; Same AppId as Neuron Graph RAG, so this install upgrades it in place of a second entry.
AppId={{CC547682-8A6D-4762-A489-EF63CBCA6F40}
AppName=Neuron Tickets Library
AppVersion={#AppVersion}
AppVerName=Neuron Tickets Library {#AppVersion} ({#Flavor})
AppPublisher=Liplus Project
DefaultDirName={localappdata}\Programs\Neuron Tickets Library
; The upgrade moves to the new directory instead of reusing the legacy one.
UsePreviousAppDir=no
DefaultGroupName=Neuron Tickets Library
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputRoot}
OutputBaseFilename=NTL-{#AppVersion}-windows-x64-{#Flavor}-setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\NTL.exe
CloseApplications=yes
RestartApplications=no
DisableProgramGroupPage=yes
LicenseFile={#BundleDir}\licenses\Setup-LICENSE.txt

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal\neuron_tickets_library-*.dist-info"
; The legacy install (NGR.exe) is superseded by this one; CloseApplications offers
; to close an NGR.exe still running from it.
Type: filesandordirs; Name: "{#LegacyAppDir}"
Type: filesandordirs; Name: "{userprograms}\Neuron Graph RAG"

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\Configure MCP clients"; Filename: "{app}\NTL.exe"; Parameters: "--configure-clients"
Name: "{group}\Licenses and notices"; Filename: "{app}\licenses\README.txt"
Name: "{group}\Uninstall Neuron Tickets Library"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\NTL.exe"; Parameters: "--configure-clients"; Description: "Configure Codex or Claude Code MCP connection"; Flags: postinstall skipifsilent unchecked nowait; Check: not UpgradedFromLegacy
; Clients registered as ngr-shared still point at the removed NGR.exe: re-register by default.
Filename: "{app}\NTL.exe"; Parameters: "--configure-clients"; Description: "Re-register MCP clients (ngr-shared becomes ntl-shared)"; Flags: postinstall skipifsilent nowait; Check: UpgradedFromLegacy

[Code]
var
  LegacyInstallFound: Boolean;

function UpgradedFromLegacy(): Boolean;
begin
  Result := LegacyInstallFound;
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  LegacyInstallFound := FileExists(ExpandConstant('{#LegacyAppDir}\NGR.exe'));
  if WizardSilent and (CompareText(ExpandConstant('{param:ACCEPTVCRUNTIME|}'), 'yes') <> 0) then
  begin
    Log('Silent installation refused: /ACCEPTVCRUNTIME=yes is required.');
    Result := False;
  end;
end;
