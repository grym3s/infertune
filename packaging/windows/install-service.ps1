#requires -Version 7.0
<# Install or upgrade the Windows beta service from a verified source release.
   PackagePath is a directory or ZIP with build-manifest.json and a Windows
   hash-locked dependency file. Run from elevated PowerShell 7. #>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$PackagePath,
    [string]$InstallDir = (Join-Path $env:ProgramFiles 'RadeonTune'),
    [string]$PythonExe = 'py',
    [string[]]$PythonArgs = @('-3.12'),
    [string]$ClientUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name,
    [int]$HealthTimeoutSeconds = 30
)

$ErrorActionPreference = 'Stop'
$serviceName = 'tunerd'
$groupName = 'RadeonTune Users'
$root = [IO.Path]::GetFullPath($InstallDir).TrimEnd([IO.Path]::DirectorySeparatorChar)
$releases = Join-Path $root 'releases'
$current = Join-Path $root 'current'
$shortcutPath = Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\RadeonTune.lnk'
$ownershipPath = Join-Path $root 'install-ownership.json'
$receiptPath = Join-Path $root 'last-install-receipt.json'
$statePath = Join-Path $env:ProgramData 'tunerd'
$stage = Join-Path $releases ('.stage-' + [guid]::NewGuid().ToString('N'))
$next = Join-Path $root ('.next-' + [guid]::NewGuid().ToString('N'))
$oldLink = Join-Path $root ('.previous-' + [guid]::NewGuid().ToString('N'))
$newRelease = $null
$previousRelease = $null
$newReleaseCreated = $false
$serviceChanged = $false
$switched = $false
$firstServiceInstalled = $false
$groupCreated = $false
$memberAdded = $false
$stateCreated = $false

function Assert-OperatorAndRoot {
    if ($env:OS -ne 'Windows_NT') { throw 'Windows installation requires Windows.' }
    if ([Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne [Runtime.InteropServices.Architecture]::X64) {
        throw 'This package contains win_amd64 wheels and requires x64 Windows.'
    }
    $principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run from elevated Administrator PowerShell.'
    }
    $programFiles = [IO.Path]::GetFullPath($env:ProgramFiles).TrimEnd([IO.Path]::DirectorySeparatorChar)
    if ($root -eq $programFiles -or [IO.Path]::GetPathRoot($root) -eq $root) {
        throw "InstallDir is too broad: $root"
    }
    if ($HealthTimeoutSeconds -lt 1 -or $HealthTimeoutSeconds -gt 300) {
        throw 'HealthTimeoutSeconds must be between 1 and 300.'
    }
}

function Invoke-Checked([string]$Executable, [string[]]$Arguments) {
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Executable exited with code $LASTEXITCODE" }
}

function Get-ReleasePython([string]$ReleaseDir) {
    Join-Path $ReleaseDir 'venv\Scripts\python.exe'
}

function Invoke-ServiceHost([string]$ReleaseDir, [string]$Command) {
    $python = Get-ReleasePython $ReleaseDir
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Missing service Python: $python" }
    $arguments = @('-m', 'daemon.windows_service')
    if ($Command -eq 'install' -or $Command -eq 'update') { $arguments += @('--startup', 'auto') }
    Invoke-Checked $python ($arguments + @($Command))
}

function Get-PythonDllTag([string]$ReleaseDir) {
    $python = Get-ReleasePython $ReleaseDir
    $tag = (& $python -c 'import sys; print(f"{sys.version_info.major}{sys.version_info.minor}")').Trim()
    if ($LASTEXITCODE -ne 0 -or $tag -ne '312') {
        throw "Windows package requires CPython 3.12, got DLL tag $tag from $python"
    }
    $tag
}

