param(
    [switch]$Mock,
    [switch]$Tui,
    [int]$Port,
    [string]$Pipe
)

$ErrorActionPreference = "Stop"

# Determine launch mode and default port
$Mode = "live"
if ($Mock) { $Mode = "mock" }
if ($Tui)  { $Mode = "tui" }

if (-not $PSBoundParameters.ContainsKey('Port')) {
    if ($Mode -eq "mock") { $Port = 7798 } else { $Port = 7797 }
}

# Resolve executable path relative to this script's directory
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ExeName = "infertune-web-blood.exe"
$ExePath = Join-Path $ScriptDir $ExeName

if (-not (Test-Path $ExePath)) {
    # Fallback to sibling target/ directory for dev builds
    $DevExePath = Join-Path (Split-Path -Parent $ScriptDir) "target\$ExeName"
    if (Test-Path $DevExePath) {
        $ExePath = $DevExePath
    } else {
        Write-Error "Missing required binary: $ExeName (checked $ExePath and $DevExePath)"
        exit 1
    }
}

# TUI Mode: direct console execution
if ($Mode -eq "tui") {
    $TuiExe = Join-Path $ScriptDir "infertune-tui-blood.exe"
    if (-not (Test-Path $TuiExe)) {
        $TuiExe = Join-Path (Split-Path -Parent $ScriptDir) "target\infertune-tui-blood.exe"
    }
    if (-not (Test-Path $TuiExe)) {
        Write-Error "Missing terminal UI binary: infertune-tui-blood.exe"
        exit 1
    }
    if ($Pipe) {
        & $TuiExe --pipe $Pipe
    } else {
        & $TuiExe
    }
    exit $LASTEXITCODE
}

# Web Server Lifecycle Management
$HealthUrl = "http://127.0.0.1:$Port/health"
$ServerProc = $null

try {
    # Check if server is already responding on health endpoint
    $Healthy = $false
    try {
        $Resp = Invoke-WebRequest -Uri $HealthUrl -TimeoutSec 1 -UseBasicParsing -ErrorAction Stop
        if ($Resp.StatusCode -eq 200) { $Healthy = $true }
    } catch {}

    if (-not $Healthy) {
        $ServerArgs = @("--port", "$Port", "--interval-ms", "500")
        if ($Mode -eq "mock") {
            $ServerArgs += "--mock"
        } elseif ($Pipe) {
            $ServerArgs += @("--pipe", $Pipe)
        }

        # Launch native web daemon hidden (no console window flash)
        $ServerProc = Start-Process -FilePath $ExePath `
            -ArgumentList $ServerArgs `
            -WindowStyle Hidden `
            -PassThru

        # Poll health endpoint up to 5 seconds (50 * 100ms)
        $Ready = $false
        for ($i = 0; $i -lt 50; $i++) {
            Start-Sleep -Milliseconds 100
            try {
                $Check = Invoke-WebRequest -Uri $HealthUrl -TimeoutSec 1 -UseBasicParsing -ErrorAction Stop
                if ($Check.StatusCode -eq 200) { $Ready = $true; break }
            } catch {}
        }

        if (-not $Ready) {
            throw "Server failed to become healthy at $HealthUrl within 5 seconds."
        }
    }

    # Configure isolated browser profile directory per mode
    $ProfileDir = Join-Path $env:LOCALAPPDATA "InferTuneStudio\profile-$Mode"
    if (-not (Test-Path $ProfileDir)) {
        New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null
    }

    $AppUrl = "http://127.0.0.1:$Port"
    $BrowserArgs = @(
        "--app=$AppUrl",
        "--window-size=1440,900",
        "--user-data-dir=$ProfileDir",
        "--no-first-run",
        "--no-default-browser-check"
    )

    # Locate native Microsoft Edge or Google Chrome executable
    $BrowserCmd = $null
    $EdgePaths = @(
        "${env:ProgramFiles}\Microsoft\Edge\Application\msedge.exe",
        "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
        "${env:LOCALAPPDATA}\Microsoft\Edge\Application\msedge.exe"
    )
    foreach ($p in $EdgePaths) {
        if (Test-Path $p) { $BrowserCmd = $p; break }
    }

    if (-not $BrowserCmd) {
        $ChromeCmd = "chrome.exe"
        if (Get-Command $ChromeCmd -ErrorAction SilentlyContinue) {
            $BrowserCmd = $ChromeCmd
        }
    }

    if ($BrowserCmd) {
        # Launch borderless native app window and wait for clean exit
        Start-Process -FilePath $BrowserCmd -ArgumentList $BrowserArgs -Wait
    } else {
        # Fallback to system default browser
        Start-Process $AppUrl
        if ($ServerProc) { Wait-Process -Id $ServerProc.Id -Timeout 30 -ErrorAction SilentlyContinue }
    }

} catch {
    Write-Error $_
    exit 1
} finally {
    # Clean shutdown of spawned server process when window closes
    if ($ServerProc -and -not $ServerProc.HasExited) {
        try {
            Stop-Process -Id $ServerProc.Id -Force -ErrorAction SilentlyContinue
            Wait-Process -Id $ServerProc.Id -Timeout 3 -ErrorAction SilentlyContinue
        } catch {}
    }
}