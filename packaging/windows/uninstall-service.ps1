#requires -Version 7.0
<# Remove only the RadeonTune-owned service, release tree, shortcut and state.
   KeepData preserves %ProgramData%\tunerd. Running twice is a no-op. #>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:ProgramFiles 'RadeonTune'),
    [switch]$KeepData
)

$ErrorActionPreference = 'Stop'
$serviceName = 'tunerd'
$groupName = 'RadeonTune Users'
$root = [IO.Path]::GetFullPath($InstallDir).TrimEnd([IO.Path]::DirectorySeparatorChar)
$current = Join-Path $root 'current'
$ownershipPath = Join-Path $root 'install-ownership.json'
$shortcutPath = Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\RadeonTune.lnk'
$statePath = Join-Path $env:ProgramData 'tunerd'

if ($env:OS -ne 'Windows_NT') { throw 'Windows uninstallation requires Windows.' }
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run from elevated Administrator PowerShell.'
}
$programFiles = [IO.Path]::GetFullPath($env:ProgramFiles).TrimEnd([IO.Path]::DirectorySeparatorChar)
if ($root -eq $programFiles -or [IO.Path]::GetPathRoot($root) -eq $root) {
    throw "InstallDir is too broad: $root"
}
if (-not (Test-Path -LiteralPath $root)) {
    if (Get-Service -Name $serviceName -ErrorAction SilentlyContinue) {
        throw 'tunerd service exists without an owned RadeonTune install; refusing removal.'
    }
    Write-Host 'RadeonTune is already absent.'
    return
}
$rootItem = Get-Item -LiteralPath $root -Force
if ($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Refusing reparse-point InstallDir: $root" }
if (-not (Test-Path -LiteralPath $ownershipPath -PathType Leaf)) {
    throw "Refusing unowned install directory: $root"
}
$ownership = Get-Content -LiteralPath $ownershipPath -Raw | ConvertFrom-Json
$service = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
if ($service -and -not (Test-Path -LiteralPath $current)) {
    throw 'tunerd service exists but current junction is missing; manual repair is required.'
}
if (Test-Path -LiteralPath $current) {
    $link = Get-Item -LiteralPath $current -Force
    if (-not ($link.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Refusing non-junction current path: $current"
    }
    $release = [IO.Path]::GetFullPath([string]@($link.Target)[0])
    $releases = Join-Path $root 'releases'
    if (-not $release.StartsWith($releases + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Current junction leaves owned releases: $release"
    }
}
foreach ($item in Get-ChildItem -LiteralPath $root -Recurse -Force -Attributes ReparsePoint) {
    if ($item.FullName -ne $current) { throw "Unexpected reparse point in install tree: $($item.FullName)" }
}

if ($service) {
    if ($service.Status -ne 'Stopped') {
        Stop-Service -Name $serviceName -Force
        (Get-Service -Name $serviceName).WaitForStatus('Stopped', [TimeSpan]::FromSeconds(30))
    }
    $python = Join-Path $release 'venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Missing owned service host: $python" }
    & $python -m daemon.windows_service remove
    if ($LASTEXITCODE -ne 0) { throw "Service host removal exited with code $LASTEXITCODE" }
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    while ((Get-Service -Name $serviceName -ErrorAction SilentlyContinue) -and [DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Milliseconds 250
    }
    if (Get-Service -Name $serviceName -ErrorAction SilentlyContinue) {
        throw 'SCM still reports tunerd; install files were preserved.'
    }
}

if (-not $KeepData -and $ownership.state_created -and (Test-Path -LiteralPath $statePath)) {
    Remove-Item -LiteralPath $statePath -Recurse -Force
}
if ($ownership.member_added -and $ownership.client_user) {
    $members = @(Get-LocalGroupMember -Group $groupName -ErrorAction SilentlyContinue)
    if (@($members | Where-Object { $_.Name -eq $ownership.client_user }).Count) {
        Remove-LocalGroupMember -Group $groupName -Member $ownership.client_user
    }
}
if ($ownership.group_created -and (Get-LocalGroup -Name $groupName -ErrorAction SilentlyContinue)) {
    $members = @(Get-LocalGroupMember -Group $groupName -ErrorAction SilentlyContinue)
    if ($members.Count -eq 0) { Remove-LocalGroup -Name $groupName }
}
if (Test-Path -LiteralPath $shortcutPath) { Remove-Item -LiteralPath $shortcutPath -Force }
if (Test-Path -LiteralPath $current) { [IO.Directory]::Delete($current) }
if (Test-Path -LiteralPath $root) { Remove-Item -LiteralPath $root -Recurse -Force }
Write-Host "RadeonTune removed. State preserved: $([bool]$KeepData)"
