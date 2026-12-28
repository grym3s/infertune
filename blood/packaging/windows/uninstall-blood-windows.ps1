#requires -Version 7.0
<# Uninstall InferTune Blood from Windows. Run from an elevated PowerShell 7+ session.

   - Removes the tunerd service via the Blood SCM bridge
   - Removes bin, launcher assets and install records from the install directory
   - Removes the machine PATH entry the installer added (only when it was the
     installer that added it, per install-ownership.json)
   - Removes the "RadeonTune Users" group only when this install created it and
     it has no remaining members
   - Default removes %ProgramData%\tunerd state; -KeepData preserves it
   - Idempotent: running against an already-absent install is a no-op with a
     clear message
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:ProgramFiles 'RadeonTune'),
    [string]$StateDir = (Join-Path $env:ProgramData 'tunerd'),
    [switch]$KeepData,
    [scriptblock]$InvokeStep = $null
)

$ErrorActionPreference = 'Stop'

$binDir = Join-Path $InstallDir 'bin'
$receiptPath = Join-Path $InstallDir 'install-receipt.json'
$ownershipPath = Join-Path $InstallDir 'install-ownership.json'
$groupName = 'RadeonTune Users'

function Invoke-Step([string]$Name, [scriptblock]$Body) {
    Write-Host "==> $Name"
    if ($InvokeStep) { & $InvokeStep $Name $Body } else { & $Body }
    if ($LASTEXITCODE -ne 0) { throw "$Name failed with exit code $LASTEXITCODE" }
}

if ($env:OS -ne 'Windows_NT') { throw 'This uninstaller runs on Windows.' }
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'InferTune Blood uninstallation requires an elevated Administrator PowerShell session.'
}

if (-not (Test-Path -LiteralPath $InstallDir -PathType Container)) {
    Write-Host "InferTune Blood is not installed at $InstallDir; nothing to remove."
    return
}

$ownership = $null
if (Test-Path -LiteralPath $ownershipPath -PathType Leaf) {
    $ownership = Get-Content -LiteralPath $ownershipPath -Raw | ConvertFrom-Json
}

# --- Service removal -------------------------------------------------------------
$daemonExe = Join-Path $binDir 'infertuned-blood.exe'
if (Test-Path -LiteralPath $daemonExe -PathType Leaf) {
    Invoke-Step 'Remove tunerd service' {
        & $daemonExe service uninstall
    }
}

# --- Machine PATH rollback (only if installer added it) ---------------------------
if ($ownership -and $ownership.path_added) {
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $kept = $machinePath -split ';' | Where-Object { $_.TrimEnd('\') -ne $binDir.TrimEnd('\') }
    [Environment]::SetEnvironmentVariable('Path', ($kept -join ';'), 'Machine')
    Write-Host 'Removed the installer-added machine PATH entry.'
}

# --- Client group rollback (only if installer created it and it is empty) ---------
if ($ownership -and $ownership.group_created) {
    $group = Get-LocalGroup -Name $groupName -ErrorAction SilentlyContinue
    if ($group) {
        $members = @(Get-LocalGroupMember -Group $groupName -ErrorAction SilentlyContinue)
        if ($members.Count -eq 0) {
            Remove-LocalGroup -Name $groupName
            Write-Host "Removed local group '$groupName'."
        } else {
            Write-Warning "Local group '$groupName' still has members; left in place."
        }
    }
}

# --- Files + state ---------------------------------------------------------------
$rootItems = Get-ChildItem -LiteralPath $InstallDir -Force | Where-Object Name -notin @('bin')
Remove-Item -LiteralPath $binDir -Recurse -Force -ErrorAction SilentlyContinue
foreach ($item in $rootItems) {
    Remove-Item -LiteralPath $item.FullName -Recurse -Force
}
if ((@(Get-ChildItem -LiteralPath $InstallDir -Force -ErrorAction SilentlyContinue)).Count -eq 0) {
    Remove-Item -LiteralPath $InstallDir -Force
}

if (-not $KeepData -and (Test-Path -LiteralPath $StateDir -PathType Container)) {
    Remove-Item -LiteralPath $StateDir -Recurse -Force
    Write-Host "Removed state directory $StateDir."
} elseif ($KeepData) {
    Write-Host "State preserved at $StateDir (-KeepData)."
}

[pscustomobject]@{
    action    = 'uninstall'
    at_utc    = [DateTime]::UtcNow.ToString('o')
    kept_data = [bool]$KeepData
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $env:ProgramData 'tunerd-uninstall-receipt.json') -Encoding utf8

Write-Host 'InferTune Blood uninstalled.'