function Install-Pywin32Host([string]$ReleaseDir) {
    $site = Join-Path $ReleaseDir 'venv\Lib\site-packages'
    $scripts = Join-Path $ReleaseDir 'venv\Scripts'
    $tag = Get-PythonDllTag $ReleaseDir
    foreach ($name in @('pythonservice.exe', "pywintypes$tag.dll", "pythoncom$tag.dll")) {
        $subdir = if ($name -eq 'pythonservice.exe') { 'win32' } else { 'pywin32_system32' }
        $source = Join-Path (Join-Path $site $subdir) $name
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
            throw "Staged pywin32 wheel is incomplete: missing $source"
        }
        Copy-Item -LiteralPath $source -Destination (Join-Path $scripts $name) -Force
    }
    $python = Get-ReleasePython $ReleaseDir
    $baseDll = (& $python -c 'import pathlib, sys; print(pathlib.Path(sys.base_prefix) / f"python{sys.version_info.major}{sys.version_info.minor}.dll")').Trim()
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $baseDll -PathType Leaf)) {
        throw "Base CPython DLL is unavailable for the service host: $baseDll"
    }
    Copy-Item -LiteralPath $baseDll -Destination (Join-Path $scripts "python$tag.dll") -Force
    $baseRoot = Split-Path -Parent $baseDll
    foreach ($name in @('VCRUNTIME140.dll', 'VCRUNTIME140_1.dll')) {
        $source = Join-Path $baseRoot $name
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
            throw "Base CPython runtime is incomplete for the service host: $source"
        }
        Copy-Item -LiteralPath $source -Destination (Join-Path $scripts $name) -Force
    }
}

function Assert-Pywin32Host([string]$ReleaseDir) {
    $scripts = Join-Path $ReleaseDir 'venv\Scripts'
    $tag = Get-PythonDllTag $ReleaseDir
    foreach ($name in @(
        'pythonservice.exe', "python$tag.dll", "pywintypes$tag.dll", "pythoncom$tag.dll",
        'VCRUNTIME140.dll', 'VCRUNTIME140_1.dll'
    )) {
        $path = Join-Path $scripts $name
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
            throw "Staged service host is incomplete: missing $path"
        }
    }
}

