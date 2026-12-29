#requires -Version 7.0
<# Build the InferTune Studio Blood Windows x64 executables, ZIP, and single-file Setup .exe.

   Steps: toolchain verify -> embed web assets -> `blood test --all-reaching`
   -> release-build the four Blood `.exe` binaries -> compile `infertune-studio.exe`
   -> manifest.json + SHA256SUMS.txt + ZIP -> Inno Setup `InferTuneStudio-Setup-x64.exe`. #>
[CmdletBinding()]
param(
    [string]$Version = '0.0.23',
    [string]$WorkspaceDir = (Join-Path $PSScriptRoot '..\..\..'),
    [string]$OutDir = (Join-Path $PSScriptRoot '..\..\..\target'),
    [string]$PythonExe = 'python'
)

$ErrorActionPreference = 'Stop'
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..')).Path
$BloodDir = Join-Path $RepoRoot 'blood'
$PackagingDir = Join-Path $BloodDir 'packaging\windows'
$RequiredBloodVersion = '0.0.23'

function Invoke-Step([string]$Name, [scriptblock]$Body) {
    Write-Host "==> $Name"
    & $Body
    if ($LASTEXITCODE -ne 0) { throw "$Name failed with exit code $LASTEXITCODE" }
}

function Import-VsDevShell {
    if ($env:INCLUDE) { return }
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (-not (Test-Path -LiteralPath $vswhere -PathType Leaf)) {
        throw 'MSVC not found (vswhere missing). Install Visual Studio Build Tools with the C++ workload.'
    }
    $vsPath = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if (-not $vsPath) { throw 'No Visual Studio installation with the C++ toolset was found.' }
    $devShell = Join-Path $vsPath 'Common7\Tools\Launch-VsDevShell.ps1'
    if (-not (Test-Path -LiteralPath $devShell -PathType Leaf)) { throw "Missing dev shell: $devShell" }
    Write-Host "Importing VS dev shell: $vsPath"
    & $devShell -Arch amd64 -HostArch amd64 -SkipAutomaticLocation | Out-Null
}

function Get-ToolVersion([string]$Exe, [string[]]$ToolArgs) {
    $tool = Get-Command $Exe -ErrorAction SilentlyContinue
    if (-not $tool) { return $null }
    return ((& $tool @ToolArgs 2>&1 | Select-Object -First 1).ToString()).Trim()
}

# --- Step 0: toolchain verification -----------------------------------------
Write-Host '==> Verifying toolchain'
if ($env:OS -ne 'Windows_NT') { throw 'This script builds the Windows release and must run on Windows.' }

$bloodCmd = Get-Command blood -ErrorAction SilentlyContinue
if (-not $bloodCmd) { throw "blood not found on PATH. Install Blood v$RequiredBloodVersion." }
$bloodVersion = Get-ToolVersion 'blood' @('--version')
if (-not $bloodVersion -or $bloodVersion -notmatch [regex]::Escape($RequiredBloodVersion)) {
    throw "Expected Blood v$RequiredBloodVersion, got: $bloodVersion"
}
Write-Host "  blood:   $bloodVersion"

$clangVersion = Get-ToolVersion 'clang' @('--version')
if (-not $clangVersion) { throw 'clang not found on PATH. Install LLVM 16+ (Clang 16+).' }
if (($clangVersion -notmatch '(\d+)\.') -or ([int]$Matches[1] -lt 16)) {
    throw "Clang 16+ required, got: $clangVersion"
}
Write-Host "  clang:   $clangVersion"

if (-not (Get-Command lld-link -ErrorAction SilentlyContinue) -and -not (Get-Command link -ErrorAction SilentlyContinue)) {
    throw 'Neither lld-link nor link found. Install LLVM (lld) or MSVC Build Tools.'
}
Import-VsDevShell
if (-not (Get-Command rc -ErrorAction SilentlyContinue)) {
    throw 'rc.exe (Windows SDK resource compiler) not found even after dev shell import.'
}
if (-not $env:INCLUDE -or -not $env:LIB) { throw 'Windows SDK INCLUDE/LIB environment is not set.' }
$sdkFound = $false
foreach ($dir in ($env:INCLUDE -split ';' | Where-Object { $_ -match 'Windows Kits.*um' })) {
    if (Test-Path -LiteralPath (Join-Path $dir 'windows.h')) { $sdkFound = $true; break }
}
if (-not $sdkFound) { throw 'Windows SDK windows.h not found on the INCLUDE path.' }
Write-Host "  Windows SDK: OK"

& $PythonExe --version *> $null
if ($LASTEXITCODE -ne 0) { throw "Python launcher not found: $PythonExe" }

# --- Step 1: embed web assets -----------------------------------------------
Invoke-Step 'Embed web assets' {
    & $PythonExe (Join-Path $BloodDir 'tools\embed_web_assets.py')
}

# --- Step 2: blood pkg fetch + blood test --all-reaching ----------------------
Push-Location $BloodDir
try {
    Invoke-Step 'blood pkg fetch' { & blood pkg fetch }
    Invoke-Step 'blood test --all-reaching' { & blood test --all-reaching }
} finally { Pop-Location }

# --- Step 3: release layout ---------------------------------------------------
if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Path $OutDir -Force | Out-Null }
$OutDir = (Resolve-Path $OutDir).Path
$releaseName = "infertune-studio-$Version-windows-x64"
$releaseDir = Join-Path $OutDir $releaseName
if (Test-Path -LiteralPath $releaseDir) { Remove-Item -LiteralPath $releaseDir -Recurse -Force }
New-Item -ItemType Directory -Path $releaseDir -Force | Out-Null

