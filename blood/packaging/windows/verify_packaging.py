"""Final verification gate for the Blood Windows packaging deliverables.

Runs on either backend: PowerShell gates execute where `pwsh` is reachable
(override with BLOOD_PWSH); the YAML gate runs wherever PyYAML is importable
(e.g. `uv run --with pyyaml python verify_packaging.py`). Missing tools are
reported as SKIPPED, never silently passed.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

PKG = Path("/home/brian/Projects/infertune/blood/packaging/windows")
WF = Path("/home/brian/Projects/infertune/.github/workflows/blood-windows.yml")
PWSH = os.environ.get("BLOOD_PWSH") or shutil.which("pwsh")
SCRIPTS = [
    "build_windows_blood.ps1",
    "install-blood-windows.ps1",
    "uninstall-blood-windows.ps1",
    "Test-InferTuneBloodPackage.ps1",
]

results = []

# Gate 1: PowerShell syntax parse via pwsh AST parser.
# pwsh -Command appends trailing arguments to the command text instead of
# binding them to the automatic argument array (that only happens with -File,
# which would execute the scripts). Each path is therefore embedded as a
# single-quoted literal in the parse command itself.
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
    results.append("YAML | SKIPPED (PyYAML not importable; run under a python that has it)")
else:
    try:
        d = yaml.safe_load(WF.read_text(encoding="utf-8"))
        j = d["jobs"]["blood-windows"]
        results.append(
            f"YAML | safe_load OK | runs-on={j['runs-on']} | steps={len(j['steps'])} "
            f"| names={'/'.join(str(s.get('name','')) for s in j['steps'])}"
        )
    except Exception as exc:
        results.append(f"YAML | FAIL {exc}")

# Gate 3: known bug patterns must be gone / fixed
build = (PKG / "build_windows_blood.ps1").read_text(encoding="utf-8")
test = (PKG / "Test-InferTuneBloodPackage.ps1").read_text(encoding="utf-8")
install = (PKG / "install-blood-windows.ps1").read_text(encoding="utf-8")

checks = {
    "bare-InvokeStep-line-gone": not re.search(r"^\s*InvokeStep\s*=\s*\$null\s*$", build, re.M),
    "build-foreach-piped-via-subexpr": "$(foreach" in build and "foreach ($f in $sums) {" not in build,
    "test-foreach-piped-via-subexpr": "$(foreach" in test and "foreach ($f in $files) {" not in test,
    "build-AutomaticVar-Args-renamed": "[string[]]$Args" not in build,
    "install-AutomaticVar-Args-renamed": "[string[]]$Args" not in install,
    "clang-major-check-parenthesized": "if (($clangVersion -notmatch" in build,
    "test-InvokeStep-param-bound": "InvokeStep = $null" not in test,
}
for name, ok in checks.items():
    results.append(f"BUGFIX | {name} | {'PASS' if ok else 'FAIL'}")

# Gate 4: exact exe/ico references across every deliverable
exes = {
    "infertuned-blood.exe": "daemon",
    "infertune-web-blood.exe": "web",
    "infertune-cli-blood.exe": "cli",
    "infertune-tui-blood.exe": "tui",
    "infertune-studio.exe": "launcher",
    "infertune-studio.ico": "icon",
}
all_src = {s: (PKG / s).read_text(encoding="utf-8") for s in SCRIPTS}
all_src["blood-windows.yml"] = WF.read_text(encoding="utf-8")
for s, src in all_src.items():
    found = sorted(e for e in exes if e in src)
    results.append(f"REFS | {s} | {', '.join(found) if found else '(none)'}")

print("\n".join(results))
print(f"TOTAL | {len(results)} checks | FAILS: {sum(1 for x in results if 'FAIL' in x)}")