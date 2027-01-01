; Inno Setup 6 script for the Odysseus Windows desktop app.
; Build from the repository root with:
;   powershell -ExecutionPolicy Bypass -File .\build-windows-installer.ps1

#ifndef AppSource
#define AppSource "..\dist\Odysseus"
#endif
#ifndef AppOutput
#define AppOutput "..\dist\installer"
#endif
#ifndef AppVersion
#define AppVersion "0.0.0"
#endif

[Setup]
AppId={{7E6B7E42-3F1C-4F0B-9B5A-6E2A9C1D4A10}
AppName=Odysseus
AppVersion={#AppVersion}
AppPublisher=Odysseus
AppPublisherURL=https://github.com/odysseus-dev/odysseus
AppSupportURL=https://github.com/odysseus-dev/odysseus/issues
DefaultDirName={localappdata}\Programs\Odysseus
DefaultGroupName=Odysseus
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir={#AppOutput}
OutputBaseFilename=Odysseus-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupIconFile={#SourcePath}\..\static\icon.ico
UninstallDisplayIcon={app}\Odysseus.exe
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"
Name: "startup"; Description: "Start Odysseus when I sign in"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
Source: "{#AppSource}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Odysseus"; Filename: "{app}\Odysseus.exe"; WorkingDir: "{app}"
Name: "{group}\Uninstall Odysseus"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Odysseus"; Filename: "{app}\Odysseus.exe"; WorkingDir: "{app}"; Tasks: desktopicon
Name: "{userstartup}\Odysseus"; Filename: "{app}\Odysseus.exe"; WorkingDir: "{app}"; Tasks: startup

[Run]
Filename: "{app}\Odysseus.exe"; Description: "Launch Odysseus"; Flags: nowait postinstall skipifsilent
