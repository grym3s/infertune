#requires -Version 7.0
<# Test the InferTune Blood Windows release package layout.

   Validates the build_windows_blood.ps1 output before installation:
   - manifest.json parses and carries a semver version
   - all four executables, the launcher assets and SHA256SUMS.txt are present
   - every SHA256SUMS entry matches the file on disk
   - no stray files beyond the release contract
   Exits non-zero on the first failed gate; prints a PASS/FAIL line per check.
#>
[CmdletBinding()]
param(
    [string]$PackageDir = (Join-Path $PSScriptRoot '..\..\..\build'),
    [scriptblock]$InvokeStep = {
        param([string]$StepName, [scriptblock]$StepBody)
        & $StepBody
    }
)

$ErrorActionPreference = 'Stop'

$failures = 0

function Invoke-Step([string]$Name, [scriptblock]$Body) {
    Write-Host "==> $Name"
    if ($InvokeStep) { & $InvokeStep $Name $Body } else { & $Body }
    if ($LASTEXITCODE -ne 0) { throw "$Name failed with exit code $LASTEXITCODE" }
}

function Assert-Check([string]$Name, [bool]$Ok, [string]$Detail = '') {
    if ($Ok) { Write-Host "PASS | $Name" }
    else { Write-Host "FAIL | $Name $Detail"; $script:failures++ }
}

$manifestPath = Join-Path $PackageDir 'manifest.json'
$sumsPath = Join-Path $PackageDir 'SHA256SUMS.txt'
$exes = @('infertuned-blood.exe', 'infertune-web-blood.exe', 'infertune-cli-blood.exe', 'infertune-tui-blood.exe')
$launcherAssets = @('infertune-studio.exe', 'infertune-studio.ico', 'infertune-studio.rc', 'InferTuneStudio.ps1')

# --- Gate 1: manifest -----------------------------------------------------------
if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    $version = [string]$manifest.version
    Assert-Check 'manifest.json parses' $true
    Assert-Check 'manifest version is semver' ($version -match '^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$') "version=$version"
} else {
    Assert-Check 'manifest.json parses' $false "missing: $manifestPath"
    $version = ''
}

# --- Gate 2: required files -------------------------------------------------------
foreach ($exe in $exes) {
    Assert-Check "present: $exe" (Test-Path -LiteralPath (Join-Path $PackageDir $exe) -PathType Leaf)
}
foreach ($asset in $launcherAssets) {
    Assert-Check "present: $asset" (Test-Path -LiteralPath (Join-Path $PackageDir $asset) -PathType Leaf)
}

# --- Gate 3: SHA256SUMS integrity -------------------------------------------------
if (Test-Path -LiteralPath $sumsPath -PathType Leaf) {
    $checked = 0
    foreach ($line in (Get-Content -LiteralPath $sumsPath)) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $parts = $line -split '\s+', 2
        if ($parts.Count -ne 2) { Assert-Check "sums line malformed" $false $line; continue }
        $name = $parts[1].TrimStart('*')
        $file = Join-Path $PackageDir $name
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            Assert-Check "sums entry resolves: $name" $false
            continue
        }
        $actual = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant()
        Assert-Check "sha256 matches: $name" ($actual -eq $parts[0].ToLowerInvariant()) "expected=$parts[0] actual=$actual"
        $checked++
    }
    Assert-Check 'SHA256SUMS covers payload' ($checked -ge $exes.Count) "checked=$checked"
} else {
    Assert-Check 'SHA256SUMS.txt present' $false "missing: $sumsPath"
}

# --- Gate 4: no stray files ---------------------------------------------------------
$allowed = @($exes) + @($launcherAssets) + @('manifest.json', 'SHA256SUMS.txt', 'webdist.zip')
$allowedLower = $allowed | ForEach-Object { $_.ToLowerInvariant() }
$strays = $(foreach ($file in (Get-ChildItem -LiteralPath $PackageDir -File)) {
    if ($allowedLower -notcontains $file.Name.ToLowerInvariant()) { $file.Name }
})
Assert-Check 'no stray files' (@($strays).Count -eq 0) ($strays -join ', ')

Write-Host ""
if ($failures -gt 0) {
    Write-Host "RESULT: FAIL ($failures failed checks)"
    exit 1
}
Write-Host "RESULT: PASS (InferTune Blood package $version)"