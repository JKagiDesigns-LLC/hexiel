"""grep returns project-relative paths, caps long lines and the total, and summarises the rest per file."""

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel.tooling import Toolchain
from hexiel.tools import GREP_MAX_LINES, ToolContext, _cap_grep, _grep


@pytest.fixture
def proj(tmp_path):
    (tmp_path / "src").mkdir()
    for i in range(20):
        (tmp_path / "src" / f"m{i}.py").write_text("\n".join(f"foo = {j}" for j in range(30)) + "\nfoo " + "z" * 2000)
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


@pytest.mark.skipif(not shutil.which("rg"), reason="ripgrep not installed")
def test_paths_are_relative_and_output_is_capped(proj, tmp_path):
    text = _grep({"pattern": "foo"}, proj).text
    lines = text.splitlines()
    assert str(tmp_path) not in text and lines[0].startswith("src/m")
    assert len(lines) == GREP_MAX_LINES + 1 and "more matches not shown" in lines[-1] and "path=" in lines[-1]
    assert max(len(l) for l in lines[:-1]) < 400                       # a 2000-char line is previewed, not dumped


@pytest.mark.skipif(not shutil.which("rg"), reason="ripgrep not installed")
def test_a_subdirectory_or_single_file_still_names_files_from_the_project_root(proj, tmp_path):
    assert _grep({"pattern": "foo", "path": "src"}, proj).text.startswith("src/m")
    assert _grep({"pattern": "foo = 3$", "path": str(tmp_path / "src" / "m1.py")}, proj).text == "src/m1.py:4:foo = 3"


def test_python_fallback_is_relative_too(proj, tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    text = _grep({"pattern": "foo = 3$", "path": "src"}, proj).text
    assert str(tmp_path) not in text and "src/m" in text


def test_cap_summarises_by_file():
    lines = [f"a.py:{i}:x" for i in range(5)] + [f"b.py:{i}:x" for i in range(3)]
    out = _cap_grep(lines, limit=4)
    assert out.splitlines()[-1].startswith("[4 more matches not shown — b.py (3), a.py (1)")


def test_a_grep_that_times_out_returns_the_partial_hits_instead_of_raising(proj, monkeypatch):
    """Regression (the five "tool-grep: grep raised TimeoutExpired" tickets, 0.8.5-1.9.3): ripgrep was given a
    hard-coded 60s budget and the TimeoutExpired escaped _grep as a tool error, aborting the turn. A repo-wide
    search that runs long must hand back what it found, say it was cut short, and tell the model how to narrow
    it — never raise."""
    import subprocess

    from hexiel import tools as tools_mod

    boom = subprocess.TimeoutExpired(cmd="rg", timeout=60, output=b"src/m1.py:1:a partial hit\n")
    monkeypatch.setattr(tools_mod.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(boom))
    out = _grep({"pattern": "foo", "path": "src"}, proj)
    assert out.is_error is False
    assert "src/m1.py:1:a partial hit" in out.text          # partial results survive
    assert "timed out" in out.text and "narrow it" in out.text


def test_a_grep_timeout_with_no_output_still_says_what_happened(proj, monkeypatch):
    import subprocess

    from hexiel import tools as tools_mod

    boom = subprocess.TimeoutExpired(cmd="rg", timeout=60, output=b"")
    monkeypatch.setattr(tools_mod.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(boom))
    out = _grep({"pattern": "foo", "path": "src"}, proj)
    assert out.is_error is False and "timed out" in out.text


def test_the_model_can_raise_the_grep_budget(monkeypatch):
    """`timeout` is advertised on the grep tool and reaches ripgrep through tool_timeout (which also reads a
    millisecond value as milliseconds, as models send them)."""
    from hexiel import tools as tools_mod

    seen = {}
    monkeypatch.setattr(tools_mod.subprocess, "run", lambda *a, **k: seen.update(k) or _FakeProc())
    _grep({"pattern": "foo", "timeout": 120}, ToolContext(cwd=str(Path.cwd()), chain=Toolchain()))
    assert seen["timeout"] == 120
    _grep({"pattern": "foo", "timeout": 600_000}, ToolContext(cwd=str(Path.cwd()), chain=Toolchain()))
    assert seen["timeout"] == 600                                # 600000 read as milliseconds -> 600s


class _FakeProc:
    stdout = "src/m1.py:1:x\n"
    stderr = ""
    returncode = 0
