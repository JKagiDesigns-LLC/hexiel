"""What this machine is doing: processes, ports, disk, memory, CPU.

psutil is used when it is installed because it knows how to ask every OS. Without it, Linux is still fully
covered by reading /proc directly, and other systems get what their own stdlib and commands give (load
average, disk usage, the listening-port table). Nothing here is ever required: `system` reports what it can
see and says plainly what it could not, rather than importing psutil at module level and failing.

Reading is always safe. `op=kill` is the one thing that changes the machine, so the tool is NOT readonly and
goes through the approval gate like any other write.
"""

import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

from .tools import ToolContext, ToolDef, ToolResult, text_result

MAX_ROWS = 60
KILL_TIMEOUT = 10
STATUS = {
    "R": "running",
    "S": "sleeping",
    "D": "disk-wait",
    "Z": "zombie",
    "T": "stopped",
    "I": "idle",
}


def _psutil():
    """psutil when it is installed, else None. Everything that uses it has a fallback."""
    try:
        import psutil as module

        return module
    except ImportError:
        return None


def _cmd(argv: list[str]) -> str:
    """Run a command for the fallback paths. Returns "" when missing or failed - never raises."""
    try:
        out = subprocess.run(
            argv, capture_output=True, text=True, timeout=KILL_TIMEOUT, check=False
        )
        return out.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


# ---------------------------------------------------------------- processes


def _procs_psutil(module) -> list[dict]:
    rows = []
    fields = [
        "pid",
        "name",
        "username",
        "memory_info",
        "cpu_percent",
        "status",
        "cmdline",
    ]
    for proc in module.process_iter(fields):
        try:
            info = proc.info
            mem = getattr(info.get("memory_info"), "rss", 0) or 0
            rows.append(
                {
                    "pid": info["pid"],
                    "name": info.get("name") or "?",
                    "user": info.get("username") or "?",
                    "mem": mem,
                    "cpu": info.get("cpu_percent") or 0.0,
                    "status": info.get("status") or "?",
                    "cmd": " ".join(info.get("cmdline") or [])[:120],
                }
            )
        except Exception:  # noqa: BLE001, S112 - a process can exit mid-walk; skip it and keep going
            continue
    return rows


def _procs_proc() -> list[dict]:
    """Linux without psutil. Every read is guarded: a process can vanish between listing and reading."""
    rows = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            # comm sits in parens and may contain spaces, so split on the LAST ')' not on whitespace.
            name = stat[stat.index("(") + 1 : stat.rindex(")")]
            rest = stat[stat.rindex(")") + 2 :].split()
            mem = 0
            try:
                for line in (entry / "status").read_text().splitlines():
                    if line.startswith("VmRSS:"):
                        mem = int(line.split()[1]) * 1024
                        break
            except (OSError, ValueError, IndexError):
                pass
            cmd = ""
            try:
                # cmdline is NUL-separated BYTES; decode before joining or the join raises on a mix.
                raw = (entry / "cmdline").read_bytes().split(b"\0")[:8]
                cmd = (
                    b" ".join(part for part in raw if part)
                    .decode("utf-8", "replace")
                    .strip()[:120]
                )
            except OSError:
                pass
            rows.append(
                {
                    "pid": int(entry.name),
                    "name": name,
                    "user": "?",
                    "mem": mem,
                    "cpu": 0.0,
                    "status": STATUS.get(rest[0] if rest else "?", "?"),
                    "cmd": cmd,
                }
            )
        except (OSError, ValueError, IndexError):
            continue
    return rows


def _all_procs() -> list[dict]:
    module = _psutil()
    if module:
        return _procs_psutil(module)
    return _procs_proc() if os.path.isdir("/proc") else []


def _op_procs(args: dict) -> ToolResult:
    rows = _all_procs()
    if not rows:
        return text_result(
            "cannot list processes on this system without psutil. Install it with:\n"
            "  pip install psutil        (or: pip install hexiel[system])"
        )
    needle = str(args.get("filter") or "").lower()
    if needle:
        rows = [
            row
            for row in rows
            if needle in row["name"].lower()
            or needle in row["cmd"].lower()
            or needle == str(row["pid"])
        ]
    sort = str(args.get("sort") or "mem")
    key = {"mem": "mem", "cpu": "cpu", "pid": "pid", "name": "name"}.get(sort, "mem")
    rows.sort(key=lambda row: row[key], reverse=key in ("mem", "cpu"))
    limit = min(int(args.get("limit") or MAX_ROWS), MAX_ROWS)
    total = len(rows)
    lines = [
        f"node: {socket.gethostname()} | {total} process{'es' if total != 1 else ''}"
    ]
    for row in rows[:limit]:
        lines.append(
            f"  {row['pid']:>7} {row['name'][:28]:28} {row['mem'] / 1048576:7.1f} MB  "
            f"{row['cpu']:5.1f}%  {row['status']}"
        )
    if total > limit:
        lines.append(f"  ... {total - limit} more (limit={limit})")
    return text_result("\n".join(lines))


