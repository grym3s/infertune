#requires -Version 7.0
<# Verify a source release before it can be staged by install-service.ps1.
   The manifest covers every installable file, with relative paths and SHA-256.
   A Windows release needs its own hash-locked requirements-windows.lock. #>
[CmdletBinding()]
param([Parameter(Mandatory = $true)][string]$PackageDir)

$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($PackageDir).TrimEnd([IO.Path]::DirectorySeparatorChar)
if (-not (Test-Path -LiteralPath $root -PathType Container)) {
    throw "Package directory does not exist: $PackageDir"
}
if ((Get-Item -LiteralPath $root -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw "Package directory is a reparse point: $root"
}
foreach ($item in Get-ChildItem -LiteralPath $root -Recurse -Force -Attributes ReparsePoint) {
    throw "Package reparse point is not allowed: $($item.FullName)"
}
$manifestPath = Join-Path $root 'build-manifest.json'
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    throw "Missing build-manifest.json in $root"
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ($manifest.version -notmatch '^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$') {
    throw 'Manifest version must be a safe semantic version.'
}
if ($null -eq $manifest.artifacts -or $manifest.artifacts.PSObject.Properties.Count -eq 0) {
    throw 'Manifest artifacts must list package files and SHA-256 hashes.'
}

$required = @(
    'client/__init__.py', 'daemon/__init__.py', 'daemon/windows_service.py',
    'shared/__init__.py', 'run.py', 'pyproject.toml', 'requirements-windows.lock'
)
$listed = @{}
foreach ($entry in $manifest.artifacts.PSObject.Properties) {
    $name = [string]$entry.Name
    $normalized = $name.Replace('\', '/')
    if ($normalized -ne $name -or $name -match '(^/|^[A-Za-z]:|//|(^|/)\.\.?(/|$)|[:*?"<>|])') {
        throw "Unsafe manifest path: $name"
    }
    $full = [IO.Path]::GetFullPath((Join-Path $root $name))
    if (-not $full.StartsWith($root + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Manifest path escapes package: $name"
    }
    if (-not (Test-Path -LiteralPath $full -PathType Leaf)) {
        throw "Manifest file is missing: $name"
    }
    $part = $full
    while ($part -ne $root) {
        if ((Get-Item -LiteralPath $part -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Package reparse point is not allowed: $name"
        }
        $part = Split-Path -Parent $part
    }
    $digest = if ($entry.Value -is [string]) { [string]$entry.Value } else { [string]$entry.Value.sha256 }
    $digest = $digest -replace '^sha256:', ''
    if ($digest -notmatch '^[0-9A-Fa-f]{64}$') { throw "Invalid SHA-256 for $name" }
    $actual = (Get-FileHash -LiteralPath $full -Algorithm SHA256).Hash
    if ($actual -ine $digest) { throw "SHA-256 mismatch for $name" }
    $listed[$name.ToLowerInvariant()] = $true
}
foreach ($name in $required) {
    if (-not $listed.ContainsKey($name)) { throw "Required package file is not in manifest: $name" }
}
foreach ($file in Get-ChildItem -LiteralPath $root -Recurse -File -Force) {
    $relative = [IO.Path]::GetRelativePath($root, $file.FullName).Replace('\', '/')
    if ($relative -ne 'build-manifest.json' -and -not $listed.ContainsKey($relative.ToLowerInvariant())) {
        throw "Unlisted package file: $relative"
    }
}
$lock = Get-Content -LiteralPath (Join-Path $root 'requirements-windows.lock') -Raw
foreach ($name in @('numpy', 'pyqtgraph', 'pyside6', 'pywin32', 'setuptools')) {
    if ($lock -notmatch "(?im)^$name==[^\s]+\s+--hash=sha256:[0-9a-f]{64}") {
        throw "requirements-windows.lock must hash-lock $name."
    }
}
foreach ($line in ($lock -split '\r?\n')) {
    $trimmed = $line.Trim()
    if ($trimmed -eq '' -or $trimmed.StartsWith('#')) { continue }
    if ($trimmed -notmatch '^[A-Za-z0-9_.-]+==[^\s]+\s+--hash=sha256:[0-9a-fA-F]{64}(?:\s+--hash=sha256:[0-9a-fA-F]{64})*$') {
        throw "Unpinned or unhashed Windows requirement: $trimmed"
    }
}

[pscustomobject]@{ Version = [string]$manifest.version; PackageDir = $root }
