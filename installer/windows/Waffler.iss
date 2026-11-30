; Waffler unsigned installer for early testers
; Build with: iscc installer\windows\Waffler.iss

#define MyAppName "Waffler"
#define MyAppVersion "2.1.19"
#define MyAppPublisher "Waffler"
#define MyAppURL "https://wafflerai.com"
#define MyAppExeName "Waffler.exe"

[Setup]
AppId={{2C9F4E1A-8B3D-4F7C-A2E5-6D0B1C3F8E9A}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; 3.15 (OB10): one click. The folder page and the "Ready to install" page
; asked two questions nobody needs to answer; an upgrade keeps the folder
; it was installed to.
DisableDirPage=yes
DisableReadyPage=yes
; Waffler's own licence (MIT), shown on the installer's licence page. The
; third-party notices are installed with the app (_internal\THIRD-PARTY-NOTICES.txt).
LicenseFile=..\..\LICENSE
PrivilegesRequired=lowest
OutputDir=dist-installer
OutputBaseFilename=Waffler-Setup-{#MyAppVersion}
; Waffler's icon on the installer, and on its entry in Add/Remove Programs
; (the uninstall key's DisplayIcon; without it Windows shows the uninstaller's
; Inno Setup icon). tests/test_windows_installer_icon.py.
SetupIconFile=..\..\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
; The wizard in the app's dark look (Inno Setup 6.6 or later; CI's runner has
; 6.7.1): the windows11 style forced dark, no bevel lines, the app's dark
; brown background (#12100E, the dark --bg in ui/meetings.css), and Waffler's
; own pictures instead of Inno's box and disc, at every DPI.
; scripts/installer_images.py makes them from icon_master_1024.png.
WizardStyle=modern dark windows11 hidebevels
WizardBackColor=#12100E
WizardImageBackColor=#12100E
WizardImageFile=wizard\large-164x314.png,wizard\large-192x386.png,wizard\large-246x459.png,wizard\large-273x556.png,wizard\large-328x604.png,wizard\large-355x700.png,wizard\large-410x797.png
WizardSmallImageFile=wizard\small-55x55.png,wizard\small-64x68.png,wizard\small-83x80.png,wizard\small-92x97.png,wizard\small-110x106.png,wizard\small-119x123.png,wizard\small-138x140.png
Compression=lzma
SolidCompression=yes
ArchitecturesInstallIn64BitMode=x64compatible
; v3.14.73 — when updating over a running Waffler, force-close every running
; instance (main + overlay subprocess) via Restart Manager before copying
; files, so locked _internal\ DLLs don't make the install silently skip them.
; The in-app updater also force-kills Waffler.exe first; this covers manual
; re-runs of the installer too. RestartApplications=no because the updater
; (or the user) owns the relaunch.
CloseApplications=force
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no
AppMutex=Waffler-Single-Instance-Mutex-v1

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Registry]
; Start at sign-in is switched on and off inside Waffler (setup and
; Settings), which writes this value itself; the installer never creates it
; (ValueType: none), so there is one switch, not two. Uninstalling removes it.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueName: "Waffler"; ValueType: none; Flags: uninsdeletevalue
; Windows' record of an "Off" chosen in Task Manager's Startup apps.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"; ValueName: "Waffler"; ValueType: none; Flags: uninsdeletevalue

[InstallDelete]
; Wipe the previous _internal before the new one is copied. [Files] below uses
; ignoreversion/recursesubdirs, which overwrites and adds but NEVER removes
; orphans, so anything dropped from a later build survived every upgrade. A
; v3.14.79 install was found still carrying: 14 src modules deleted back around
; v2.0.1; a python313.dll plus 211 cp313 .pyd files from a Python 3.13-era build
; (releases ship on 3.11, so none of them can even load); and a 23 MB
; WafflerOverlay bundle from an overlay architecture nothing has referenced for
; months. Deleting the folder first makes every install start from exactly what
; the build produced.
;
; Scope is deliberately only _internal: {app} itself keeps its uninstaller, and
; user data lives in ~/.waffler-hosted and ~/.waffler, not here. CloseApplications
; above has already force-closed any running instance before this runs.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
; Resolve from this .iss location (installer\windows\) back to repo root
Source: "..\..\dist\Waffler\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
// v3.14.100: remove uninstallers left behind by older installs. Setup names
// its uninstaller unins000, unins001 and so on, and starts a new number when
// it cannot append to the existing log. A real install folder held unins000
// from March beside unins001 from September, while Add/Remove Programs
// pointed only at unins001, so unins000 was an orphan. After installing,
// delete every unins###.exe/.dat/.msg except the uninstaller this install
// registered ({uninstallexe}).
procedure DeleteStaleUninstallers;
var
  FindRec: TFindRec;
  AppDir, Current, Base, Ext: String;
begin
  AppDir := AddBackslash(ExpandConstant('{app}'));
  Current := ChangeFileExt(ExtractFileName(ExpandConstant('{uninstallexe}')), '');
  if FindFirst(AppDir + 'unins???.*', FindRec) then
  begin
    try
      repeat
        Base := ChangeFileExt(FindRec.Name, '');
        Ext := ExtractFileExt(FindRec.Name);
        if (CompareText(Base, Current) <> 0) and
           ((CompareText(Ext, '.exe') = 0) or (CompareText(Ext, '.dat') = 0) or
            (CompareText(Ext, '.msg') = 0)) then
        begin
          if DeleteFile(AppDir + FindRec.Name) then
            Log('Removed stale uninstaller file: ' + FindRec.Name)
          else
            Log('Could not remove stale uninstaller file: ' + FindRec.Name);
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    DeleteStaleUninstallers;
end;