def _find_pid(target: str, rows: list[dict]) -> int | None:
    """A pid from a number or a name; a name must match exactly one process, or this returns None."""
    if target.isdigit():
        return int(target)
    hits = [row for row in rows if row["name"] == target]
    return int(hits[0]["pid"]) if len(hits) == 1 else None


def _op_kill(args: dict, ctx: ToolContext) -> ToolResult:
    target = str(args.get("filter") or args.get("pid") or "").strip()
    if not target:
        return text_result(
            "kill needs a `filter` (a pid or a process name)", is_error=True
        )
    rows = _all_procs()
    pid = _find_pid(target, rows)
    if pid is None:
        matches = [row for row in rows if target.lower() in row["name"].lower()]
        if len(matches) > 1:
            names = ", ".join(f"{row['pid']} {row['name']}" for row in matches[:8])
            return text_result(
                f"'{target}' matches more than one process ({names}); give the pid",
                is_error=True,
            )
        return text_result(f"no process matches '{target}'", is_error=True)
    row = next(
        (item for item in rows if item["pid"] == pid),
        {"pid": pid, "name": "?", "cmd": ""},
    )
    if not args.get("yes"):
        return text_result(
            f"this would kill pid {pid} ({row['name']}): {row.get('cmd') or 'no command line'}\n"
            f"call again with yes=true to do it"
        )
    signal_number = int(args.get("signal") or 15)
    why = _terminate(pid, signal_number)
    if why:
        return text_result(f"could not kill pid {pid}: {why}", is_error=True)
    return text_result(f"sent signal {signal_number} to pid {pid} ({row['name']})")


def _terminate(pid: int, signal_number: int) -> str:
    """Return "" on success, else the reason. Refuses pid 1 and this process."""
    if pid == 1:
        return "refusing to signal pid 1 (init)"
    if pid == os.getpid():
        return "refusing to signal the running process"
    try:
        os.kill(pid, signal_number)
        return ""
    except OSError as exc:
        return str(exc)


# ---------------------------------------------------------------- ports


def _ports_psutil(module) -> list[dict]:
    out = []
    try:
        for conn in module.net_connections(kind="inet"):
            if not conn.laddr:
                continue
            name = ""
            if conn.pid:
                try:
                    name = module.Process(conn.pid).name()
                except Exception:  # noqa: BLE001 - the owner may have exited
                    name = ""
            out.append(
                {
                    "port": conn.laddr.port,
                    "addr": conn.laddr.ip,
                    "state": conn.status,
                    "pid": conn.pid or 0,
                    "name": name,
                }
            )
    except Exception:  # noqa: BLE001 - needs privileges on some systems; the command path covers it
        return []
    return out


def _ports_cmd() -> list[dict]:
    """ss (or netstat) when psutil is not there.

    `ss -tulpnH` columns are: proto state recv-q send-q local peer [users:(("name",pid=N,fd=M))]. The local
    address is field 5 for BOTH tcp and udp - reading field 3 for udp lands on the receive queue and every
    port comes out as 0. netstat keeps a header row and puts the local address in a different column, so the
    address is found by looking for the colon rather than by position."""
    out = _cmd(["ss", "-tulpnH"])
    if out.strip():
        rows = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 5 or parts[0].lower() not in ("tcp", "udp"):
                continue
            addr, _, port = parts[4].rpartition(":")
            if not port.isdigit():
                continue
            rows.append(
                {
                    "port": int(port),
                    "addr": addr,
                    "state": parts[1] if len(parts) > 1 else parts[0],
                    "pid": _pid_in(line),
                    "name": _name_in(line),
                }
            )
        return rows
    rows = []
    for line in _cmd(["netstat", "-tulpn"]).splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0].lower() not in ("tcp", "udp"):
            continue
        # netstat's local column differs between tcp and udp; take the first field that looks like host:port
        local = next(
            (
                part
                for part in parts[3:5]
                if ":" in part and part.rsplit(":", 1)[1].isdigit()
            ),
            "",
        )
        if not local:
            continue
        addr, _, port = local.rpartition(":")
        rows.append(
            {
                "port": int(port),
                "addr": addr,
                "state": parts[5] if len(parts) > 5 else "",
                "pid": _pid_in(line),
                "name": _name_in(line),
            }
        )
    return rows


def _name_in(line: str) -> str:
    """The process name from an ss/netstat -p suffix, or "" when it was not shown (needs privileges)."""
    if "users:" not in line or '"' not in line:
        return ""
    return line.split("users:", 1)[1].split('"')[1]


def _pid_in(line: str) -> int:
    """The pid from an ss/netstat -p suffix, or 0. Reported rather than guessed: 0 means it was not shown."""
    if "pid=" not in line:
        return 0
    tail = line.split("pid=", 1)[1]
    digits = ""
    for char in tail:
        if not char.isdigit():
            break
        digits += char
    return int(digits) if digits else 0


