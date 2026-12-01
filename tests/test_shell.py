"""Cross-platform shell tools: powershell tool, windows fallbacks, ANSI strip."""

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel.tools import ToolContext, _run_bash, _run_powershell, _run_shell
from hexiel.tooling import Toolchain

HAS_PWSH = shutil.which("pwsh") is not None


def ctx(tmp_path) -> ToolContext:
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


def test_ansi_codes_are_stripped(tmp_path):
    out = _run_shell({"command": "echo color"}, ctx(tmp_path),
                     ["/bin/bash", "-lc", "printf '\\033[31mred\\033[0m\\n'"], "/bin/bash")
    assert "\x1b[" not in out.text
    assert "red" in out.text


@pytest.mark.skipif(not HAS_PWSH, reason="pwsh not installed")
def test_powershell_runs_and_errors(tmp_path):
    r = _run_powershell({"command": "Write-Output (3 * 4)"}, ctx(tmp_path))
    assert r.text.strip().endswith("12") and not r.is_error
    r2 = _run_powershell({"command": "Get-ChildItem -Path 'C:/definitely/nope' -ErrorAction Stop"},
                         ctx(tmp_path))
    assert r2.is_error and "stderr:" in r2.text
    assert "\x1b[" not in r2.text


@pytest.mark.skipif(HAS_PWSH, reason="pwsh IS installed on this machine")
def test_powershell_missing_gives_install_hint(tmp_path):
    r = _run_powershell({"command": "whoami"}, ctx(tmp_path))
    assert r.is_error and "winget install Microsoft.PowerShell" in r.text


def test_powershell_missing_gives_install_hint_forced(tmp_path, monkeypatch):
    """No pwsh on PATH — tool answers with a copy-paste install hint, not a stack."""
    import hexiel.tools as T
    monkeypatch.setattr(T.shutil, "which", lambda *_a, **_k: None)
    r = _run_powershell({"command": "whoami"}, ctx(tmp_path))
    assert r.is_error and "winget install Microsoft.PowerShell" in r.text


def test_powershell_needs_command(tmp_path, monkeypatch):
    import hexiel.tools as T
    monkeypatch.setattr(T, "_pwsh_argv", lambda: "pwsh")      # the check must not depend on PowerShell being installed
    r = _run_powershell({}, ctx(tmp_path))
    assert r.is_error and "command is required" in r.text


def test_windows_bash_falls_back_to_powershell(tmp_path, monkeypatch):
    """On Windows without bash, the `bash` tool routes through PowerShell."""
    import hexiel.tools as T

    monkeypatch.setattr(T.os, "name", "nt")
    monkeypatch.setattr(T.shutil, "which", lambda *_a, **_k: None)  # no bash, no pwsh
    monkeypatch.setattr(T, "_pwsh_argv", lambda: "C:/Ps/fake-pwsh.exe")
    called = {}

    def fake_run_powershell(args, ctx_):
        called["routed"] = True
        return T.text_result("PS-FALLBACK-OK")

    monkeypatch.setattr(T, "_run_powershell", fake_run_powershell)
    r = _run_bash({"command": "echo hi"}, ctx(tmp_path))
    assert called.get("routed") and r.text == "PS-FALLBACK-OK"


def test_windows_no_shells_at_all_gives_hint(tmp_path, monkeypatch):
    import hexiel.tools as T
    monkeypatch.setattr(T.os, "name", "nt")
    monkeypatch.setattr(T.shutil, "which", lambda *_a, **_k: None)
    monkeypatch.setattr(T, "_pwsh_argv", lambda: None)
    r = _run_bash({"command": "echo hi"}, ctx(tmp_path))
    assert r.is_error and "winget install Microsoft.PowerShell" in r.text


def test_windows_with_bash_uses_bash(tmp_path, monkeypatch):
    """A real bash on Windows (WSL/git-bash on PATH) is used directly."""
    import hexiel.tools as T
    monkeypatch.setattr(T.os, "name", "nt")
    monkeypatch.setattr(T.shutil, "which", lambda name: "/usr/bin/bash" if name == "bash" else None)
    called = {}
    monkeypatch.setattr(T, "_run_shell",
                        lambda args, c, argv, label: called.update(argv=argv)
                        or T.text_result("BASH-OK"))
    _run_bash({"command": "echo hi"}, ctx(tmp_path))
    assert called.get("argv", [])[0] == "/bin/bash"

# ---- timeouts given in milliseconds (a 600000 "timeout" blocked a turn for 23 h on 2026-11-29)

from hexiel.tools import SHELL_TIMEOUT_CAP, tool_timeout  # noqa: E402


@pytest.mark.parametrize("given, want", [
    (None, 120), ("", 120), (0, 120), (-5, 120), ("abc", 120), (float("nan"), 120),
    (30, 30), (600, 600), (1800, 1800), (7200, SHELL_TIMEOUT_CAP), (10_800, SHELL_TIMEOUT_CAP),
    (120_000, 120), (600_000, 600), (30_000, 30), (10_000, 10), (90_000_000, SHELL_TIMEOUT_CAP),
])
def test_tool_timeout_reads_milliseconds_and_caps(given, want):
    assert tool_timeout(given, 120, SHELL_TIMEOUT_CAP) == want


def test_huge_timeout_still_parks_a_command_that_never_exits(tmp_path, monkeypatch):
    import time
    from hexiel import tools
    monkeypatch.setattr(tools, "SHELL_TIMEOUT_CAP", 2)   # 600000 -> 600 s -> capped (2 s here, 1 h for real)
    started = time.time()
    r = _run_shell({"command": "sleep 60", "timeout": 600_000}, ctx(tmp_path),
                   ["/bin/bash", "-lc", "sleep 60"], "/bin/bash")
    assert time.time() - started < 15
    assert "parked as background task" in r.text
    task = next(t for t in tools._TASKS.values() if t.label.endswith("sleep 60") and not t.done)
    tools._kill_tree(task.proc)


def test_tasks_wait_returns_when_the_output_matches(tmp_path):
    import time
    from hexiel import tools
    c = ctx(tmp_path)
    r = _run_shell({"command": "x", "run_in_background": True}, c,
                   ["/bin/bash", "-lc", "echo booting; sleep 1; echo 'listening on :4200'; sleep 60"], "/bin/bash")
    assert "op='wait'" in r.text and "op='output'" not in r.text.split("don't")[0]
    tid = r.text.split("task ")[1].split()[0]
    t0 = time.time()
    out = tools._tasks_tool({"op": "wait", "id": tid, "match": r"listening on", "seconds": 30}, c)
    assert time.time() - t0 < 10 and "matching" in out.text and "listening on :4200" in out.text
    tools._tasks_tool({"op": "kill", "id": tid}, c)
    assert tools._tasks_tool({"op": "wait", "id": tid, "match": "("}, c).is_error
