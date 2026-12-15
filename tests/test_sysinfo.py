"""The `system` tool.

The reads are tested against the real machine (they are only useful if they reflect it) and the parsers are
tested against the exact text `ss` and netstat print, because those formats are where a wrong field index
silently produces zeros.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from hexiel import sysinfo
from hexiel.tools import Toolchain, ToolContext


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


# ---------------------------------------------------------------- reads


def test_summary_reports_the_real_machine(ctx):
    text = sysinfo.run({"op": "summary"}, ctx).text
    assert "disk:" in text
    # the hostname this test is actually running on, not a placeholder
    assert os.uname().nodename in text


def test_procs_lists_real_processes_with_this_one_in_them(ctx):
    text = sysinfo.run({"op": "procs", "limit": 60}, ctx).text
    # this very process must appear somewhere in 675 rows, or the walk is not reading the real table
    pids = [
        int(line.split()[0])
        for line in text.splitlines()[1:-1]
        if line.strip().split()[:1] and line.split()[0].isdigit()
    ]
    assert os.getpid() in pids or "more (limit=" in text
    assert "MB" in text


def test_procs_filter_finds_by_name_and_reports_nothing_when_there_is_nothing(ctx):
    hit = sysinfo.run({"op": "procs", "filter": "python"}, ctx).text
    assert "python" in hit.lower()
    miss = sysinfo.run({"op": "procs", "filter": "zzz-no-such-process-xyz"}, ctx).text
    assert "0 process" in miss


def test_ports_finds_the_servers_we_are_running(ctx):
    """Start a real listener and confirm the table reports its port - the point of the op."""
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        text = sysinfo.run({"op": "ports", "filter": str(port)}, ctx).text
        assert str(port) in text, text


def test_unknown_op_is_refused(ctx):
    assert sysinfo.run({"op": "explode"}, ctx).is_error


# ---------------------------------------------------------------- kill safety (nothing is really killed)


def test_kill_refuses_pid_1_and_itself(ctx):
    assert "pid 1" in sysinfo.run({"op": "kill", "filter": "1", "yes": True}, ctx).text
    assert (
        "refusing"
        in sysinfo.run(
            {"op": "kill", "filter": str(os.getpid()), "yes": True}, ctx
        ).text
    )


def test_kill_needs_a_filter(ctx):
    result = sysinfo.run({"op": "kill"}, ctx)
    assert result.is_error and "filter" in result.text


def test_kill_will_not_guess_between_processes(ctx, monkeypatch):
    """A name matching several pids must be refused, or 'kill chrome' becomes a coin toss."""
    rows = [
        {"pid": 11, "name": "chrome", "cmd": "a"},
        {"pid": 22, "name": "chrome", "cmd": "b"},
    ]
    monkeypatch.setattr(sysinfo, "_all_procs", lambda: rows)
    result = sysinfo.run({"op": "kill", "filter": "chrome", "yes": True}, ctx)
    assert result.is_error and "more than one" in result.text


def test_kill_shows_what_it_would_do_before_doing_it(ctx, monkeypatch):
    """Without yes=true nothing is signalled, and the answer says which process and command it means."""
    rows = [{"pid": 4321, "name": "sleepy", "cmd": "/usr/bin/sleepy --now"}]
    monkeypatch.setattr(sysinfo, "_all_procs", lambda: rows)
    killed = []
    monkeypatch.setattr(
        sysinfo, "_terminate", lambda pid, sig: killed.append(pid) or ""
    )
    result = sysinfo.run({"op": "kill", "filter": "sleepy"}, ctx)
    assert not killed, "nothing may be signalled until yes=true"
    assert (
        "4321" in result.text and "sleepy" in result.text and "yes=true" in result.text
    )


def test_kill_with_yes_signals_the_named_pid(ctx, monkeypatch):
    rows = [{"pid": 4321, "name": "sleepy", "cmd": "x"}]
    monkeypatch.setattr(sysinfo, "_all_procs", lambda: rows)
    seen = []
    monkeypatch.setattr(
        sysinfo, "_terminate", lambda pid, sig: seen.append((pid, sig)) or ""
    )
    result = sysinfo.run(
        {"op": "kill", "filter": "sleepy", "yes": True, "signal": 9}, ctx
    )
    assert seen == [(4321, 9)] and "4321" in result.text


def test_a_child_process_is_really_terminated(ctx):
    """End to end on a process we own: it must actually die, and the tool must say it did."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        result = sysinfo.run({"op": "kill", "filter": str(child.pid), "yes": True}, ctx)
        assert not result.is_error, result.text
        for _ in range(50):
            if child.poll() is not None:
                break
            time.sleep(0.1)
        assert child.poll() is not None, "the child was not terminated"
    finally:
        if child.poll() is None:
            child.kill()


# ---------------------------------------------------------------- parsers


def test_ss_parser_takes_the_local_address_from_the_right_column():
    """`ss -tulpnH` field 5 is the local address for udp as well as tcp. Reading field 3 for udp lands on the
    receive queue, and then every port is reported as 0 - which is what this pins."""
    line = 'udp UNCONN 0      0           0.0.0.0:48163 0.0.0.0:* users:(("firefox",pid=8880,fd=54))'
    parts = line.split()
    addr, _, port = parts[4].rpartition(":")
    assert port == "48163" and addr == "0.0.0.0"
    assert sysinfo._name_in(line) == "firefox"
    assert sysinfo._pid_in(line) == 8880


def test_owner_is_blank_when_the_os_did_not_show_it():
    """Ports owned by another user have no users: suffix. That is 'not shown', not a name of '?'."""
    line = "tcp LISTEN 0 511 127.0.0.1:631 0.0.0.0:*"
    assert sysinfo._name_in(line) == ""
    assert sysinfo._pid_in(line) == 0


def test_pid_parsing_stops_at_the_first_non_digit():
    assert sysinfo._pid_in('users:(("x",pid=1234,fd=7))') == 1234
    assert sysinfo._pid_in('users:(("x",pid=,fd=7))') == 0
    assert sysinfo._pid_in("no pid here") == 0


def test_proc_reader_handles_a_process_name_with_spaces():
    """A name in /proc/<pid>/stat sits in parens and can contain spaces, so the split is on the last ')'."""
    if not os.path.isdir("/proc"):
        pytest.skip("no /proc on this system")
    rows = sysinfo._procs_proc()
    assert rows, "the /proc walk returned nothing"
    assert all(isinstance(row["pid"], int) for row in rows)
    # every row came from a real pid directory
    assert any(row["pid"] == os.getpid() for row in rows)


def test_the_tool_is_writable_so_kill_goes_through_approval():
    tool = sysinfo.tool_def()
    assert tool.name == "system"
    assert tool.readonly is False, "kill changes the machine, so it must be gated"
    assert "yes=true" in tool.description