def _op_ports(args: dict) -> ToolResult:
    module = _psutil()
    rows = _ports_psutil(module) if module else []
    if not rows:
        rows = _ports_cmd()
    if not rows:
        return text_result("could not read the listening ports on this system")
    want = args.get("filter")
    if want:
        rows = [
            row
            for row in rows
            if str(want) in str(row["port"])
            or str(want).lower() in str(row["name"]).lower()
        ]
    if not rows:
        return text_result("nothing listening matches that")
    rows.sort(key=lambda row: row["port"])
    lines = [f"listening on {socket.gethostname()}:"]
    for row in rows[:MAX_ROWS]:
        who = f"{row['pid']} {row['name']}".strip()
        lines.append(
            f"  {row['port']:>6} {(row['addr'] or '*'):22} {row['state']:10} {who}"
        )
    return text_result("\n".join(lines))


# ---------------------------------------------------------------- resources


def _cpu_line() -> str:
    module = _psutil()
    if module:
        try:
            return f"cpu: {module.cpu_percent(interval=0.3):.0f}% used, {module.cpu_count()} cores"
        except Exception:  # noqa: BLE001, S110 - fall back to load average
            pass
    try:
        load = os.getloadavg()
        return f"cpu: load {load[0]:.2f} {load[1]:.2f} {load[2]:.2f} over {os.cpu_count() or 1} cores"
    except (OSError, AttributeError):
        return f"cpu: {os.cpu_count() or '?'} cores"


def _mem_line() -> str:
    module = _psutil()
    if module:
        try:
            vm = module.virtual_memory()
            return f"memory: {vm.percent:.0f}% used ({vm.used / 1e9:.1f} of {vm.total / 1e9:.1f} GB)"
        except Exception:  # noqa: BLE001, S110
            pass
    if os.path.exists("/proc/meminfo"):
        try:
            info = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, _, rest = line.partition(":")
                info[key] = int(rest.split()[0]) * 1024
            total = info.get("MemTotal", 0)
            avail = info.get("MemAvailable", 0)
            pct = 100 * (total - avail) / total if total else 0
            return f"memory: {pct:.0f}% used ({(total - avail) / 1e9:.1f} of {total / 1e9:.1f} GB)"
        except (OSError, ValueError, ZeroDivisionError, IndexError):
            pass
    return "memory: not readable without psutil"


def _disk_lines() -> list[str]:
    module = _psutil()
    if module:
        try:
            lines = []
            for part in module.disk_partitions(all=False):
                try:
                    usage = module.disk_usage(part.mountpoint)
                    lines.append(
                        f"  {part.mountpoint:24} {usage.percent:3.0f}% used, {usage.free / 1e9:7.1f} GB free"
                    )
                except (PermissionError, OSError):
                    continue
            if lines:
                return lines
        except Exception:  # noqa: BLE001, S110
            pass
    lines = []
    for mount in ("/", os.path.expanduser("~")):
        try:
            usage = shutil.disk_usage(mount)
            lines.append(
                f"  {mount:24} {100 * usage.used / usage.total:3.0f}% used, {usage.free / 1e9:7.1f} GB free"
            )
        except OSError:
            continue
    return lines


def _since(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {mins}m" if hours else f"{mins}m"


def _uptime() -> str:
    module = _psutil()
    if module:
        try:
            return _since(time.time() - module.boot_time())
        except Exception:  # noqa: BLE001, S110
            pass
    try:
        return _since(float(Path("/proc/uptime").read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        return "unknown"


def _op_summary(args: dict) -> ToolResult:
    uname = os.uname()
    lines = [
        f"{socket.gethostname()} | {uname.sysname} {uname.release} | up {_uptime()}",
        _cpu_line(),
        _mem_line(),
        "disk:",
    ]
    lines.extend(_disk_lines() or ["  not readable"])
    return text_result("\n".join(lines))


def run(args: dict, ctx: ToolContext) -> ToolResult:
    op = str(args.get("op") or "summary")
    if op == "summary":
        return _op_summary(args)
    if op == "procs":
        return _op_procs(args)
    if op == "ports":
        return _op_ports(args)
    if op == "kill":
        return _op_kill(args, ctx)
    return text_result(f"unknown op '{op}': summary, procs, ports, kill", is_error=True)


def tool_def() -> ToolDef:
    """The `system` tool: what this machine is doing, and the one op that changes it."""
    return ToolDef(
        "system",
        "What this machine is doing. op=summary (host, uptime, CPU, memory, disk), op=procs "
        "(processes, largest first; `filter` matches a name/command/pid, `sort` is mem/cpu/pid/name), "
        "op=ports (what is listening). psutil when installed, /proc and ss when it is not. op=kill stops "
        "a process: it needs `filter` (a pid, or a name matching exactly one process) and does nothing "
        "until you also pass yes=true, so the approval gate can show it first.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["summary", "procs", "ports", "kill"]},
                "filter": {
                    "type": "string",
                    "description": "process name/command/pid, or a port to look for",
                },
                "sort": {"type": "string", "enum": ["mem", "cpu", "pid", "name"]},
                "limit": {
                    "type": "integer",
                    "description": f"rows to show (max {MAX_ROWS})",
                },
                "signal": {
                    "type": "integer",
                    "description": "signal for kill (default 15 = TERM)",
                },
                "yes": {
                    "type": "boolean",
                    "description": "confirm a kill that has been shown",
                },
            },
            "required": ["op"],
        },
        readonly=False,
        run=run,
    )
