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
