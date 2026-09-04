<#
.SYNOPSIS
    Installs tunerd as a Windows service and adds a RadeonTune start menu
    shortcut (docs/ARCHITECTURE.md "Packaging").

.DESCRIPTION
    Creates the "tunerd" Windows service via sc.exe, running
    `python -m daemon.tunerd` under the venv interpreter shipped with the
    install (no third-party service wrapper / NSSM dependency: sc.exe
    with a Python entry point that installs itself as a service using
    pywin32's win32serviceutil would need extra glue, so instead this
    script wraps the plain `python -m daemon.tunerd` invocation with the
    Windows built-in `sc.exe create ... binPath= "... "` mechanism, using
    a small wrapper batch file so sc.exe has a single quoted executable
    path to launch (sc.exe does not itself support argv splitting the way
    a shell does)).

.PARAMETER InstallDir
    Where to copy the application (default: $env:ProgramFiles\RadeonTune).

.PARAMETER SourceDir
    Repo root to copy from (default: parent of this script's directory).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File packaging\windows\install-service.ps1
#>

[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:ProgramFiles "RadeonTune"),
    [string]$SourceDir = (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
)

$ErrorActionPreference = "Stop"

function Assert-Admin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "install-service.ps1 must be run from an elevated (Administrator) PowerShell prompt."
    }
}

Assert-Admin

Write-Host "==> installing RadeonTune / tunerd from $SourceDir into $InstallDir"

# -- copy application files -------------------------------------------------
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
foreach ($item in @("client", "daemon", "shared", "docs", "run.py", "pyproject.toml", "requirements.txt", "README.md", "LICENSE")) {
    $src = Join-Path $SourceDir $item
    if (Test-Path $src) {
        $dst = Join-Path $InstallDir $item
        if (Test-Path $dst) { Remove-Item -Recurse -Force $dst }
        Copy-Item -Recurse -Force $src $dst
    }
}

# -- venv ---------------------------------------------------------------
$pythonBin = if ($env:PYTHON_BIN) { $env:PYTHON_BIN } else { "python" }
$venvDir = Join-Path $InstallDir "venv"
Write-Host "==> creating venv at $venvDir with $pythonBin"
& $pythonBin -m venv $venvDir
$venvPython = Join-Path $venvDir "Scripts\python.exe"
& $venvPython -m pip install --upgrade pip | Out-Null
& $venvPython -m pip install -r (Join-Path $InstallDir "requirements.txt")
& $venvPython -m pip install $InstallDir

# -- service wrapper batch file -------------------------------------------
# sc.exe's binPath= takes one executable + its literal argv; it can't run
# "python -m daemon.tunerd" as two separate tokens reliably across quoting
# edge cases, so we point it at a tiny .bat that does the "-m" invocation
# with the venv interpreter and the install dir as its working directory
# (state-dir/log defaults in daemon/tunerd.py assume PROGRAMDATA on
# Windows, which this doesn't need to change).
$wrapperPath = Join-Path $InstallDir "tunerd-service.bat"
@"
@echo off
cd /d "$InstallDir"
"$venvPython" -m daemon.tunerd %*
"@ | Set-Content -Encoding ASCII $wrapperPath

# -- install the service ----------------------------------------------------
$serviceName = "tunerd"
$existing = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "==> service '$serviceName' already exists; stopping and removing it first"
    Stop-Service -Name $serviceName -Force -ErrorAction SilentlyContinue
    sc.exe delete $serviceName | Out-Null
    Start-Sleep -Seconds 1
}

Write-Host "==> creating service '$serviceName'"
$binPath = "`"$wrapperPath`""
sc.exe create $serviceName binPath= $binPath start= auto DisplayName= "tunerD (RadeonTune GPU daemon)" | Out-Null
sc.exe description $serviceName "Privileged AMD Radeon GPU tuning daemon for RadeonTune (docs/ARCHITECTURE.md)." | Out-Null
sc.exe failure $serviceName reset= 86400 actions= restart/2000/restart/5000/restart/10000 | Out-Null

Write-Host "==> starting service '$serviceName'"
Start-Service -Name $serviceName

# -- start menu shortcut -----------------------------------------------
$startMenuDir = Join-Path $env:ProgramData "Microsoft\Windows\Start Menu\Programs"
$shortcutPath = Join-Path $startMenuDir "RadeonTune.lnk"
Write-Host "==> creating start menu shortcut at $shortcutPath"
$wshShell = New-Object -ComObject WScript.Shell
$shortcut = $wshShell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $venvPython
$shortcut.Arguments = "`"$(Join-Path $InstallDir 'run.py')`""
$shortcut.WorkingDirectory = $InstallDir
$shortcut.IconLocation = $venvPython
$shortcut.Description = "RadeonTune: AMD Radeon GPU tuning"
$shortcut.Save()

Write-Host "==> done."
Write-Host "    Service: sc.exe query $serviceName"
Write-Host "    Launch:  $venvPython $(Join-Path $InstallDir 'run.py')"
