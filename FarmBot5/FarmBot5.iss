[Setup]
AppId={{7D9E4B12-4F55-4E6A-9E3A-FB5100000001}
AppName=FarmBot 5
AppVersion=6.0.0-alpha10
AppPublisher=FarmBot
DefaultDirName={localappdata}\FarmBot5
DefaultGroupName=FarmBot 5
PrivilegesRequired=lowest
OutputDir=Output
OutputBaseFilename=FarmBot5-Setup
SetupIconFile=assets\farmbot5.ico
UninstallDisplayIcon={app}\FarmBot5.exe
Compression=lzma2
SolidCompression=yes
CloseApplications=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"
Name: "autostart"; Description: "Start FarmBot 5 automatically on Windows login (minimized to tray)"; GroupDescription: "Startup:"

[Files]
Source: "dist\FarmBot5\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion createallsubdirs

[Icons]
Name: "{userprograms}\FarmBot 5"; Filename: "{app}\FarmBot5.exe"
Name: "{userdesktop}\FarmBot 5"; Filename: "{app}\FarmBot5.exe"; Tasks: desktopicon
Name: "{userstartup}\FarmBot 5"; Filename: "{app}\FarmBot5.exe"; Parameters: "--hidden"; Tasks: autostart

[Run]
Filename: "{app}\FarmBot5.exe"; Description: "Open FarmBot 5"; Flags: nowait postinstall skipifsilent