# --- Step 4: build the four Blood release executables -------------------------
$targets = @(
    @{ Package = 'infertuned.main';     Exe = 'infertuned-blood.exe' },
    @{ Package = 'infertune_web.main';  Exe = 'infertune-web-blood.exe' },
    @{ Package = 'infertune_cli.main';  Exe = 'infertune-cli-blood.exe' },
    @{ Package = 'infertune_tui.main';  Exe = 'infertune-tui-blood.exe' }
)
Push-Location $BloodDir
try {
    foreach ($t in $targets) {
        Invoke-Step "blood build --release $($t.Package)" {
            & blood build --release $t.Package -o (Join-Path $releaseDir $t.Exe)
        }
    }
} finally { Pop-Location }

# --- Step 5: compile the InferTune Studio GUI launcher (.exe) -----------------
$studioObj = Join-Path $releaseDir 'infertune-studio-win.obj'
$studioRes = Join-Path $releaseDir 'infertune-studio.res'
Invoke-Step 'Compile infertune-studio-win.c' {
    & clang-cl /nologo /O2 /W3 /DNDEBUG /DUNICODE /D_UNICODE /c `
        (Join-Path $PackagingDir 'infertune-studio-win.c') /Fo$studioObj
}
Invoke-Step 'Compile infertune-studio.rc' {
    & rc /nologo /fo $studioRes (Join-Path $PackagingDir 'infertune-studio.rc')
}
$studioLinker = if (Get-Command lld-link -ErrorAction SilentlyContinue) { 'lld-link' } else { 'link' }
Invoke-Step "Link infertune-studio.exe ($studioLinker)" {
    & $studioLinker /nologo /SUBSYSTEM:WINDOWS /ENTRY:wWinMainCRTStartup `
        /OUT:(Join-Path $releaseDir 'infertune-studio.exe') `
        $studioObj $studioRes ws2_32.lib user32.lib shell32.lib advapi32.lib
}
Remove-Item -LiteralPath $studioObj, $studioRes -Force

# --- Step 6: copy launcher & installer assets ---------------------------------
foreach ($asset in @('infertune-studio.ico', 'infertune-studio.rc', 'InferTuneStudio.ps1', 'install-blood-windows.ps1', 'uninstall-blood-windows.ps1')) {
    Copy-Item -LiteralPath (Join-Path $PackagingDir $asset) -Destination $releaseDir -Force
}

# --- Step 7: manifest.json ----------------------------------------------------
$files = Get-ChildItem -LiteralPath $releaseDir -File | Sort-Object Name
$entries = $(foreach ($f in $files) {
    [pscustomobject]@{
        name   = $f.Name
        bytes  = $f.Length
        sha256 = (Get-FileHash -LiteralPath $f.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    }
})
$gitCommit = ''
if (Get-Command git -ErrorAction SilentlyContinue) {
    $gitCommit = (& git -C $RepoRoot rev-parse HEAD 2>$null)
    if ($LASTEXITCODE -ne 0) { $gitCommit = '' }
}
$manifest = [pscustomobject]@{
    version          = $Version
    edition          = 'blood-windows-beta'
    built_at_utc     = [DateTime]::UtcNow.ToString('o')
    git_commit       = $gitCommit
    toolchain        = [pscustomobject]@{ blood = $bloodVersion; clang = $clangVersion }
    files            = @($entries)
}
$manifest | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $releaseDir 'manifest.json') -Encoding utf8

# --- Step 8: SHA256SUMS.txt ---------------------------------------------------
$sums = Get-ChildItem -LiteralPath $releaseDir -File | Where-Object Name -ne 'SHA256SUMS.txt' | Sort-Object Name
$sumLines = $(foreach ($entry in $sums) {
    $digest = (Get-FileHash -LiteralPath $entry.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    "$digest  $($entry.Name)"
})
$sumLines | Set-Content -LiteralPath (Join-Path $releaseDir 'SHA256SUMS.txt') -Encoding utf8

# --- Step 9: portable zip -----------------------------------------------------
$zipPath = Join-Path $OutDir "$releaseName.zip"
if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
Compress-Archive -Path $releaseDir -DestinationPath $zipPath

# --- Step 10: single-file Inno Setup Windows installer (.exe) -----------------
$iscc = Get-Command iscc -ErrorAction SilentlyContinue
if (-not $iscc) {
    $defaultIscc = 'C:\Program Files (x86)\Inno Setup 6\ISCC.exe'
    if (Test-Path -LiteralPath $defaultIscc -PathType Leaf) { $iscc = $defaultIscc }
}
if ($iscc) {
    $isccExe = if ($iscc -is [string]) { $iscc } else { $iscc.Source }
    Invoke-Step 'Build InferTuneStudio-Setup-x64.exe (Inno Setup 6)' {
        & $isccExe "/DAppVersion=$Version" "/DSourceDir=$releaseDir" "/DOutputDir=$OutDir" `
            (Join-Path $PackagingDir 'InferTuneStudio.iss')
    }
    $setupExe = Join-Path $OutDir 'InferTuneStudio-Setup-x64.exe'
    $setupHash = (Get-FileHash -LiteralPath $setupExe -Algorithm SHA256).Hash.ToLowerInvariant()
    "$setupHash  InferTuneStudio-Setup-x64.exe" | Set-Content -LiteralPath (Join-Path $OutDir 'InferTuneStudio-Setup-x64.exe.sha256') -Encoding utf8
    Write-Host "==> Installer: $setupExe ($setupHash)"
} else {
    Write-Warning 'ISCC.exe (Inno Setup 6) not found — skipped InferTuneStudio-Setup-x64.exe (portable .exe folder + ZIP still built).'
}

Write-Host "==> Release: $releaseDir"
Write-Host "==> Archive: $zipPath"
Write-Output $releaseDir
