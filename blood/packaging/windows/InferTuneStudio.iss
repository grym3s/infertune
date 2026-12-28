; InferTune Studio — Single-File Windows x64 Installer (Inno Setup 6)
; Compiles into InferTuneStudio-Setup-x64.exe via ISCC.exe (pre-installed on windows-latest).

#ifndef AppVersion
  #define AppVersion "0.0.23"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\target\infertune-studio-0.0.23-windows-x64"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\target"
#endif

[Setup]
AppId={{8D6B2A1E-5C41-4F7A-9B0D-2E8C7D6A4F01}
AppName=InferTune Studio
AppVersion={#AppVersion}
AppPublisher=InferTune / RadeonTune
AppPublisherURL=https://github.com/grym3s/infertune
DefaultDirName={autopf}\InferTune Studio
DefaultGroupName=InferTune Studio
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#OutputDir}
OutputBaseFilename=InferTuneStudio-Setup-x64
SetupIconFile=infertune-studio.ico
UninstallDisplayIcon={app}\infertune-studio.exe
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &Desktop shortcut"; GroupDescription: "Additional icons:"; Flags: checkedonce

[Files]
Source: "{#SourceDir}\infertune-studio.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\infertune-web-blood.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\infertuned-blood.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\infertune-cli-blood.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\infertune-tui-blood.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\infertune-studio.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\InferTuneStudio.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\install-blood-windows.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\uninstall-blood-windows.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\manifest.json"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\SHA256SUMS.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\InferTune Studio"; Filename: "{app}\infertune-studio.exe"; IconFilename: "{app}\infertune-studio.ico"
Name: "{group}\InferTune Studio (Mock Sandbox)"; Filename: "{app}\infertune-studio.exe"; Parameters: "--mock"; IconFilename: "{app}\infertune-studio.ico"
Name: "{group}\InferTune Terminal TUI"; Filename: "{app}\infertune-tui-blood.exe"; IconFilename: "{app}\infertune-studio.ico"
Name: "{group}\Uninstall InferTune Studio"; Filename: "{uninstallexe}"
Name: "{autodesktop}\InferTune Studio"; Filename: "{app}\infertune-studio.exe"; IconFilename: "{app}\infertune-studio.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\infertune-studio.exe"; Description: "Launch InferTune Studio"; Flags: nowait postinstall skipifsilent
