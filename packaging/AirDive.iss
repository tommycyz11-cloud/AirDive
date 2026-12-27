; AirDive Windows x64 Installer Script (Inno Setup 6)
; Installs per-user into %LOCALAPPDATA%\Programs\AirDive (no UAC admin prompt required)
; so local config/model_config.json, trace/, and models/ remain writable right next to AirDive.exe.

#ifndef AppVersion
  #define AppVersion "v1.0.1"
#endif
#ifndef NumericVersion
  #define NumericVersion "1.0.1.0"
#endif

[Setup]
AppId={{8E9F4A21-6C5B-4B73-9D1A-2B8F7E3A4109}
AppName=AirDive
AppVersion={#AppVersion}
AppVerName=AirDive {#AppVersion}
AppPublisher=AirDive Open Source
AppPublisherURL=https://github.com/tommycyz11-cloud/AirDive
AppSupportURL=https://github.com/tommycyz11-cloud/AirDive/issues
AppUpdatesURL=https://github.com/tommycyz11-cloud/AirDive/releases
VersionInfoVersion={#NumericVersion}
VersionInfoDescription=AirDive — Voice-First Visual Desktop Agent for Windows
DefaultDirName={localappdata}\Programs\AirDive
DefaultGroupName=AirDive
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..
OutputBaseFilename=AirDive-{#AppVersion}-Windows-x64-Setup
SetupIconFile=..\AirDive.ico
UninstallDisplayIcon={app}\AirDive.exe
LicenseFile=..\LICENSE
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\AirDive\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\AirDive"; Filename: "{app}\AirDive.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\AirDive"; Filename: "{app}\AirDive.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\AirDive.exe"; Description: "{cm:LaunchProgram,AirDive}"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent
