#requires -Version 7.0
<# Install InferTune Blood on Windows (beta lane). Run from an elevated PowerShell 7+ session.

   - Expects the release layout produced by build_windows_blood.ps1 (manifest.json +
     infertuned-blood.exe, infertune-web-blood.exe, infertune-cli-blood.exe,
     infertune-tui-blood.exe)
   - Registers tunerd as a service via the Blood SCM bridge
     (infertuned-blood.exe service install --startup <Automatic|Manual>)
   - Creates the "RadeonTune Users" local group when missing and records its SID in
     %ProgramData%\tunerd\client-scopes.json (manage-sids scope)
   - Adds bin to the machine-scope PATH only when missing
   - Writes install-receipt.json + install-ownership.json so uninstall rolls back
     exactly what this installer created
   - Idempotent: re-running refreshes bin files without duplicating PATH entries or
     re-creating the group
#>
[CmdletBinding()]
param(
    [string]$PackageDir = (Join-Path $PSScriptRoot '..\..\..\build'),
    [string]$InstallDir = (Join-Path $env:ProgramFiles 'RadeonTune'),
    [string]$StateDir = (Join-Path $env:ProgramData 'tunerd'),
    [ValidateSet('Automatic', 'Manual')]
    [string]$StartupType = 'Automatic',
    [string[]]$ClientSids = @(),
    [scriptblock]$InvokeStep = $null
)

$ErrorActionPreference = 'Stop'

$binDir = Join-Path $InstallDir 'bin'
$receiptPath = Join-Path $InstallDir 'install-receipt.json'
$ownershipPath = Join-Path $InstallDir 'install-ownership.json'
$groupName = 'RadeonTune Users'
$exes = @('infertuned-blood.exe', 'infertune-web-blood.exe', 'infertune-cli-blood.exe', 'infertune-tui-blood.exe')

function Invoke-Step([string]$Name, [scriptblock]$Body) {
    Write-Host "==> $Name"
    if ($InvokeStep) { & $InvokeStep $Name $Body } else { & $Body }
    if ($LASTEXITCODE -ne 0) { throw "$Name failed with exit code $LASTEXITCODE" }
}

function Resolve-PrincipalSid([string]$Name) {
    # Accepts an explicit SID or a local/NT account name; returns a SID string.
    if ($Name -match '^S-\d-\d+(-\d+)+$') { return $Name }
    try {
        return ([Security.Principal.NTAccount]$Name).Translate([Security.Principal.SecurityIdentifier]).Value
    } catch {
        throw "Cannot resolve principal '$Name' to a SID; pass the SID directly."
    }
}

# --- Preflight ---------------------------------------------------------------
if ($env:OS -ne 'Windows_NT') { throw 'This installer runs on Windows.' }
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'InferTune Blood installation requires an elevated Administrator PowerShell session.'
}
$manifestPath = Join-Path $PackageDir 'manifest.json'
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    throw "Package manifest not found: $manifestPath (run build_windows_blood.ps1 first)"
}
foreach ($exe in $exes) {
    if (-not (Test-Path -LiteralPath (Join-Path $PackageDir $exe) -PathType Leaf)) {
        throw "Missing package file: $(Join-Path $PackageDir $exe)"
    }
}
$version = (Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json).version

# --- Layout + payload ----------------------------------------------------------
New-Item -ItemType Directory -Path $binDir -Force | Out-Null
New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
foreach ($exe in $exes) {
    Copy-Item -LiteralPath (Join-Path $PackageDir $exe) -Destination (Join-Path $binDir $exe) -Force
}
Copy-Item -LiteralPath $manifestPath -Destination $binDir -Force

# --- Client group + manage-sids scope ------------------------------------------
$groupCreated = $false
if (-not (Get-LocalGroup -Name $groupName -ErrorAction SilentlyContinue)) {
    New-LocalGroup -Name $groupName -Description 'Non-admin SIDs granted Blood manage-sids scope' | Out-Null
    $groupCreated = $true
}
$groupSid = (Get-LocalGroup -Name $groupName).SID.Value

$scopePath = Join-Path $StateDir 'client-scopes.json'
$scope = if (Test-Path -LiteralPath $scopePath -PathType Leaf) {
    Get-Content -LiteralPath $scopePath -Raw | ConvertFrom-Json
} else {
    [pscustomobject]@{ manage_sids = @() }
}
$desired = @(@($scope.manage_sids) + @($groupSid) + @($ClientSids | ForEach-Object { Resolve-PrincipalSid $_ }) |
    Where-Object { $_ } | Select-Object -Unique)
$scope.manage_sids = $desired
$scope | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $scopePath -Encoding utf8

# --- Machine PATH (only when missing) -------------------------------------------
$machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
$pathAdded = -not ($machinePath -split ';' | Where-Object { $_.TrimEnd('\') -eq $binDir.TrimEnd('\') })
if ($pathAdded) {
    [Environment]::SetEnvironmentVariable('Path', "$machinePath;$binDir", 'Machine')
    Write-Host "Added $binDir to machine PATH (takes effect at next logon)"
}

# --- Service registration via the Blood SCM bridge ------------------------------
$daemonExe = Join-Path $binDir 'infertuned-blood.exe'
Invoke-Step "Register tunerd service ($StartupType)" {
    & $daemonExe service install --startup $StartupType
}

# --- Ownership + receipt ---------------------------------------------------------
[pscustomobject]@{
    version       = $version
    install_dir   = $InstallDir
    state_dir     = $StateDir
    group_name    = $groupName
    group_created = $groupCreated
    path_added    = $pathAdded
    service_installed = $true
} | ConvertTo-Json | Set-Content -LiteralPath $ownershipPath -Encoding utf8

[pscustomobject]@{
    action    = 'install'
    version   = $version
    at_utc    = [DateTime]::UtcNow.ToString('o')
    files     = @($exes) + @('manifest.json')
} | ConvertTo-Json | Set-Content -LiteralPath $receiptPath -Encoding utf8

Write-Host "InferTune Blood $version installed; tunerd registered ($StartupType)."