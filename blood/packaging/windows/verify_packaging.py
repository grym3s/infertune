"""Final verification gate for the Blood Windows packaging deliverables.

Cross-platform: resolves paths relative to this script so it runs cleanly on
both Linux dev hosts and GitHub Actions `windows-latest` runners.
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

PKG = Path(__file__).resolve().parent
WF = PKG.parents[2] / ".github" / "workflows" / "blood-windows.yml"
PWSH = os.environ.get("BLOOD_PWSH") or shutil.which("pwsh")
SCRIPTS = [
    "build_windows_blood.ps1",
    "install-blood-windows.ps1",
    "uninstall-blood-windows.ps1",
    "Test-InferTuneBloodPackage.ps1",
    "InferTuneStudio.ps1",
]

results = []

# Gate 1: PowerShell AST syntax parse when pwsh is available
if PWSH:
    for _s in SCRIPTS:
        _lit = "'" + str(PKG / _s).replace("'", "''") + "'"
        _parse_ps = (
            "$t=$null; $e=$null; "
            "[System.Management.Automation.Language.Parser]::ParseFile("
            + _lit + ",[ref]$t,[ref]$e) | Out-Null; "
            'if ($e.Count -gt 0) { $e | ForEach-Object { Write-Output ("FAIL L" '
            '+ $_.Extent.StartLineNumber + ": " + $_.Message) } } else { Write-Output "OK" }'
        )
        r = subprocess.run(
            [PWSH, "-NoProfile", "-Command", _parse_ps],
            capture_output=True, text=True, timeout=120,
        )
        _out = (r.stdout or "").strip()
        if "FAIL" in _out or not _out:
            results.append(f"PS-PARSE | FAIL {_s} {_out[:200]} {r.stderr[:120]}")
        else:
            results.append(f"PS-PARSE | OK {_s}")
else:
    results.append("PS-PARSE | SKIPPED (pwsh not found; set BLOOD_PWSH to enable)")

# Gate 2: workflow YAML safe_load + structure
if yaml is None:
    results.append("YAML | SKIPPED (PyYAML not importable)")
else:
    try:
        d = yaml.safe_load(WF.read_text(encoding="utf-8"))
        j = d["jobs"]["blood-windows"]
        results.append(
            f"YAML | safe_load OK | runs-on={j['runs-on']} | steps={len(j['steps'])}"
        )
    except Exception as exc:
        results.append(f"YAML | FAIL {exc}")

# Gate 3: Inno Setup .iss + known PowerShell bug patterns
build = (PKG / "build_windows_blood.ps1").read_text(encoding="utf-8")
test = (PKG / "Test-InferTuneBloodPackage.ps1").read_text(encoding="utf-8")
install = (PKG / "install-blood-windows.ps1").read_text(encoding="utf-8")
iss = (PKG / "InferTuneStudio.iss").read_text(encoding="utf-8")

checks = {
    "build-uses-release": "blood build --release" in build,
    "build-runs-in-blood-dir": "Push-Location $BloodDir" in build,
    "build-invokes-inno-setup": "InferTuneStudio.iss" in build and "InferTuneStudio-Setup-x64.exe" in build,
    "build-foreach-piped-via-subexpr": "$(foreach" in build,
    "test-foreach-piped-via-subexpr": "$(foreach" in test,
    "test-checks-pe-mz": "0x4D" in test and "0x5A" in test,
    "build-AutomaticVar-Args-renamed": "[string[]]$Args" not in build,
    "install-AutomaticVar-Args-renamed": "[string[]]$Args" not in install,
    "iss-outputs-setup-exe": "OutputBaseFilename=InferTuneStudio-Setup-x64" in iss,
    "iss-bundles-all-5-exes": all(
        e in iss for e in (
            "infertune-studio.exe",
            "infertune-web-blood.exe",
            "infertuned-blood.exe",
            "infertune-cli-blood.exe",
            "infertune-tui-blood.exe",
        )
    ),
}
for name, ok in checks.items():
    results.append(f"BUGFIX | {name} | {'PASS' if ok else 'FAIL'}")

print("\n".join(results))
fails = sum(1 for x in results if "FAIL" in x)
print(f"TOTAL | {len(results)} checks | FAILS: {fails}")
if fails > 0:
    sys.exit(1)
