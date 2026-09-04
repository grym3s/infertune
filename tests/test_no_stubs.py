"""Guards against stubs, placeholders, and hardcoded telemetry sneaking into
daemon/, client/, or shared/.

Fails on:
  - function/method bodies that are only `pass` or `...`
  - the literal tokens TODO / FIXME anywhere in source
  - `NotImplementedError` outside daemon/drivers/base.py (the one place an
    abstract method is allowed to raise it)
  - string literals shaped like hardcoded telemetry readings (e.g. "42 \u00b0C")
    inside client/ui/**
"""

from __future__ import annotations

import ast
import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCAN_DIRS = ["daemon", "client", "shared"]
ALLOWED_NOT_IMPLEMENTED = REPO_ROOT / "daemon" / "drivers" / "base.py"

#: Matches a number immediately followed by a degree sign and C/F, e.g.
#: "42 °C", "72.5°C", "100 °F" — the shape of a hardcoded telemetry value
#: that should instead come from a live TelemetrySample.
HARDCODED_TEMP_RE = re.compile(r"-?\d+(\.\d+)?\s*\u00b0\s*[CF]")


def _iter_py_files():
    for d in SCAN_DIRS:
        base = REPO_ROOT / d
        if not base.exists():
            continue
        yield from base.rglob("*.py")


def _is_stub_body(body: list[ast.stmt]) -> bool:
    """True if a function body is only a docstring-less `pass` or `...`
    (a bare docstring alone is also considered a stub: there's no actual
    implementation)."""
    stmts = list(body)
    # Drop a leading docstring; if nothing but pass/Ellipsis remains, it's a stub.
    if stmts and isinstance(stmts[0], ast.Expr) and isinstance(stmts[0].value, ast.Constant) and isinstance(stmts[0].value.value, str):
        stmts = stmts[1:]
    if not stmts:
        return True
    if len(stmts) == 1:
        stmt = stmts[0]
        if isinstance(stmt, ast.Pass):
            return True
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
            return True
    return False


def _is_abstract(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        name = dec.id if isinstance(dec, ast.Name) else getattr(dec, "attr", None)
        if name == "abstractmethod":
            return True
    return False


def test_no_stub_function_bodies():
    offenders = []
    for path in _iter_py_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            offenders.append(f"{path}: SyntaxError: {exc}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if _is_abstract(node):
                    continue  # ABC methods are allowed to be bodiless
                if _is_stub_body(node.body):
                    offenders.append(f"{path}:{node.lineno}: {node.name}() has a stub body (pass/... only)")
    assert not offenders, "Stub function bodies found:\n" + "\n".join(offenders)


def test_no_todo_or_fixme_markers():
    offenders = []
    for path in _iter_py_files():
        if path == pathlib.Path(__file__):
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "TODO" in line or "FIXME" in line:
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert not offenders, "TODO/FIXME markers found:\n" + "\n".join(offenders)


def test_no_not_implemented_error_outside_base_driver():
    offenders = []
    for path in _iter_py_files():
        if path == ALLOWED_NOT_IMPLEMENTED:
            continue
        text = path.read_text(encoding="utf-8")
        if "NotImplementedError" in text:
            for lineno, line in enumerate(text.splitlines(), start=1):
                if "NotImplementedError" in line:
                    offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert not offenders, (
        "NotImplementedError found outside daemon/drivers/base.py:\n" + "\n".join(offenders)
    )


def test_no_hardcoded_telemetry_strings_in_ui():
    offenders = []
    ui_dir = REPO_ROOT / "client" / "ui"
    if not ui_dir.exists():
        return
    for path in ui_dir.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            offenders.append(f"{path}: SyntaxError: {exc}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if HARDCODED_TEMP_RE.search(node.value):
                    offenders.append(f"{path}:{node.lineno}: hardcoded-looking telemetry string {node.value!r}")
    assert not offenders, "Hardcoded telemetry-shaped strings found in client/ui:\n" + "\n".join(offenders)


def test_scan_dirs_exist_and_are_nonempty():
    # Sanity check that this test is actually scanning real deliverables and
    # not silently passing because the directories don't exist yet.
    for d in SCAN_DIRS:
        base = REPO_ROOT / d
        assert base.exists(), f"expected scan directory {base} to exist"
        assert any(base.rglob("*.py")), f"expected at least one .py file under {base}"