function Wait-ServiceState([string]$Desired) {
    $deadline = [DateTime]::UtcNow.AddSeconds($HealthTimeoutSeconds)
    do {
        $service = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
        if ($service -and [string]$service.Status -eq $Desired) { return }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Service $serviceName did not reach $Desired within $HealthTimeoutSeconds seconds."
}

function Stop-Tunerd {
    $service = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
    if ($service -and $service.Status -ne 'Stopped') {
        Stop-Service -Name $serviceName -Force
        Wait-ServiceState 'Stopped'
    }
}

function Start-Tunerd {
    Start-Service -Name $serviceName
    Wait-ServiceState 'Running'
}

function Test-PipeHealth([string]$ReleaseDir) {
    $python = Get-ReleasePython $ReleaseDir
    $deadline = [DateTime]::UtcNow.AddSeconds($HealthTimeoutSeconds)
    do {
        # AsyncIpcClient.connect() performs the named-pipe hello handshake.
        & $python -m client.cli --json status *> $null
        if ($LASTEXITCODE -eq 0) { return }
        Start-Sleep -Milliseconds 500
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Service started but pipe hello/status failed for $ReleaseDir."
}

function Get-CurrentRelease {
    if (-not (Test-Path -LiteralPath $current)) { return $null }
    $link = Get-Item -LiteralPath $current -Force
    if (-not ($link.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Refusing non-junction current path: $current"
    }
    $target = [IO.Path]::GetFullPath([string]@($link.Target)[0])
    if (-not $target.StartsWith($releases + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Current junction leaves owned releases: $target"
    }
    $target
}

function Remove-Junction([string]$Path) {
    if (Test-Path -LiteralPath $Path) {
        $item = Get-Item -LiteralPath $Path -Force
        if (-not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Refusing to remove non-junction: $Path"
        }
        [IO.Directory]::Delete($Path)
    }
}

function Switch-Current([string]$Target) {
    New-Item -ItemType Junction -Path $next -Target $Target | Out-Null
    if (Test-Path -LiteralPath $current) { Move-Item -LiteralPath $current -Destination $oldLink }
    try {
        Move-Item -LiteralPath $next -Destination $current
    } catch {
        if (Test-Path -LiteralPath $oldLink) { Move-Item -LiteralPath $oldLink -Destination $current }
        throw
    }
}

function Ensure-ClientGroup {
    $group = Get-LocalGroup -Name $groupName -ErrorAction SilentlyContinue
    if (-not $group) {
        New-LocalGroup -Name $groupName -Description 'RadeonTune named-pipe clients' | Out-Null
        $script:groupCreated = $true
    }
    $identity = [Security.Principal.NTAccount]::new($ClientUser)
    $sid = $identity.Translate([Security.Principal.SecurityIdentifier]).Value
    $members = @(Get-LocalGroupMember -Group $groupName -ErrorAction SilentlyContinue)
    if (-not @($members | Where-Object { $_.SID.Value -eq $sid }).Count) {
        Add-LocalGroupMember -Group $groupName -Member $ClientUser
        $script:memberAdded = $true
    }
}

function Write-Receipt([string]$Outcome, [string]$Detail) {
    [pscustomobject]@{
        outcome = $Outcome
        at_utc = [DateTime]::UtcNow.ToString('o')
        previous_release = $previousRelease
        attempted_release = $newRelease
        detail = $Detail
    } | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $receiptPath -Encoding utf8
}

Assert-OperatorAndRoot
$previousRelease = Get-CurrentRelease
$existingService = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
if (($null -eq $previousRelease) -ne ($null -eq $existingService)) {
    throw 'Service and current junction ownership disagree; manual repair is required.'
}
if ($previousRelease -and -not (Test-Path -LiteralPath $ownershipPath -PathType Leaf)) {
    throw 'Existing install has no ownership record; manual repair is required.'
}
$ownership = if ($previousRelease) {
    Get-Content -LiteralPath $ownershipPath -Raw | ConvertFrom-Json
} else { $null }
if ($ownership -and $ownership.client_user -ine $ClientUser) {
    throw 'Upgrade ClientUser must match the owned installation; add other users to the local group separately.'
}
if (-not $previousRelease -and (Test-Path -LiteralPath $statePath)) {
    throw "Refusing to take ownership of an existing state directory: $statePath"
}
New-Item -ItemType Directory -Path $releases -Force | Out-Null

try {
    New-Item -ItemType Directory -Path $stage | Out-Null
    $source = (Resolve-Path -LiteralPath $PackagePath).Path
    if ($source -ieq $root -or $source.StartsWith($root + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'PackagePath must be outside InstallDir.'
    }
    if (Test-Path -LiteralPath $source -PathType Container) {
        & (Join-Path $PSScriptRoot 'Test-RadeonTunePackage.ps1') -PackageDir $source | Out-Null
        Get-ChildItem -LiteralPath $source -Force | Copy-Item -Destination $stage -Recurse -Force
    } elseif ([IO.Path]::GetExtension($source) -ieq '.zip') {
        # ExtractToDirectory rejects entries escaping stage; verify all bytes next.
        [IO.Compression.ZipFile]::ExtractToDirectory($source, $stage, $true)
    } else {
        throw 'PackagePath must be a release directory or ZIP archive.'
    }
    $package = & (Join-Path $PSScriptRoot 'Test-RadeonTunePackage.ps1') -PackageDir $stage
    $newRelease = Join-Path $releases $package.Version
    if ($previousRelease -and $previousRelease -ieq $newRelease) {
        throw "Version $($package.Version) is already current."
    }
    if (Test-Path -LiteralPath $newRelease) { throw "Release directory already exists: $newRelease" }

    Invoke-Checked $PythonExe ($PythonArgs + @('-m', 'venv', (Join-Path $stage 'venv')))
    $stagedPython = Get-ReleasePython $stage
    Invoke-Checked $stagedPython @('-m', 'pip', 'install', '--require-hashes', '-r', (Join-Path $stage 'requirements-windows.lock'))
    Invoke-Checked $stagedPython @('-m', 'pip', 'install', '--no-deps', '--no-build-isolation', $stage)
    Install-Pywin32Host $stage
    Assert-Pywin32Host $stage
    Move-Item -LiteralPath $stage -Destination $newRelease
    $newReleaseCreated = $true
    Ensure-ClientGroup
    if (-not (Test-Path -LiteralPath $statePath)) {
        New-Item -ItemType Directory -Path $statePath | Out-Null
        $stateCreated = $true
    }

    if ($previousRelease) {
        $serviceChanged = $true
        Invoke-ServiceHost $newRelease 'update'
        Stop-Tunerd
    }
    Switch-Current $newRelease
    $switched = $true
    if (-not $previousRelease) {
        $firstServiceInstalled = $true
        Invoke-ServiceHost $newRelease 'install'
    }
    Start-Tunerd
    Test-PipeHealth $newRelease

    New-Item -ItemType Directory -Path (Split-Path -Parent $shortcutPath) -Force | Out-Null
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = Get-ReleasePython $current
    $shortcut.Arguments = '"' + (Join-Path $current 'run.py') + '"'
    $shortcut.WorkingDirectory = $current
    $shortcut.Description = 'RadeonTune Windows beta'
    $shortcut.Save()
    [pscustomobject]@{
        group_created = ($groupCreated -or [bool]$ownership.group_created)
        member_added = ($memberAdded -or [bool]$ownership.member_added)
        state_created = ($stateCreated -or [bool]$ownership.state_created)
        client_user = $ClientUser
    } | ConvertTo-Json | Set-Content -LiteralPath $ownershipPath -Encoding utf8
    Remove-Junction $oldLink
    Write-Receipt 'installed' 'Service Running and pipe hello/status succeeded.'
    Write-Host "RadeonTune $($package.Version) installed and healthy."
} catch {
    $failure = $_.Exception.Message
    $rollbackError = $null
    try {
        if ($switched -or $serviceChanged -or $firstServiceInstalled) { Stop-Tunerd }
        if ($previousRelease) {
            if ($switched) {
                Remove-Junction $current
                if (Test-Path -LiteralPath $oldLink) {
                    Move-Item -LiteralPath $oldLink -Destination $current
                } else {
                    New-Item -ItemType Junction -Path $current -Target $previousRelease | Out-Null
                }
            }
            if ($serviceChanged) { Invoke-ServiceHost $previousRelease 'update' }
            if ($serviceChanged -or $switched) {
                Start-Tunerd
                Test-PipeHealth $previousRelease
            }
        } else {
            if ($firstServiceInstalled -and (Get-Service -Name $serviceName -ErrorAction SilentlyContinue)) {
                Invoke-ServiceHost $newRelease 'remove'
            }
            if ($switched) { Remove-Junction $current }
            if (Test-Path -LiteralPath $ownershipPath) { Remove-Item -LiteralPath $ownershipPath -Force }
            if (Test-Path -LiteralPath $shortcutPath) { Remove-Item -LiteralPath $shortcutPath -Force }
        }
        if (-not $previousRelease -and $stateCreated) {
            Remove-Item -LiteralPath $statePath -Recurse -Force
        }
        if ($memberAdded) { Remove-LocalGroupMember -Group $groupName -Member $ClientUser }
        if ($groupCreated) { Remove-LocalGroup -Name $groupName }
        if ($newReleaseCreated -and (Test-Path -LiteralPath $newRelease)) {
            Remove-Item -LiteralPath $newRelease -Recurse -Force
        }
    } catch {
        $rollbackError = $_.Exception.Message
    }
    if (Test-Path -LiteralPath $root) {
        $detail = if ($rollbackError) { "$failure; rollback failed: $rollbackError" } else { "$failure; rollback completed" }
        Write-Receipt 'failed' $detail
    }
    throw "Install failed: $failure. Rollback: $(if ($rollbackError) { $rollbackError } else { 'completed' })"
} finally {
    if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
    Remove-Junction $next
}
