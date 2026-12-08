"""GH1-WINBOOT: every text read or write in the daemon names its encoding.

Without `encoding=`, Python uses the locale's code page. On Windows that is
cp1252, and the daemon failed to boot on the first UTF-8 byte it read
(WorkflowsRegistry.reload) unless PYTHONUTF8=1 was set. On macOS and Linux
the default is already UTF-8, so `encoding="utf-8"` changes nothing there.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _unencoded_calls(src: str):
    """(line, call) for read_text/write_text/open-in-text-mode without encoding."""
    out = []
    for n in ast.walk(ast.parse(src)):
        if not isinstance(n, ast.Call):
            continue
        if any(k.arg == "encoding" or k.arg is None for k in n.keywords):
            continue
        f = n.func
        if isinstance(f, ast.Attribute) and f.attr in ("read_text", "write_text"):
            out.append((n.lineno, f.attr))
        elif isinstance(f, ast.Name) and f.id == "open":
            mode = (
                n.args[1]
                if len(n.args) > 1
                else next((k.value for k in n.keywords if k.arg == "mode"), None)
            )
            if (
                isinstance(mode, ast.Constant)
                and isinstance(mode.value, str)
                and "b" in mode.value
            ):
                continue
            if mode is not None and not isinstance(mode, ast.Constant):
                continue
            if len(n.args) > 3:
                continue
            out.append((n.lineno, "open"))
    return out


def test_no_text_io_without_encoding():
    bad = []
    for p in sorted(ROOT.rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", "dist/", ".venv/")):
            continue
        for line, call in _unencoded_calls(p.read_text(encoding="utf-8")):
            bad.append(f"{rel}:{line} {call}()")
    assert not bad, "text I/O without encoding= (breaks Windows):\n" + "\n".join(bad)


def test_the_check_catches_each_form():
    # Negative control: each unsafe form is reported, each safe one is not.
    src = (
        "p.read_text()\n"
        "p.write_text(s)\n"
        "open(f)\n"
        "open(f, 'w')\n"
        "p.read_text(encoding='utf-8')\n"
        "open(f, 'rb')\n"
        "open(f, 'w', encoding='utf-8')\n"
    )
    assert [c for _, c in _unencoded_calls(src)] == [
        "read_text",
        "write_text",
        "open",
        "open",
    ]
