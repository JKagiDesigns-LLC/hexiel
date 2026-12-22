"""The native tool set: files, images, web, testing, containers, skills, bash."""

import base64
import hashlib
import itertools
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

import httpx

from . import skills as skills_mod
from . import testrun
from .tooling import Toolchain

MAX_OUTPUT = 30_000  # characters returned to the model from any tool
MAX_BINARY = 256 * 1024  # refuse to read binaries above this size


@dataclass
class ToolDef:
    name: str
    description: str
    parameters: dict  # JSON schema
    readonly: bool = False  # readonly tools never need approval
    always_ok: bool = False  # housekeeping tools (todo bookkeeping) never need approval
    run: object = None  # callable(args: dict, ctx: ToolContext) -> ToolResult
    costly: object = None  # callable(args, ctx) -> "" or what the call would spend money on: it always asks first


@dataclass
class ToolResult:
    text: str
    images: list[dict] = field(
        default_factory=list
    )  # {media_type, data(b64), approx_tokens}
    is_error: bool = False
    outputs: list = field(
        default_factory=list
    )  # files the tool created or changed: the views show them


@dataclass
class ToolContext:
    cwd: str
    chain: Toolchain
    read_files: set = field(default_factory=set)  # tracks read-before-edit
    stop_event: object = None  # threading.Event for cancellation
    search_backend: str = "duckduckgo"
    searxng_url: str = ""
    skills: list = field(default_factory=list)
    on_step: object = (
        None  # approve gate for propose flows: (kind, description) -> bool
    )
    result_cache: dict = field(
        default_factory=dict
    )  # dedup pure lookups within a session
    dir_cache: dict = field(default_factory=dict)  # path/depth -> (fingerprint, output)
    file_state: dict = field(
        default_factory=dict
    )  # path -> (mtime_ns, size) seen by a read/write, for the stale guard
    test_commands: tuple = ()  # extra regexes that mark a command as a test run (testrun.py)
    tools: list | None = (
        None  # the live tool list (shared with the session): make_tool hot-registers into it
    )
    generation: int = (
        0  # bumped after every tool that may change files: cached tree lookups go stale
    )
    session: object = (
        None  # the bound session, for tools that need a model (describe_image)
    )

    # ---------------------------------------------------------------- stale-file guard

    def note_file(self, path: str) -> None:
        """Record what a read/write saw, so the next edit can notice someone else changed the file."""
        try:
            st = Path(path).stat()
        except OSError:
            self.read_files.add(path)
            return
        self.read_files.add(path)
        self.file_state[path] = (st.st_mtime_ns, st.st_size)

    def external_change(self, path: str) -> bool:
        """True when the file differs from what this context last read or wrote: the user, the other
        hexiel window, or a bare shell command changed it in between."""
        seen = self.file_state.get(path)
        if seen is None:
            return False
        try:
            st = Path(path).stat()
        except OSError:
            return True  # gone since it was seen
        return (st.st_mtime_ns, st.st_size) != seen

    def stale_refusal(self, path: str) -> ToolResult | None:
        """A change-since-read refusal text when the file is stale (read/write must re-read first)."""
        if self.external_change(str(path)):
            return text_result(
                f"error: {path} changed on disk since it was read (the user, another hexiel "
                "window, or a shell command). Read it again, then redo this edit on the "
                "new content",
                True,
            )
        return None


# pure read tools whose identical calls can be answered from cache (token economy)
CACHEABLE_TOOLS = {
    "read",
    "grep",
    "glob",
    "list",
    "map",
    "file_info",
    "web_fetch",
    "http",
    "view_image",
    "symbols",
    "outline",
    "where_is",
    "callers",
    "find",
}
_FILE_TOOLS = {"read", "file_info", "view_image", "outline"}


def cache_stamp(name: str, args: dict, ctx: "ToolContext"):
    """What a cached result depends on: the file's mtime+size for one-file tools (an edit elsewhere doesn't
    matter), the write generation plus a cheap tree fingerprint for tree searches, a 10-minute bucket for
    the web. A stamp that differs means the cached answer is stale and the tool runs again."""
    try:
        if name in _FILE_TOOLS:
            st = _resolve_path(str(args.get("path", "")), ctx).stat()
            return (st.st_mtime_ns, st.st_size)
        if name in ("web_fetch", "http"):
            return int(time.time() // 600)
        base = _resolve_path(os.path.expanduser(str(args.get("path") or ctx.cwd)), ctx)
        return (ctx.generation, _fingerprint(base) if base.is_dir() else ())
    except (OSError, ValueError):
        return (ctx.generation, None)


def text_result(text: str, is_error: bool = False) -> ToolResult:
    return ToolResult(text=text[:MAX_OUTPUT], is_error=is_error)


def head_tail(text: str, head: int = 10_000, tail: int = 5_000) -> str:
    """Keep both ends of a long local output — errors surface at the top
    (head) and the verdict/summary lands at the bottom (tail); the middle
    of a wall of logs is rarely worth its tokens."""
    if len(text) <= head + tail:
        return text
    elided = len(text) - head - tail
    return (
        text[:head]
        + f"\n\n... [{elided} chars elided locally to save context] ...\n\n"
        + text[-tail:]
    )


# ---------------------------------------------------------------- shells

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

_TASK_KEEP_CHARS = (
    200_000  # a task's buffer caps here; the tasks tool caps harder per call
)
MAX_TASKS = 12
_TIMEOUT_PROP = {
    "type": "number",
    "description": "SECONDS, not milliseconds (e.g. 600 = 10 minutes)",
}
SHELL_TIMEOUT_CAP = 3600  # a foreground command is parked (not killed) past this, so capping loses nothing
GREP_TIMEOUT = 60  # a repo-wide ripgrep budget; on expiry the partial hits are returned, not an error


def tool_timeout(value, default: float, cap: float) -> float:
    """A model-supplied `timeout` in seconds. Models trained on other harnesses send milliseconds
    (`600000` meaning 10 minutes) — read literally that is ~7 days, and a command that never exits
    (a server, a JVM with live scheduler threads) blocked the turn for 23 h before the user noticed.
    Values over a day, or round thousands from 10 000 up, are milliseconds; the result is clamped
    to `cap`, and a missing, bad or non-positive value gives `default`."""
    try:
        secs = float(value)
    except (TypeError, ValueError):
        return default
    if secs != secs or secs <= 0:  # NaN or non-positive
        return default
    if secs > 86_400 or (secs >= 10_000 and secs % 1000 == 0):
        secs /= 1000
    return min(max(secs, 1.0), cap)


# ---------------------------------------------------------------- background tasks


@dataclass
class ShellTask:
    """A shell command hexiel keeps ownership of: started by run_in_background, or parked there
    when it outlived its timeout instead of being killed. One daemon thread drains its output."""

    id: str
    label: str
    proc: object  # Popen, stdout merged with stderr
    started: float
    out: list = field(default_factory=list)  # lines of output as they arrive
    lock: object = field(default_factory=threading.Lock)
    done: bool = False
    code: int | None = None
    reaped: bool = False  # its completion was already reported to a session
    run: object = (
        None  # testrun.Run when the command is a test suite: progress for every view
    )
    wake: bool = False  # an idle session is woken with its completion note

    def running(self) -> bool:
        return not self.done

    def text(self) -> str:
        with self.lock:
            return "".join(self.out)


_TASKS: dict[str, ShellTask] = {}
_task_lock = threading.Lock()
_task_seq = itertools.count(1)


def _pump(task: ShellTask) -> None:
    """Drain the task's output into its buffer; the process is dead when the loop ends."""
    proc = task.proc

    def read() -> None:
        try:
            for line in proc.stdout:
                with task.lock:
                    task.out.append(line)
                    if sum(len(l) for l in task.out) > _TASK_KEEP_CHARS:
                        del task.out[0]  # newest output wins, like head+tail capping
                if task.run is not None:
                    try:
                        task.run.feed(line)
                        if task.run._dirty:
                            testrun.notify(task.run)
                    except Exception:  # noqa: BLE001 - progress is a bonus, never a reason to lose output
                        pass
        except Exception:  # noqa: BLE001 - a closed/cancelled pipe just ends the reader
            pass

    reader = threading.Thread(target=read, daemon=True, name="hexiel-shell-reader")
    reader.start()
    try:
        task.code = (
            proc.wait()
        )  # the command itself ends the task, not the pipe: a server it
        reader.join(
            2.0
        )  # started in the background (`nohup node … &`) keeps the pipe open
    except Exception:  # noqa: BLE001
        try:
            _kill_tree(proc)
        except Exception:  # noqa: BLE001
            pass
        task.code = -1
    with task.lock:
        task.done = True
    if task.run is not None:
        try:
            task.run.finish(task.code)
            testrun.notify(task.run, force=True)
        except Exception:  # noqa: BLE001
            pass


def _register_task(task: ShellTask) -> None:
    with _task_lock:
        while len(_TASKS) >= MAX_TASKS:  # retire the oldest when the table is full
            oldest = min(_TASKS.values(), key=lambda t: t.started)
            _TASKS.pop(oldest.id, None)
            try:
                if oldest.running():
                    _kill_tree(oldest.proc)
            except Exception:  # noqa: BLE001
                pass
        _TASKS[task.id] = task


def _new_task(
    argv: list[str],
    label: str,
    cwd: str,
    *,
    track: str = "",
    cmd: str = "",
    wake: bool = False,
) -> ShellTask:
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        start_new_session=(os.name != "nt"),
    )
    task = ShellTask(f"bg-{next(_task_seq)}", label[:80], proc, time.time(), wake=wake)
    if track:
        task.run = testrun.start(cmd, cwd, track)
    threading.Thread(
        target=_pump, args=(task,), daemon=True, name="hexiel-shell-task"
    ).start()
    _register_task(task)
    return task


def drain_finished() -> list[str]:
    """Completion notes for background tasks nobody looked at yet — the session loop delivers
    them into the conversation so the model can read the output with the tasks tool."""
    notes = []
    with _task_lock:
        tasks = list(_TASKS.values())
    for task in tasks:
        if task.done and not task.reaped:
            task.reaped = True
            notes.append(_finished_note(task))
    return notes


WAKE_ENABLED = True  # tests switch this off so stray watcher threads never reap another test's task


def finished_for_wake(force: bool = False) -> list[str]:
    """Like drain_finished, but only for tasks that should wake an idle session (background test runs and
    tasks the model started in the background) — the front ends poll this while no turn is running."""
    if not WAKE_ENABLED and not force:
        return []
    notes = []
    with _task_lock:
        tasks = list(_TASKS.values())
    for task in tasks:
        if task.done and not task.reaped and task.wake:
            task.reaped = True
            notes.append(_finished_note(task))
    return notes


def _finished_note(task: ShellTask) -> str:
    size = sum(len(l) for l in task.out)
    extra = ""
    if task.run is not None:
        s = task.run.snapshot()
        extra = f" [{task.run.label}: {fmt_outcome(task.run)}, took {testrun.fmt_clock(s['elapsed'])}]"
    return (
        f"background task {task.id} finished (exit code {task.code}) — {task.label}{extra}: "
        f"{size} chars of output ready; call the tasks tool (op='output', id='{task.id}') to read it"
    )


def fmt_outcome(run) -> str:
    if run.code == 0:
        return "passed"
    return f"FAILED ({run.failed} failing)" if run.failed else "FAILED"


def _park_on_timeout(
    proc: subprocess.Popen, label: str, parked: dict
) -> subprocess.Popen:
    """Called instead of the kill when a command outlives its timeout: the command keeps running
    as a task; whatever is already buffered is read here (Unix) and shown in the tool result."""
    grabbed = ""
    if os.name != "nt":
        try:
            import fcntl

            fd = proc.stdout
            fcntl.fcntl(
                fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | fcntl.O_NONBLOCK
            )
            chunks = []
            while True:
                try:
                    chunk = os.read(fd.fileno(), 65536)
                except BlockingIOError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                if len(chunks) * 65536 > 400_000:
                    break
            grabbed = b"".join(chunks).decode("utf-8", "replace")
            fcntl.fcntl(
                fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~fcntl.O_NONBLOCK
            )
        except Exception:  # noqa: BLE001 - preview is best effort only
            grabbed = ""
    # communicate() already consumed some output into its own buffers before the timeout hit: keep it
    early = ""
    try:
        chunks = getattr(proc, "_fileobj2output", {}).get(proc.stdout) or []
        early = b"".join(
            c if isinstance(c, bytes) else c.encode("utf-8", "replace") for c in chunks
        ).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - best effort; a private attribute
        early = ""
    task = ShellTask(f"bg-{next(_task_seq)}", label[:80], proc, time.time(), wake=True)
    if early or grabbed:
        task.out.append(early + grabbed)
    if proc.stderr is not None:  # the parked command's stderr pipe must be drained too,

        def _drain_err():  # or it blocks forever once 64 KB of errors pile up
            try:
                for line in proc.stderr:
                    with task.lock:
                        task.out.append(line)
                        if sum(len(l) for l in task.out) > _TASK_KEEP_CHARS:
                            del task.out[0]
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(
            target=_drain_err, daemon=True, name="hexiel-shell-stderr"
        ).start()
    threading.Thread(
        target=_pump, args=(task,), daemon=True, name="hexiel-shell-task"
    ).start()
    _register_task(task)
    parked["task"] = task
    return proc


def _tasks_tool(args: dict, ctx: ToolContext) -> ToolResult:
    """Background shell tasks: list them, read a task's output, or kill one. Only covers the
    tasks of THIS hexiel window (each process keeps its own table)."""
    op = args.get("op", "list")
    with _task_lock:
        tasks = sorted(_TASKS.values(), key=lambda t: t.id)
    if op == "list":
        lines = []
        for t in tasks:
            size = sum(len(l) for l in t.out)
            state = (
                f"finished (exit code {t.code})"
                if t.done
                else f"running {int(time.time() - t.started)}s"
            )
            if t.run is not None and not t.done:
                state += " · " + testrun.line(t.run.snapshot())
            lines.append(f"{t.id}  {state}  {size} chars of output — {t.label}")
        return text_result("\n".join(lines) or "no background tasks")
    tid = str(args.get("id", ""))
    want = tid.strip()
    if want.isdigit():
        want = f"bg-{want}"
    task = next(
        (t for t in tasks if want and t.id == want), None
    )  # exact match: '' or '1' must never hit bg-11
    if task is None:
        return text_result(
            f"error: no task matching {tid or '(no id)'} — give the exact id (e.g. 'bg-3'); "
            "try op='list'",
            True,
        )
    if op == "wait":
        # Blocks (up to `seconds`, default 60, max 300) until the task finishes, so a model with nothing
        # else to do has a real way to wait instead of burning turns on no-op shell calls.
        try:
            limit = min(max(float(args.get("seconds") or 60), 1.0), 300.0)
        except (TypeError, ValueError):
            limit = 60.0
        deadline = time.time() + limit
        pattern = None
        if args.get("match"):
            try:
                pattern = re.compile(str(args["match"]), re.MULTILINE)
            except re.error as exc:
                return text_result(f"error: bad match regex: {exc}", True)
        while not task.done and time.time() < deadline:
            if pattern is not None:
                with task.lock:
                    body = "".join(task.out)
                hit = pattern.search(body)
                if hit:  # waited in Python for the line the model cares about: one call, no polling
                    start = body.rfind("\n", 0, max(0, hit.start() - 1500)) + 1
                    return text_result(
                        f"({task.id} printed a line matching {args['match']!r} after "
                        f"{int(time.time() - task.started)}s; still running)\n"
                        + head_tail(body[start : hit.end() + 500].strip(), 3000, 1000)
                    )
            if ctx.stop_event is not None and ctx.stop_event.is_set():
                return text_result(
                    f"(stopped waiting for {task.id}: the user cancelled)", True
                )
            time.sleep(0.5)
        if not task.done:
            return text_result(
                f"({task.id} is still running after waiting {int(limit)}s — "
                f"{int(time.time() - task.started)}s elapsed in total. Wait again with op='wait', "
                "or carry on with other work; a completion notice follows when it finishes)"
            )
        op = "output"
    if op == "output":
        with task.lock:
            body = "".join(task.out).strip()
        if task.run is not None and not task.done:
            return text_result(
                testrun.progress_note(task.run)
                + (f"\nlatest output:\n{task.run.tail(6)}" if body else "")
            )
        if not body and not task.done:
            # A quiet start means nothing but "(no output yet)" otherwise, and the model re-polls the
            # identical call until the loop guard ends the whole turn (seen 2026-11-09: a quiet gradle
            # build on ssh). Say how long it has actually been running and what to do instead.
            return text_result(
                f"({task.id} is still running — {int(time.time() - task.started)}s elapsed, no output yet. "
                "Quiet minutes are normal for long builds (gradle, npm, docker) over ssh. To wait, call "
                f"tasks with op='wait', id='{task.id}' (blocks up to 5 minutes); do not poll 'output' again "
                "or run no-op shell commands: both waste turns and end the turn via the loop guard)"
            )
        out = (
            head_tail(body) if body else f"(finished, exit code {task.code}, no output)"
        )
        if task.done and body:
            out += f"\n(finished, exit code {task.code})"
        return text_result(out)
    if op == "kill":
        try:
            _kill_tree(task.proc)
        except Exception:  # noqa: BLE001
            return text_result(f"error: could not kill {task.id}", True)
        task.out.append("")  # nudge the pump loop to its end
        return text_result(f"killed {task.id} — {task.label}")
    return text_result("error: op must be list, output, wait or kill", True)


def _clean(text: str) -> str:
    """Strip ANSI color escapes (pwsh colorizes PowerShell errors)."""
    return _ANSI.sub("", text)


class ToolCancelled(Exception):
    """The user cancelled the turn while a command was running; the command (and its children) was killed."""

    def __init__(self, stdout: str = "", stderr: str = ""):
        super().__init__("cancelled")
        self.stdout, self.stderr = stdout, stderr


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(
                proc.pid, 9
            )  # the shell and everything it started (sleep, docker exec, ...)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()


def _release_pipes(argv, proc: subprocess.Popen) -> subprocess.CompletedProcess:
    """The command exited but something it started in the background keeps its stdout/stderr open. Keep what
    was written so far, hand the pipes to daemon threads that discard the rest (so that child never blocks on a
    full pipe), and return — the child is left running, which is what `&` asked for."""
    got = {}
    for name, f in (("out", proc.stdout), ("err", proc.stderr)):
        chunks = getattr(proc, "_fileobj2output", {}).get(f) or []
        text = b"".join(
            c if isinstance(c, bytes) else c.encode("utf-8", "replace") for c in chunks
        ).decode("utf-8", "replace")
        if os.name != "nt" and f is not None:
            try:
                import fcntl

                fcntl.fcntl(
                    f, fcntl.F_SETFL, fcntl.fcntl(f, fcntl.F_GETFL) | fcntl.O_NONBLOCK
                )
                while True:
                    try:
                        more = os.read(f.fileno(), 65536)
                    except BlockingIOError:
                        break
                    if not more:
                        break
                    text += more.decode("utf-8", "replace")
                fcntl.fcntl(
                    f, fcntl.F_SETFL, fcntl.fcntl(f, fcntl.F_GETFL) & ~fcntl.O_NONBLOCK
                )
            except Exception:  # noqa: BLE001 - best effort
                pass
        got[name] = text

        def _discard(fh=f):
            try:
                while fh is not None and fh.read(65536):
                    pass
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(
            target=_discard, daemon=True, name="hexiel-shell-discard"
        ).start()
    return subprocess.CompletedProcess(argv, proc.returncode, got["out"], got["err"])


def run_cancellable(
    argv,
    *,
    cwd=None,
    timeout=None,
    stop=None,
    input=None,
    on_timeout=None,
    on_start=None,
    env=None,
    paused=None,
) -> subprocess.CompletedProcess:
    """subprocess.run(capture_output, text) that notices `stop` (a threading.Event) within ~0.25 s and kills
    the whole process group instead of blocking until the command finishes. Raises ToolCancelled on stop and
    subprocess.TimeoutExpired on timeout (both after killing the command) — unless `on_timeout` is given,
    which is called with the LIVE process instead (the caller then owns it, e.g. parking a background task).
    `paused()` returns seconds the command spent waiting on the person (a password prompt): not counted."""
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE
        if input is not None
        else subprocess.DEVNULL,  # never the TUI's terminal: `read` would race it for keys
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",  # binary output must not raise out of the tool
        start_new_session=(os.name != "nt"),
    )
    if on_start is not None:
        try:
            on_start(
                proc
            )  # e.g. testrun.watch: a progress bar for a command that runs long
        except Exception:  # noqa: BLE001 - watching is a bonus, never a reason to fail the command
            pass
    deadline = time.time() + timeout if timeout else None
    pending = input
    exited_at = None
    while True:
        try:
            out, err = proc.communicate(input=pending, timeout=0.25)
            return subprocess.CompletedProcess(argv, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            pending = None  # communicate() may only be given input on its first call
        if (
            proc.poll() is not None
        ):  # the shell is done but a background child (`nohup node … &`) still holds
            exited_at = (
                exited_at or time.time()
            )  # the pipes open: do not wait for an EOF that may never come
            if time.time() - exited_at > 1.5:
                return _release_pipes(argv, proc)
        if stop is not None and stop.is_set():
            _kill_tree(proc)
            out, err = proc.communicate()
            raise ToolCancelled(out or "", err or "")
        if deadline and time.time() > deadline + (paused() if paused else 0):
            if on_timeout is not None:
                return on_timeout(
                    proc
                )  # the command keeps running: the caller parked it
            _kill_tree(proc)
            out, err = proc.communicate()
            raise subprocess.TimeoutExpired(argv, timeout, output=out, stderr=err)


def _cancelled_result(exc: ToolCancelled) -> ToolResult:
    tail = (
        head_tail(_clean((exc.stdout or "").strip()), 2000, 1000) if exc.stdout else ""
    )
    return text_result(
        "error: cancelled by the user — the command was killed before it finished"
        + (f"\npartial output:\n{tail}" if tail else ""),
        True,
    )


def _run_shell(
    args: dict, ctx: ToolContext, argv: list[str], shell_label: str
) -> ToolResult:
    """Shared shell runner (bash / powershell): same timeout, head+tail capping,
    and error shape for every platform."""
    from .helpers import as_bool_flag

    cmd = args.get("command", "").strip()
    if not cmd:
        return text_result("error: command is required", True)
    if cmd == ":":
        return text_result(
            "error: that command does nothing (it is a shell no-op). To wait for a background "
            "task use the tasks tool with op='wait'; if there is nothing left to do, end your turn.",
            True,
        )
    from . import sandbox as sandbox_mod

    argv, sandbox_note = sandbox_mod.wrap(ctx.cwd, argv)
    framework = testrun.detect(cmd, ctx.test_commands) or testrun.known_test(
        ctx.cwd, cmd
    )
    timeout = (
        tool_timeout(args.get("timeout"), TEST_TIMEOUT, TEST_TIMEOUT)
        if framework
        else tool_timeout(args.get("timeout"), 120, SHELL_TIMEOUT_CAP)
    )
    if as_bool_flag(args.get("run_in_background"), default=False):
        task = _new_task(
            argv, f"{shell_label}: {cmd}", ctx.cwd, track=framework, cmd=cmd, wake=True
        )
        if framework:
            return text_result(
                f"{framework} is running in the background as task {task.id}; the user sees a live "
                "progress bar. Do NOT poll it — carry on with other work or end your turn: you are "
                "woken automatically with the result when it finishes. "
                "Note: it dies if this hexiel process exits."
            )
        return text_result(
            f"running in the background as task {task.id} — carry on with other work; you are told when "
            f"it finishes. To wait for it, or for a line such as a server's 'ready', call tasks with "
            f"op='wait', id='{task.id}' (optional match='<regex>'); don't poll op='output' or sleep. "
            "Note: it dies if this hexiel process exits."
        )
    if framework:
        return _run_test_suite(argv, cmd, framework, timeout, ctx, shell_label)
    parked = {}
    from . import askpass as askpass_mod

    ask = getattr(ctx.session, "ask_secret", None)
    gate = (
        askpass_mod.Askpass(
            ask, ctx.session.__dict__.setdefault("_askpass_cache", {}), ctx.stop_event
        )
        if callable(ask) and askpass_mod.available()
        else None
    )
    try:
        if gate is not None:
            ctx.session.__dict__["_running_command"] = (
                cmd  # shown above the password prompt
            )
            ctx.session.__dict__["_askpass_gone"] = (
                gate.gone
            )  # an open prompt closes when the command does
            gate.__enter__()  # sudo / ssh / git passwords: a masked prompt in hexiel's UI
        proc = run_cancellable(
            argv,
            cwd=ctx.cwd,
            timeout=timeout,
            stop=ctx.stop_event,
            on_timeout=lambda p: _park_on_timeout(p, f"{shell_label}: {cmd}", parked),
            on_start=lambda p: testrun.watch(p, cmd, ctx.cwd),
            **({"env": gate.env(), "paused": lambda: gate.waited} if gate else {}),
        )
    except ToolCancelled as exc:
        return _cancelled_result(exc)
    except subprocess.TimeoutExpired:
        return text_result(f"error: command timed out after {timeout}s", True)
    except FileNotFoundError:
        return text_result(f"error: {shell_label} not installed", True)
    except PermissionError:
        return text_result(f"error: {shell_label} is not executable", True)
    finally:
        if (
            gate is not None
        ):  # a parked command that asks later gets "no password" and fails
            gate.__exit__(None, None, None)
    asked = gate.note() if gate is not None else ""
    if parked:
        task = parked["task"]
        preview = task.text()
        body = (
            f"the command outlived its {timeout:.0f}s timeout — it is parked as background task {task.id} "
            f"and keeps running. Wait for it with the tasks tool (op='wait', id='{task.id}', optional "
            "match='<regex>' to stop at a line), kill it with op='kill', or carry on (you will be told when it ends)"
            + (f"\noutput so far:\n{head_tail(preview)}" if preview else "")
            + asked
        )
        return text_result(body)
    from . import condense

    out = []
    if proc.stdout:
        stdout = _clean(proc.stdout)
        digest = condense.structure(cmd, stdout) if proc.returncode == 0 else None
        out.append(digest or head_tail(condense.condense(stdout, 14_000)))
    if proc.stderr.strip():
        out.append(
            f"stderr:\n{head_tail(condense.condense(_clean(proc.stderr.strip()), 6_000), 4000, 2000)}"
        )
    summary = "\n".join(out) or "(no output)"
    if sandbox_note:  # the box was asked for and not available
        summary += f"\n⚠ sandbox: {sandbox_note}"
    if proc.returncode != 0:
        summary += f"\n(exit code {proc.returncode})"
    return text_result(summary + asked, is_error=proc.returncode != 0)


TEST_TIMEOUT = (
    2 * 3600
)  # a test suite is not a stuck command: waited for this long unless the model says otherwise


def _run_test_suite(
    argv: list[str],
    cmd: str,
    framework: str,
    timeout: float,
    ctx: ToolContext,
    shell_label: str,
) -> ToolResult:
    """A recognised test run: it executes as a tracked task (progress bar in every view) and this call waits
    for it — no polling and no tokens spent while it runs. Cancelling kills it; outliving `timeout` parks it
    as a background task that wakes the session when it ends."""
    try:
        task = _new_task(
            argv, f"{shell_label}: {cmd}", ctx.cwd, track=framework, cmd=cmd
        )
    except FileNotFoundError:
        return text_result(f"error: {shell_label} not installed", True)
    except PermissionError:
        return text_result(f"error: {shell_label} is not executable", True)
    deadline = time.time() + timeout
    while not task.done:
        time.sleep(0.2)
        if ctx.stop_event is not None and ctx.stop_event.is_set():
            _kill_tree(task.proc)
            task.reaped = True
            tail = (
                head_tail(_clean(task.text().strip()), 2000, 1000)
                if task.text().strip()
                else ""
            )
            return text_result(
                "error: cancelled by the user — the command was killed before it finished"
                + (f"\npartial output:\n{tail}" if tail else ""),
                True,
            )
        if time.time() > deadline:
            task.wake = True
            return text_result(
                f"{framework} outlived its {timeout:.0f}s timeout — it keeps running as background "
                f"task {task.id} with a progress bar for the user. Do NOT poll it: you are woken "
                f"automatically with the result when it finishes.\n{testrun.progress_note(task.run)}"
            )
    time.sleep(0.05)  # the pump's last bookkeeping
    task.reaped = True
    body = head_tail(_clean(task.text()).strip()) or "(no output)"
    run = task.run
    header = f"[{framework}: {fmt_outcome(run)} in {testrun.fmt_clock(run.elapsed())}]"
    if task.code != 0:
        body += f"\n(exit code {task.code})"
    return text_result(f"{header}\n{body}", is_error=task.code != 0)


def _pwsh_argv() -> str | None:
    """Locate a PowerShell for the powershell tool (pwsh preferred, then the
    Windows built-in powershell.exe)."""
    for exe in ("pwsh", "pwsh.exe", "powershell.exe", "powershell"):
        path = shutil.which(exe)
        if path:
            return path
    return None


def _run_powershell(args: dict, ctx: ToolContext) -> ToolResult:
    pwsh = _pwsh_argv()
    if not pwsh:
        return text_result(
            "error: no PowerShell on this machine — install one with "
            "`winget install Microsoft.PowerShell` (Windows) or "
            "`sudo pacman -S powershell` (Arch)",
            True,
        )
    argv = [pwsh, "-NoProfile", "-NonInteractive", "-Command", args.get("command", "")]
    return _run_shell(args, ctx, argv, "pwsh")


def _run_bash(args: dict, ctx: ToolContext) -> ToolResult:
    # `bash` is the agent's default shell everywhere; on Windows without a real
    # bash (WSL/git-bash are both on PATH when present) fall back to PowerShell
    if os.name == "nt" and not shutil.which("bash"):
        pwsh = _pwsh_argv()
        if pwsh:
            return _run_powershell(args, ctx)
        return text_result(
            "error: neither bash nor PowerShell is available — install PowerShell "
            "with `winget install Microsoft.PowerShell`",
            True,
        )
    return _run_shell(
        args, ctx, ["/bin/bash", "-lc", args.get("command", "")], "/bin/bash"
    )


def _python_argv(ctx: ToolContext) -> str:
    """The project's own venv python when there is one (its packages import),
    else the interpreter hexiel itself runs on."""
    for sub in (".venv", "venv"):
        for rel in ("bin/python", "Scripts/python.exe"):
            cand = Path(ctx.cwd) / sub / rel
            if cand.is_file():
                return str(cand)
    return sys.executable


def _run_python(args: dict, ctx: ToolContext) -> ToolResult:
    """Run a Python script locally. The cheap way for a model on slow hardware
    to do many steps at once: one script that reads/greps/parses/computes and
    prints only the result replaces a chain of tool calls, each of which would
    cost a full model round-trip."""
    import tempfile

    code = args.get("code", "")
    if not code.strip():
        return text_result("error: code is required", True)
    fd, script = tempfile.mkstemp(prefix="hexiel-py-", suffix=".py")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(code)
        return _run_shell(
            {"command": "python", "timeout": args.get("timeout")},
            ctx,
            [_python_argv(ctx), script],
            "python",
        )
    finally:
        try:
            os.unlink(script)
        except OSError:
            pass


# ---------------------------------------------------------------- read / write / edit


def _read(args: dict, ctx: ToolContext) -> ToolResult:
    path = _resolve_path(args["path"], ctx)
    if path.is_dir():
        return text_result("error: path is a directory; use `list`", True)
    if not path.exists():
        return text_result("error: file not found", True)
    if path.suffix.lower() == ".pdf":
        return _read_pdf(path, args, ctx)
    if path.stat().st_size > MAX_BINARY:
        return text_result(
            "error: file too large (>256KB); read it with bash head/tail ranges", True
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return text_result(f"error: {exc}", True)
    if b"\x00" in raw[:8000]:
        return text_result(
            f"binary file ({path.stat().st_size} bytes); "
            "use bash with xxd/strings to inspect it",
            True,
        )
    text = raw.decode("utf-8", errors="replace")
    offset = int(args.get("offset") or 0)
    limit = int(args.get("limit") or 2000)
    lines = text.splitlines()
    if args.get("symbol"):
        from . import symbols as symbols_mod

        idx = symbols_mod.Index(ctx.cwd)
        span = symbols_mod.symbol_range(idx, idx.rel(str(path)), str(args["symbol"]))
        if span is None:
            names = ", ".join(s.qualname for s in idx.outline(idx.rel(str(path)))[:40])
            return text_result(
                f"error: no symbol {args['symbol']!r} in {path}"
                + (f"; it defines: {names}" if names else ""),
                True,
            )
        offset, limit = span[0] - 1, span[1] - span[0] + 1
    elif args.get("around"):
        around = max(1, int(args["around"]))
        ctx_lines = int(args.get("context") or 20)
        offset, limit = max(0, around - 1 - ctx_lines), 2 * ctx_lines + 1
    window = lines[offset : offset + limit]
    numbered = "\n".join(
        f"{n + offset + 1:>6}  {line}" for n, line in enumerate(window)
    )
    tail_note = ""
    if offset + limit < len(lines):
        tail_note = (
            f"\n... ({len(lines) - offset - limit} more lines; use offset/limit)"
        )
    out = f"{path}\n{numbered}{tail_note}"
    if len(out) > MAX_OUTPUT:
        out = out[:MAX_OUTPUT]
    ctx.note_file(str(path))
    return text_result(out)


# ---------------------------------------------------------------- symbol tools (symbols.py)


def _index(ctx: ToolContext):
    from . import symbols as symbols_mod

    return symbols_mod, symbols_mod.index_for(ctx.cwd)


def _partial_note(idx) -> str:
    return (
        "\n(index is partial: a very large tree — narrow with path=…)"
        if idx.partial
        else ""
    )


def _find(args: dict, ctx: ToolContext) -> ToolResult:
    sm, idx = _index(ctx)
    query = str(args.get("query", "")).strip()
    if not query:
        return text_result("error: find needs a query", True)
    hits = sm.find(idx, query, int(args.get("limit") or 15))
    if not hits:
        return text_result(
            f"nothing matched {query!r} in symbol names, file names or docs — try grep for "
            f"exact text" + _partial_note(idx)
        )
    return text_result(
        "\n".join(f"{loc:44} {what}" for _score, loc, what in hits) + _partial_note(idx)
    )


def _util(args: dict, ctx: ToolContext) -> ToolResult:
    from . import helpers

    try:
        return text_result(helpers.run(str(args.get("op", "")), args, ctx.cwd))
    except (
        helpers.HelperError,
        OSError,
        ZeroDivisionError,
        OverflowError,
        TypeError,
    ) as exc:
        return text_result(f"error: {exc}", True)


def _have(args: dict, ctx: ToolContext) -> ToolResult:
    from . import inventory

    names = [
        n.strip()
        for n in re.split(r"[,\s]+", str(args.get("names") or args.get("name") or ""))
        if n.strip()
    ]
    if not names:
        return text_result("error: have needs names, e.g. names='ffmpeg,jq'", True)
    return text_result("\n".join(inventory.have(n) for n in names[:20]))


def _where_is(args: dict, ctx: ToolContext) -> ToolResult:
    sm, idx = _index(ctx)
    name = str(args.get("name", "")).strip()
    hits = sm.lookup(idx, name, limit=12)
    if not hits:
        return text_result(
            f"no definition named like {name!r}; try find query={name!r}"
            + _partial_note(idx)
        )
    exact = [h for h in hits if h[0] >= 100]
    shown = exact or hits
    head = "" if exact else f"no exact match for {name!r}; closest:\n"
    return text_result(
        head + "\n".join(sm.fmt(s) for _sc, s in shown) + _partial_note(idx)
    )


def _callers(args: dict, ctx: ToolContext) -> ToolResult:
    sm, idx = _index(ctx)
    name = str(args.get("name", "")).strip()
    lines = sm.callers(idx, name)
    return text_result(
        "\n".join(lines)
        if lines
        else f"no references to {name!r} outside its definition"
    )


def _outline(args: dict, ctx: ToolContext) -> ToolResult:
    sm, idx = _index(ctx)
    path = _resolve_path(str(args.get("path", "")), ctx)
    if not path.is_file():
        return text_result("error: file not found", True)
    return text_result(sm.outline_text(idx, idx.rel(str(path))))


def _symbols(args: dict, ctx: ToolContext) -> ToolResult:
    sm, idx = _index(ctx)
    kind = str(args.get("kind") or "").strip()
    prefix = str(args.get("path") or "").strip().lstrip("./")
    limit = min(int(args.get("limit") or 80), 400)
    query = str(args.get("query") or "").strip()
    if query:
        pool = [
            s
            for _sc, s in sm.lookup(
                idx, query, limit=10**6, kinds={kind} if kind else None
            )
        ]
    else:
        pool = sorted(
            (s for s in idx.all() if not kind or s.kind == kind),
            key=lambda s: (s.path, s.line),
        )
    pool = [s for s in pool if not prefix or s.path.startswith(prefix)]
    if not pool:
        return text_result("no matching definitions" + _partial_note(idx))
    more = (
        f"\n... {len(pool) - limit} more (narrow with query/kind/path)"
        if len(pool) > limit
        else ""
    )
    return text_result(
        f"{len(pool)} definitions:\n"
        + "\n".join(sm.fmt(s) for s in pool[:limit])
        + more
        + _partial_note(idx)
    )


def _read_pdf(path: Path, args: dict, ctx: ToolContext) -> ToolResult:
    """A PDF's text by page; pages without a text layer (scans) are rendered and read by a vision model, OCR or
    the image card (vision.pdf_text). offset/limit count pages here."""
    from . import vision

    try:
        pages = vision.pdf_text(path, getattr(ctx, "session", None))
    except Exception as exc:  # noqa: BLE001 - a damaged PDF
        return text_result(f"error: could not read the PDF: {exc}", True)
    offset = int(args.get("offset") or 0)
    limit = int(args.get("limit") or 50)
    chosen = pages[offset : offset + limit]
    how = {
        "vision": " (no text layer — read by a vision model)",
        "ocr": " (no text layer — read by OCR)",
        "card": " (no text layer — image card)",
        "empty": "",
        "text": "",
    }
    body = "\n\n".join(
        f"--- page {n}{how.get(kind, '')} ---\n{text.strip()}"
        for n, kind, text in chosen
    )
    more = (
        f"\n... ({len(pages) - offset - limit} more pages; use offset/limit, counted in pages)"
        if offset + limit < len(pages)
        else ""
    )
    ctx.note_file(str(path))
    return text_result(f"{path} — {len(pages)} page(s)\n{body}"[:MAX_OUTPUT] + more)


def _render(args: dict, ctx: ToolContext) -> ToolResult:
    """Draw an HTML/Markdown/SVG file or a URL in a headless browser and look at it: the picture for a model that
    sees images, a description (or the image card) for one that doesn't."""
    from . import vision

    target = str(
        args.get("target") or args.get("path") or args.get("url") or ""
    ).strip()
    if not target:
        return text_result(
            "error: render needs target=<file.html|file.md|http://…>", True
        )
    try:
        data = vision.render(
            target,
            ctx.cwd,
            int(args.get("width") or 1280),
            int(args.get("height") or 900),
        )
    except RuntimeError as exc:
        return text_result(f"error: {exc}", True)
    payload = image_payload(data)
    session = getattr(ctx, "session", None)
    if payload and (session is None or vision.sees_images(session.model_config)):
        return ToolResult(text=f"rendered {target} ({payload[1]})", images=[payload[0]])
    how, text = vision.read_picture(
        data,
        session,
        str(
            args.get("question")
            or "Describe this rendered page: layout, visible text, anything broken."
        ),
    )
    return text_result(
        f"rendered {target}; you can't see images, so here it is described ({how}):\n{text}"
    )


def _resolve_path(rel: str, ctx: ToolContext) -> Path:
    return Path(rel) if Path(rel).is_absolute() else Path(ctx.cwd) / rel


def _diagnostics(args: dict, ctx: ToolContext) -> ToolResult:
    from . import diagnostics as diags_mod

    raw = str(args.get("path") or ctx.cwd).strip()
    target = (
        Path(os.path.expanduser(raw))
        if os.path.isabs(os.path.expanduser(raw))
        else _resolve_path(os.path.expanduser(raw), ctx)
    )
    if not target.exists():
        return text_result(f"error: no such file or directory: {raw}", True)
    diags = diags_mod.check(
        target,
        ctx.cwd,
        tool_timeout(args.get("timeout"), diags_mod.POST_EDIT_TIMEOUT, 900),
    )
    body = diags_mod.format_diag(diags, ctx.cwd)
    if diags:
        return text_result(
            f"{len(diags)} diagnostic(s): {len([d for d in diags if d.severity == 'error'])} error(s)\n{body}"
        )
    return text_result(body + f"\n({diags_mod.available(ctx.cwd)})")


def _lsp(args: dict, ctx: ToolContext) -> ToolResult:
    from . import lsp as lsp_mod

    text, err = lsp_mod.run_action(args, ctx.cwd, ctx.stop_event)
    return text_result(text, err)


def _blast_radius(args: dict, ctx: ToolContext) -> ToolResult:
    from . import impact

    text, err = impact.run(args, ctx.cwd, ctx.chain)
    return text_result(text, err)


def _review_pack(args: dict, ctx: ToolContext) -> ToolResult:
    from . import review

    return text_result(
        review.build(ctx.cwd, str(args.get("base") or "HEAD"), ctx.chain)
    )


def _lsp_install(args: dict, ctx: ToolContext) -> ToolResult:
    from . import lsp as lsp_mod

    approve = (
        (lambda desc: bool(ctx.on_step("lsp_install", desc))) if ctx.on_step else None
    )
    text, err = lsp_mod.run_install(args, ctx.cwd, approve, ctx.stop_event)
    return text_result(text, err)


def _atomic_write(path: Path, text: str, newline: str | None = None) -> None:
    """Write via a temp file in the same folder and swap it in, so a kill or a full disk never leaves a
    truncated file. Follows symlinks (the target is replaced, not the link) and keeps the file mode."""
    target = path.resolve() if path.is_symlink() else path
    tmp = target.with_name(f".{target.name}.{os.getpid()}.hexiel-tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(text)
        try:
            shutil.copymode(target, tmp)
        except OSError:
            pass  # a new file: default mode
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _write(args: dict, ctx: ToolContext) -> ToolResult:
    path = _resolve_path(args["path"], ctx)
    content = args.get("content", "")
    stale = ctx.stale_refusal(
        str(path)
    )  # overwriting a file that changed since it was read is refused
    if stale is not None:
        return stale
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        _atomic_write(path, content)
    except OSError as exc:
        return text_result(f"error: {exc}", True)
    fmt = format_note(
        args, path, ctx
    )  # format first: the guard records what is on disk now
    ctx.note_file(str(path))
    return text_result(
        f"{'updated' if existed else 'created'} {path} ({content.count(chr(10)) + 1} lines)"
        + fmt
        + syntax_check(path)
        + post_edit_note(path, ctx)
    )


def syntax_check(path: Path) -> str:
    """Instant local syntax check after a write/edit; '' when fine or unknown.
    Catches broken edits in the same step instead of a later failed run."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".py":
            compile(path.read_text(), str(path), "exec")
        elif suffix == ".json":
            import json as _json

            _json.loads(path.read_text())
        elif suffix == ".toml":
            import tomllib

            tomllib.loads(path.read_text())
        elif suffix in (".sh", ".bash") and shutil.which("bash"):
            proc = subprocess.run(
                ["bash", "-n", str(path)], capture_output=True, text=True, timeout=10
            )
            if proc.returncode:
                return f"\n⚠ syntax check failed: {proc.stderr.strip()[:500]}"
        elif suffix in (".js", ".mjs", ".cjs") and shutil.which("node"):
            proc = subprocess.run(
                ["node", "--check", str(path)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode:
                return f"\n⚠ syntax check failed: {proc.stderr.strip()[-500:]}"
    except SyntaxError as exc:
        return f"\n⚠ syntax check failed: {exc.msg} (line {exc.lineno}) — fix it now"
    except ValueError as exc:  # JSON / TOML decode errors
        return f"\n⚠ syntax check failed: {exc} — fix it now"
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def format_note(args: dict, path: Path, ctx: ToolContext) -> str:
    """Format-on-write note ('' when off/unavailable/unchanged). The tool call's
    `format: false` opts this one write/edit out."""
    if args.get("format") is False:
        return ""
    from .config import load_config

    try:
        if load_config().settings.formatter == "off":
            return ""
    except Exception:  # noqa: BLE001 - a bad config must not fail the edit
        return ""
    from . import formatters

    try:
        return formatters.format_file(path)
    except Exception:  # noqa: BLE001
        return ""


def post_edit_note(path: Path, ctx: ToolContext) -> str:
    """Language-diagnostics note after a write/edit ('' when disabled/uncheckable/clean).
    Reads the live [settings], so a mid-session /config change applies at once."""
    from .config import load_config

    try:
        enabled = load_config().settings.diagnostics != "off"
    except Exception:  # noqa: BLE001 - a bad config must not fail the edit
        return ""
    from . import diagnostics as diags_mod

    try:
        return diags_mod.post_edit(path, ctx.cwd, enabled)
    except Exception:  # noqa: BLE001
        return ""


def _edit(args: dict, ctx: ToolContext) -> ToolResult:
    from .helpers import as_bool_flag

    path = _resolve_path(args["path"], ctx)
    if not path.exists():
        return text_result("error: file not found", True)
    stale = ctx.stale_refusal(
        str(path)
    )  # the file changed since it was read: the edit may hit different content
    if stale is not None:
        return stale
    old, new = args["old_string"], args.get("new_string", "")
    if not old:
        return text_result(
            "error: old_string is empty — give the exact text to replace (to create or "
            "overwrite a whole file use the write tool)",
            True,
        )
    try:
        with open(
            path, encoding="utf-8", newline=""
        ) as fh:  # newline="": CRLF files stay CRLF
            text = fh.read()
    except UnicodeDecodeError:
        return text_result(
            "error: the file is not valid UTF-8 text, so it cannot be edited with this tool — "
            "use bash or python for a binary or legacy-encoded file",
            True,
        )
    except OSError as exc:
        return text_result(f"error: {exc}", True)
    if (
        "\r\n" in text and "\r\n" not in old
    ):  # the model sees \n; match and write the file's own endings
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
    # AST-aware anchor: when the exact string missed, a whitespace-equivalent span still counts —
    # indentation drift and tabs-vs-spaces never force a re-read loop (but ambiguity does)
    how = "exact"
    if old not in text:
        from . import formatters

        span = formatters.fuzzy_span(text, old)
        if span is None:
            return text_result(
                "error: old_string not found in file (exact match required, "
                "whitespace-equivalent tried)",
                True,
            )
        start, end = span
        text = text[:start] + new + text[end:]
        how = "whitespace-equivalent match"
    else:
        count = text.count(old)
        if count > 1 and not as_bool_flag(args.get("replace_all"), default=False):
            return text_result(
                f"error: old_string occurs {count} times; make it unique or pass replace_all=true",
                True,
            )
        text = (
            text.replace(old, new)
            if as_bool_flag(args.get("replace_all"), default=False)
            else text.replace(old, new, 1)
        )
    try:
        _atomic_write(path, text, newline="")
    except OSError as exc:
        return text_result(f"error: {exc}", True)
    fmt = format_note(
        args, path, ctx
    )  # format first: the guard records what is on disk now
    ctx.note_file(str(path))
    return text_result(
        f"edited {path}"
        + (f" ({how})" if how != "exact" else "")
        + fmt
        + syntax_check(path)
        + post_edit_note(path, ctx)
    )


# ---------------------------------------------------------------- glob / grep / list / file_info


def _glob(args: dict, ctx: ToolContext) -> ToolResult:
    pattern = os.path.expanduser(args["pattern"])
    base = _resolve_path(os.path.expanduser(args.get("path") or ctx.cwd), ctx)
    if Path(pattern).is_absolute():
        # rglob only takes relative patterns: an absolute one ("/srv/app/*.py", "~/notes/**/*.md") becomes its
        # fixed leading folders as the base and the rest as the pattern
        parts = Path(pattern).parts
        cut = next(
            (i for i, part in enumerate(parts) if any(c in part for c in "*?[")),
            len(parts),
        )
        if cut == len(parts):
            exact = Path(pattern)
            return text_result(str(exact) if exact.is_file() else "(no matches)")
        base, pattern = Path(*parts[:cut]), str(Path(*parts[cut:]))
    try:
        matches = sorted(str(p) for p in base.rglob(pattern) if p.is_file())[:200]
    except (OSError, IndexError) as exc:
        return text_result(f"error: {exc}", True)
    return text_result("\n".join(matches) or "(no matches)")


_SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".pixi",
    "vendor",
    "dist",
    "build",
    "target",
    ".mypy_cache",
    ".ruff_cache",
}


def _grep(args: dict, ctx: ToolContext) -> ToolResult:
    from .helpers import as_bool_flag

    pattern = args["pattern"]
    base = _resolve_path(os.path.expanduser(args.get("path") or ctx.cwd), ctx)
    file_glob = args.get("glob", "")
    ignore_case = as_bool_flag(args.get("ignore_case"), default=False)
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        return text_result(f"error: bad regex: {exc}", True)
    # Paths relative to the project: absolute ones repeated on every line were ~half of a typical grep result.
    try:
        where = os.path.relpath(base, ctx.cwd)
        if where.startswith(".."):
            where = str(base)
    except ValueError:  # another drive (Windows)
        where = str(base)
    rg = shutil.which("rg")
    if rg:
        cmd = [
            rg,
            "--no-heading",
            "-n",
            "-m",
            "80",
            "--color=never",
            "--max-columns",
            "300",
            "--max-columns-preview",
        ]
        if ignore_case:
            cmd.append("-i")
        if file_glob:
            cmd += ["-g", file_glob]
        cmd += [
            "-H",
            "-e",
            pattern,
            where,
        ]  # -H: a single-file search still names the file
        timeout = tool_timeout(args.get("timeout"), GREP_TIMEOUT, SHELL_TIMEOUT_CAP)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=ctx.cwd,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            # A repo-wide search over node_modules-sized trees can exceed the budget. Partial output is still
            # useful, so return what ripgrep produced rather than an error (the ticket: "grep raised
            # TimeoutExpired" aborted the whole turn).
            partial = exc.stdout or b""
            if isinstance(partial, bytes):
                partial = partial.decode("utf-8", errors="replace")
            lines = [
                l[2:] if l.startswith("./") else l for l in partial.strip().splitlines()
            ]
            body = _cap_grep(lines) if lines else ""
            note = (
                f"(search timed out after {timeout:g}s — partial results; narrow it with a path or glob, "
                f"or pass a larger timeout)"
            )
            return text_result(f"{body}\n\n{note}" if body else note, False)
        lines = [
            l[2:] if l.startswith("./") else l for l in proc.stdout.strip().splitlines()
        ]
        return text_result(_cap_grep(lines) or "(no matches)")
    hits = []
    try:
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [
                d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")
            ]
            for name in filenames:
                if file_glob and not Path(name).match(file_glob):
                    continue
                p = Path(dirpath) / name
                try:
                    if p.stat().st_size > 1_000_000:
                        continue
                    for i, line in enumerate(
                        p.read_text(errors="replace").splitlines(), 1
                    ):
                        if rx.search(line):
                            shown = (
                                p
                                if where == str(base)
                                else Path(where) / p.relative_to(base)
                            )
                            hits.append(f"{shown}:{i}: {line.strip()[:300]}")
                            if len(hits) > 100:
                                break
                except OSError:
                    continue
                if len(hits) > 100:
                    break
            if len(hits) > 100:
                break
    except OSError as exc:
        return text_result(f"error: {exc}", True)
    return text_result("\n".join(hits) or "(no matches)")


GREP_MAX_LINES = 150


def _cap_grep(lines: list[str], limit: int = GREP_MAX_LINES) -> str:
    """At most `limit` matching lines; the rest summarised per file, so the model can narrow the search
    (a path or glob) instead of paging through thousands of lines it will mostly not read."""
    if len(lines) <= limit:
        return "\n".join(lines)
    rest: dict[str, int] = {}
    for line in lines[limit:]:
        name = line.split(":", 1)[0]
        rest[name] = rest.get(name, 0) + 1
    top = sorted(rest.items(), key=lambda kv: -kv[1])
    summary = ", ".join(f"{name} ({n})" for name, n in top[:15]) + (
        f", … {len(top) - 15} more files" if len(top) > 15 else ""
    )
    return (
        "\n".join(lines[:limit])
        + f"\n[{len(lines) - limit} more matches not shown — {summary}. "
        "Narrow it with path= or glob= to see them]"
    )


def _list(args: dict, ctx: ToolContext) -> ToolResult:
    path = _resolve_path(args.get("path") or ".", ctx)
    if not path.is_dir():
        return text_result("error: not a directory", True)
    try:
        entries = sorted(path.iterdir(), key=lambda e: (not e.is_dir(), e.name))[:500]
        lines = [
            f"{e.name}{'/' if e.is_dir() else ''}"
            + ("" if e.is_dir() else f"  ({e.stat().st_size} B)")
            for e in entries
        ]
    except OSError as exc:
        return text_result(f"error: {exc}", True)
    return text_result("\n".join(lines) or "(empty)")


def _tree_lines(path: Path, depth: int, budget: int) -> tuple[list[str], bool]:
    """Recursive compact tree: `dir/` then `size name` lines. Local work only."""
    lines: list[str] = []
    try:
        entries = sorted(path.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
    except OSError:
        return ["(unscannable)"], False
    for e in entries:
        if e.name in _SKIP_DIRS or e.name.startswith(".") or e.name == "__pycache__":
            continue
        try:
            if e.is_dir():
                if depth <= 0:
                    lines.append(f"{e.name}/")
                    continue
                lines.append(f"{e.name}/")
                if len(lines) > budget:
                    return lines, True
                sub, truncated = _tree_lines(e, depth - 1, budget - len(lines))
                lines.extend("  " + l for l in sub)
                if truncated:
                    return lines, True
            else:
                size = e.stat().st_size
                lines.append(f"{e.name:40} {size // 1024 or 1}k")
        except OSError:
            continue
        if len(lines) > budget:
            return lines, True
    return lines, False


def _fingerprint(path: Path) -> tuple:
    """Cheap change signal for a tree: top-two-level dir name+mtime tuples.
    Saves re-walking when nothing changed; miss still rescans only locally."""
    marks = []
    try:
        marks.append((str(path), path.stat().st_mtime_ns))
        for e in sorted(path.iterdir()):
            # names too: a directory's mtime ticks on the kernel's coarse clock, so a file added within
            # the same tick as the last change would otherwise look like no change at all
            marks.append((e.name, e.stat().st_mtime_ns) if e.is_dir() else (e.name,))
    except OSError:
        pass
    return tuple(marks)


def _map(args: dict, ctx: ToolContext) -> ToolResult:
    """Compact project tree with file sizes — orientation in ONE cheap call
    instead of chained list/glob/read probing. Cached until the tree changes."""
    base = _resolve_path(args.get("path") or ".", ctx)
    depth = min(int(args.get("depth") or 3), 6)
    if not base.is_dir():
        return text_result("error: not a directory", True)
    fp = _fingerprint(base)
    key = (str(base), depth)
    cached = ctx.dir_cache.get(key)
    if cached and cached[0] == fp:
        return text_result(cached[1] + "\n(cached — project map unchanged)")
    lines, truncated = _tree_lines(base, depth, budget=400)
    out = (
        f"project map of {base} (depth {depth}{', truncated' if truncated else ''}):\n"
    )
    out += "\n".join(lines)
    if truncated:
        out += "\n...(size budget reached; drill in with map path=... or list)"
    ctx.dir_cache[key] = (fp, out)
    return text_result(out)


def _file_info(args: dict, ctx: ToolContext) -> ToolResult:
    path = _resolve_path(args["path"], ctx)
    try:
        stat = path.stat()
    except OSError as exc:
        return text_result(f"error: {exc}", True)
    kind = "directory" if path.is_dir() else "file"
    info = [
        f"{path}",
        f"  type: {kind}",
        f"  size: {stat.st_size} bytes",
        f"  modified: {stat.st_mtime:.0f}",
        f"  permissions: {oct(stat.st_mode)[-4:]}",
    ]
    if path.is_file() and stat.st_size < MAX_BINARY:
        try:
            raw = path.read_bytes()
            if b"\x00" not in raw[:8000]:
                text = raw.decode("utf-8", errors="replace")
                info.append(f"  lines: {text.count(chr(10)) + 1}")
                info.append(
                    "  head:\n" + "\n".join("    " + l for l in text.splitlines()[:5])
                )
        except OSError:
            pass
    return text_result("\n".join(info))


# ---------------------------------------------------------------- images


def parse_image_size(data: bytes) -> tuple[int, int, str] | None:
    """Pure-python dimension probe for PNG, JPEG, GIF, WEBP (no PIL dependency)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return (
            int.from_bytes(data[16:20], "big"),
            int.from_bytes(data[20:24], "big"),
            "png",
        )
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return (
            int.from_bytes(data[6:8], "little"),
            int.from_bytes(data[8:10], "little"),
            "gif",
        )
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        try:
            return (
                int.from_bytes(data[26:30], "little"),
                int.from_bytes(data[24:26], "little"),
                "webp",
            )
        except (struct.error, IndexError):
            return None
    if data[:2] == b"\xff\xd8":  # JPEG: walk SOF markers
        i = 2
        try:
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                    return (w, h, "jpeg")
                seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
                i += 2 + seg_len
        except (struct.error, IndexError):
            return None
    return None


MAX_VISION_SIDE = (
    1024  # cap the long side, the way vision models resize; 1024 keeps UI text legible
)
MIN_VISION_SHORT_SIDE = (
    500  # below this the text is too small to read and the model guesses: measured on a
)
# 1691x13580 full-page capture, 127px wide made it answer "Figma" for a page that
# is really Visual Studio Code. Say so in the note rather than ship a confident guess.


def _shrink_for_vision(data: bytes) -> bytes | None:
    """Downscale an image so a vision model answers in time. A local vision server spends seconds per megapixel,
    and a full-page screenshot (1691x13580, 23M pixels) never finished at all: describe_image timed out and fell
    back to OCR every time. Cap the long side and let Pillow resample. Returns the bytes unchanged when the image
    already fits. None when the image is too large and Pillow could not decode it here — sending it anyway is the
    very thing this guards against (the header's dimensions would still claim the full token cost)."""
    probe = parse_image_size(data)
    if not probe or max(probe[0], probe[1]) <= MAX_VISION_SIDE:
        return data
    try:
        import io

        from PIL import Image

        img = Image.open(io.BytesIO(data))
        img.load()
        scale = MAX_VISION_SIDE / max(probe[0], probe[1])
        small = img.resize(
            (max(1, int(probe[0] * scale)), max(1, int(probe[1] * scale))),
            Image.LANCZOS,
        )
        out = io.BytesIO()
        if probe[2] == "jpeg" or small.mode in ("RGBA", "P", "LA"):
            small.convert("RGB").save(out, "JPEG", quality=88, optimize=True)
        else:
            small.save(out, "PNG", optimize=True)
        return out.getvalue()
    except Exception:  # noqa: BLE001 - a missing or broken Pillow means this image cannot be made affordable
        return None


def image_payload(data: bytes) -> tuple[dict, str] | None:
    """Encode image bytes as a conversation attachment; None if not png/jpeg/gif/webp.
    Oversized images are downscaled first so the vision model answers inside its budget."""
    shrunk = _shrink_for_vision(data)
    if shrunk is None:
        return None
    probe = parse_image_size(shrunk)
    if not probe:
        return None
    w, h, fmt = probe
    note = (
        ""
        if shrunk is data
        else " (downscaled from the original so the vision model answers in time)"
    )
    if shrunk is not data and min(w, h) < MIN_VISION_SHORT_SIDE:
        # squashing a very tall or very wide capture makes the text unreadable, and the model fills the gap with a
        # confident guess: warn instead of letting that read look like a good one. Only when *we* shrank it — a
        # small image has a small short side of its own and was sent exactly as it is.
        note += (
            f" (WARNING: only {min(w, h)}px on its short side after downscaling — small text may be illegible; "
            "crop the area you care about and look at that instead)"
        )
    tokens = max(w * h // 750, 100)
    return (
        {
            "media_type": f"image/{fmt}",
            "data": base64.b64encode(shrunk).decode(),
            "approx_tokens": tokens,
        },
        f"{w}x{h} {fmt}, ~{tokens} vision tokens{note}",
    )


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
_PATH_TOKEN = re.compile(r"""@?(?:"([^"]+)"|'([^']+)'|(\S+))""")
MAX_ATTACH_BYTES = 20 * 1024 * 1024


def attach_images(text: str, cwd: str) -> tuple[list[dict], list[str]]:
    """Find image paths typed in a user message (`@shot.png`, `~/Pictures/a.jpg`,
    quoted paths with spaces) and load them locally — the model sees the image
    directly instead of spending a tool round-trip on view_image.
    Returns (images, notes) where notes describe each attachment."""
    images, notes, seen = [], [], set()
    for m in _PATH_TOKEN.finditer(text):
        raw = (m.group(1) or m.group(2) or m.group(3) or "").rstrip(",.;:!?)")
        if not raw.lower().endswith(IMAGE_EXTS):
            continue
        path = Path(os.path.expanduser(raw))
        path = path if path.is_absolute() else Path(cwd) / path
        try:
            if (
                path in seen
                or not path.is_file()
                or path.stat().st_size > MAX_ATTACH_BYTES
            ):
                continue
            payload = image_payload(path.read_bytes())
        except OSError:
            continue
        if payload:
            seen.add(path)
            images.append(payload[0])
            notes.append(f"(attached image: {path} — {payload[1]})")
    return images, notes


def _view_image(args: dict, ctx: ToolContext) -> ToolResult:
    path = _resolve_path(args["path"], ctx)
    try:
        data = path.read_bytes()
    except OSError as exc:
        return text_result(f"error: {exc}", True)
    probe = parse_image_size(data)
    lines = [f"{path}", f"  format: {probe[2] if probe else 'unknown'}"]
    payload = image_payload(data)
    if payload is None and probe:
        # a real image that is too big to shrink (or that Pillow could not decode): say so, rather than
        # calling it an unsupported format
        return text_result(
            f"{path}\n  format: {probe[2]}\n  too large to attach ({probe[0]}x{probe[1]}) and it could "
            "not be downscaled here; is Pillow installed?",
            True,
        )
    if payload:
        lines.append(f"  {payload[1]}")
        session = getattr(ctx, "session", None)
        if session is not None:
            from . import vision

            if not vision.sees_images(session.model_config):
                # a model that can't see gets the picture in words right here, not an attachment it cannot use
                from . import digest as digest_mod

                try:
                    text = digest_mod.describe(
                        session, payload[0], str(args.get("question", "") or "")
                    )
                except Exception as exc:  # noqa: BLE001 - a helper failing must not fail the turn
                    text = f"(could not describe it: {exc})"
                lines.append(
                    "  you cannot see images, so this is what a vision model / local eyes make of it:"
                )
                return ToolResult(text="\n".join(lines) + "\n" + text)
        return ToolResult(text="\n".join(lines), images=[payload[0]])
    return ToolResult(
        text="\n".join(lines)
        + "\n  (unsupported format; only png/jpeg/gif/webp attach to the conversation)",
        is_error=True,
    )


def _describe_image(args: dict, ctx: ToolContext) -> ToolResult:
    from . import digest as digest_mod

    path = _resolve_path(args["path"], ctx)
    try:
        data = path.read_bytes()
    except OSError as exc:
        return text_result(f"error: {exc}", True)
    payload = image_payload(data)
    if not payload:
        return text_result(
            "error: unsupported format; only png/jpeg/gif/webp can be described", True
        )
    session = getattr(ctx, "session", None)
    if session is None:
        return text_result(
            "error: describe_image needs a running session (none bound)", True
        )
    try:
        text = digest_mod.describe(
            session, payload[0], str(args.get("question", "") or "")
        )
    except Exception as exc:  # noqa: BLE001 - a helper failing must not fail the turn
        return text_result(f"error: {exc}", True)
    return text_result(f"{path} — described by a vision model:\n{text}")


# ---------------------------------------------------------------- web


class _TextExtract(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs) -> None:
        # nav/header/footer boilerplate is stripped locally so the model pays
        # tokens for content only
        if tag in (
            "script",
            "style",
            "noscript",
            "template",
            "nav",
            "header",
            "footer",
            "aside",
            "form",
            "svg",
        ):
            self._skip += 1

    def handle_endtag(self, tag) -> None:
        if self._skip and tag in (
            "script",
            "style",
            "noscript",
            "template",
            "nav",
            "header",
            "footer",
            "aside",
            "form",
            "svg",
        ):
            self._skip -= 1

    def handle_data(self, data) -> None:
        if not self._skip and data.strip():
            self.chunks.append(data.strip())


def html_to_text(html: str) -> str:
    parser = _TextExtract()
    try:
        parser.feed(html)
    except Exception:  # noqa: BLE001 - malformed html must not kill the tool
        pass
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(parser.chunks))
    # collapse run-together headings/menu repeats that survive tag stripping
    seen_prev = None
    deduped = []
    for line in text.splitlines():
        if line != seen_prev:
            deduped.append(line)
        seen_prev = line
    return "\n".join(deduped)


def _fetch_cache_path(url: str, ctx: ToolContext) -> Path:
    digest = hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()[:16]
    return Path(ctx.cwd) / ".hexiel" / "webcache" / f"{digest}.txt"


def clean_fetch_url(raw) -> str:
    """The URL the model meant: surrounding whitespace, quotes and angle brackets dropped, and anything after the first
    whitespace (a second URL, a trailing note) ignored — a stray newline used to raise InvalidURL out of the tool."""
    parts = str(raw or "").strip().strip("\"'<>").split()
    url = parts[0] if parts else ""
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def _web_fetch(args: dict, ctx: ToolContext) -> ToolResult:
    url = clean_fetch_url(args.get("url"))
    if not url:
        return text_result("error: web_fetch needs a `url`", True)
    try:
        with httpx.Client(timeout=30, follow_redirects=True) as client:
            resp = client.get(url, headers={"user-agent": "hexiel-agent/0.1 (+local)"})
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return text_result(f"error: fetch failed: {exc}", True)
    ctype = resp.headers.get("content-type", "")
    body = html_to_text(resp.text) if "html" in ctype else resp.text
    limit = int(args.get("max_chars") or 16000)
    # full distilled text on disk: `read offset/limit` it if more is needed,
    # without another fetch (and without another web round-trip)
    cache_path = _fetch_cache_path(url, ctx)
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(body)
    except OSError:
        cache_path = None
    head = f"{resp.url} [{resp.status_code}] {ctype}\n\n"
    head += body[: limit + 80]
    if len(body) > limit:
        more = (
            f"\n\n... (truncated at {limit}; {len(body)} chars total — "
            f"`read {cache_path}` with offset/limit for the rest)"
            if cache_path
            else "\n\n... (truncated)"
        )
        head += more
    return text_result(head, is_error=resp.status_code >= 400)


def search_results(query: str, limit: int, ctx: ToolContext) -> list[dict]:
    """[{title, url, snippet}] from the configured backend (raises on failure)."""
    if ctx.search_backend.startswith("searx"):
        if not ctx.searxng_url:
            raise RuntimeError("search_backend=searxng but searxng_url is not set")
        base = ctx.searxng_url.rstrip("/")
        with httpx.Client(timeout=30, follow_redirects=True) as client:
            resp = client.get(
                f"{base}/search",
                params={"q": query, "format": "json"},
                headers={"user-agent": "hexiel-agent/0.1"},
            )
            resp.raise_for_status()
            data = resp.json()
        return [
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "snippet": r.get("content", ""),
            }
            for r in data.get("results", [])[:limit]
        ]
    return _parse_ddg(_duckduckgo_html(query), limit)


def fetch_text(url: str, ctx: ToolContext, timeout: float = 20) -> str:
    """Distilled page text (also parked in the web cache). Raises on failure."""
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        resp = client.get(url, headers={"user-agent": "hexiel-agent/0.1 (+local)"})
    resp.raise_for_status()
    body = (
        html_to_text(resp.text)
        if "html" in resp.headers.get("content-type", "")
        else resp.text
    )
    try:
        path = _fetch_cache_path(url, ctx)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    except OSError:
        pass
    return body


def _web_search(args: dict, ctx: ToolContext) -> ToolResult:
    query = args["query"]
    limit = int(args.get("max_results") or 5)
    try:
        results = search_results(query, limit, ctx)
    except Exception as exc:  # noqa: BLE001
        return text_result(f"error: search failed: {exc}", True)
    if not results:
        return text_result("(no results)")
    lines = [
        f"{i + 1}. {r['title']}\n   {r['url']}\n   {r['snippet'][:200]}"
        for i, r in enumerate(results)
    ]
    return text_result(
        "\n".join(lines) + "\n\nUse web_fetch on a result's URL to read it."
    )


def _duckduckgo_html(query: str) -> str:
    for engine in (
        "https://html.duckduckgo.com/html/?q=",
        "https://duckduckgo.com/html/?q=",
    ):
        try:
            with httpx.Client(timeout=30, follow_redirects=True) as client:
                resp = client.get(
                    engine + query.replace(" ", "+"),
                    headers={"user-agent": "Mozilla/5.0 (X11; hexiel-agent)"},
                )
                resp.raise_for_status()
                return resp.text
        except httpx.HTTPError:
            continue
    raise RuntimeError("duckduckgo unreachable")


def _parse_ddg(html: str, limit: int) -> list[dict]:
    from urllib.parse import parse_qs, unquote, urlparse

    results = []
    for link in re.finditer(
        r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
        html,
        re.DOTALL,
    ):
        raw_url, title = link.groups()
        title = re.sub(r"<[^>]+>", "", title).strip()
        url = raw_url
        if "uddg=" in url:
            url = unquote(parse_qs(urlparse(url).query).get("uddg", [url])[0])
        if url.startswith("//"):
            url = "https:" + url
        results.append({"title": title, "url": url, "snippet": ""})
        if len(results) >= limit:
            break
    return results


# ---------------------------------------------------------------- test / container


def _test(args: dict, ctx: ToolContext) -> ToolResult:
    if not ctx.chain.test_runners:
        return text_result(
            "error: no test runner detected in this project; use bash directly", True
        )
    label = args.get("runner") or ctx.chain.test_runners[0].label
    runner = next((r for r in ctx.chain.test_runners if r.label == label), None)
    if runner is None:
        labels = ", ".join(r.label for r in ctx.chain.test_runners)
        return text_result(
            f"error: unknown runner '{label}' (detected: {labels})", True
        )
    try:
        proc = run_cancellable(
            runner.command,
            cwd=ctx.cwd,
            timeout=tool_timeout(args.get("timeout"), 900, TEST_TIMEOUT),
            stop=ctx.stop_event,
        )
    except ToolCancelled as exc:
        return _cancelled_result(exc)
    except subprocess.TimeoutExpired:
        return text_result(f"error: {runner.label} timed out", True)
    combined = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode == 0:
        tail = "\n".join(combined.splitlines()[-25:])
        return text_result(f"tests passed ({runner.label})\n\n{tail}")
    failing = [
        ln
        for ln in combined.splitlines()
        if re.search(r"FAILED|ERROR|Failing|Failures?|failed", ln, re.I)
    ]
    picked = failing[:25] or combined.splitlines()[-40:]
    return text_result(
        f"tests FAILED ({runner.label}, exit {proc.returncode})\n\n"
        + "\n".join(picked),
        is_error=True,
    )


def _container(args: dict, ctx: ToolContext) -> ToolResult:
    try:
        return _container_run(args, ctx)
    except ShellSyntaxError as exc:
        return text_result(f"error: {exc}", True)


COMPOSE_ACTIONS = (
    "up",
    "down",
    "ps",
    "logs",
    "build",
    "pull",
    "restart",
    "stop",
    "start",
    "exec",
    "config",
)
_SLOW_CONTAINER = {
    "build",
    "pull",
}  # image builds/pulls: minutes, not the 120 s default


def _pick_runtime(args: dict, ctx: ToolContext):
    """The runtime the call asked for (`runtime`='docker'|'podman'), else the preferred one."""
    preferred = ctx.chain.container
    want = str(args.get("runtime") or "").strip().lower()
    if not want:
        return preferred, None
    for rt in [preferred, *getattr(ctx.chain, "other_containers", [])]:
        if rt is not None and os.path.basename(rt.binary) == want:
            return rt, None
    if want not in ("docker", "podman"):
        return None, f"error: runtime must be docker or podman, not {want!r}"
    from .tooling import detect_runtime

    rt = detect_runtime(want)
    if rt is None:
        return None, f"error: {want} is not installed on this machine"
    ctx.chain.other_containers = [*getattr(ctx.chain, "other_containers", []), rt]
    return rt, None


def _names(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return value.replace(",", " ").split()
    return [str(v) for v in value]


def _compose_cmd(args: dict, ctx: ToolContext, runtime) -> list[str] | str:
    """`<compose> [-f file]... [-p project] <sub> [flags] [services]` — global flags go BEFORE the subcommand."""
    if not runtime.compose_command:
        return (
            f"error: no compose for {runtime.binary} on this machine (tried `{runtime.binary} compose`"
            f" and the standalone compose binary)"
        )
    sub = args.get("compose_action", "up")
    if sub not in COMPOSE_ACTIONS:
        return "error: compose_action must be " + "|".join(COMPOSE_ACTIONS)
    cmd = list(runtime.compose_command)
    for f in _names(args.get("path")):
        cmd += ["-f", str(_resolve_path(f, ctx))]
    if args.get("project"):
        cmd += ["-p", str(args["project"])]
    services = _names(args.get("services"))
    cmd.append(sub)
    if sub == "up":
        cmd.append("-d")
        if args.get("build"):
            cmd.append("--build")
    elif sub == "logs":
        cmd += ["--no-color", "--tail", str(args.get("tail") or 100)]
    elif sub == "exec":
        if len(services) != 1 or not args.get("cmd"):
            return "error: compose exec needs exactly one service in `services` and a `cmd`"
        return cmd + ["-T", services[0], *_cmd_list(args["cmd"])]
    return cmd + services


def _container_run(args: dict, ctx: ToolContext) -> ToolResult:
    runtime, err = _pick_runtime(args, ctx)
    if err:
        return text_result(err, True)
    if not runtime:
        return text_result(
            "error: no container runtime detected (neither docker nor podman)", True
        )
    action = args.get("action", "list")
    bin_ = runtime.binary
    cmd: list[str] = []
    if action in ("list", "ps"):
        cmd = [bin_, "ps", "-a", "--format", "{{.Names}}  {{.Status}}  {{.Image}}"]
    elif action == "images":
        cmd = [bin_, "images", "--format", "{{.Repository}}:{{.Tag}}  {{.Size}}"]
    elif action == "run":
        if not args.get("image"):
            return text_result(
                "error: run needs `image` (use action=list to see what's running)", True
            )
        cmd = [bin_, "run", "-d"]
        for port in args.get("ports") or []:
            cmd += ["-p", str(port)]
        for vol in args.get("volumes") or []:
            cmd += ["-v", str(vol)]
        if args.get("name"):
            cmd += ["--name", args["name"]]
        cmd += [args["image"]]
        if args.get("cmd"):
            cmd += _cmd_list(args["cmd"])
    elif action == "exec":
        if not args.get("container") or not args.get("cmd"):
            return text_result("error: exec needs `container` and `cmd`", True)
        stdin = args.get("stdin")
        cmd = (
            [bin_, "exec"]
            + (["-i"] if stdin is not None else [])
            + [args["container"]]
            + _cmd_list(args["cmd"])
        )
    elif action == "logs":
        if not args.get("container"):
            return text_result("error: logs needs `container`", True)
        cmd = [bin_, "logs", "--tail", str(args.get("tail") or 100), args["container"]]
    elif action == "build":
        if not args.get("path"):
            return text_result(
                "error: build needs `path` (the dockerfile's build context)", True
            )
        cmd = [bin_, "build", "-t", args.get("tag", "hexiel-build"), args["path"]]
    elif action == "pull":
        if not args.get("image"):
            return text_result("error: pull needs `image`", True)
        cmd = [bin_, "pull", args["image"]]
    elif action == "compose":
        got = _compose_cmd(args, ctx, runtime)
        if isinstance(got, str):
            return text_result(got, True)
        cmd = got
    elif action in ("stop", "start", "restart", "rm", "inspect"):
        if not args.get("container"):
            return text_result(f"error: {action} needs `container`", True)
        cmd = [bin_, action, args["container"]]
    else:
        return text_result(
            "error: action must be list|images|run|exec|logs|build|pull|compose|start|stop|restart|rm|inspect",
            True,
        )

    slow = action in _SLOW_CONTAINER or (
        action == "compose"
        and args.get("compose_action", "up") in ("up", "build", "pull")
    )
    try:
        proc = run_cancellable(
            cmd,
            cwd=ctx.cwd,
            timeout=tool_timeout(
                args.get("timeout"), 900 if slow else 120, SHELL_TIMEOUT_CAP
            ),
            stop=ctx.stop_event,
            input=args.get("stdin")
            if action == "exec" and args.get("stdin") is not None
            else None,
        )
    except ToolCancelled as exc:
        return _cancelled_result(exc)
    except subprocess.TimeoutExpired:
        return text_result(
            f"error: container command timed out: {shlex.join(cmd)}", True
        )
    except FileNotFoundError:
        return text_result(f"error: {cmd[0]} is not installed", True)
    out = proc.stdout + ("\n" + proc.stderr if proc.stderr.strip() else "")
    summary = head_tail(out.strip()) or "(no output)"
    if proc.returncode != 0:
        summary += f"\n(exit code {proc.returncode})"
    return text_result(f"$ {shlex.join(cmd)}\n{summary}", is_error=proc.returncode != 0)


class ShellSyntaxError(ValueError):
    pass


def _cmd_list(user_cmd) -> list[str]:
    if isinstance(user_cmd, str):
        lexer = shlex.shlex(user_cmd, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        parts = list(lexer)
        ops = [p for p in parts if p and all(ch in "();<>|&" for ch in p)]
        if ops:
            raise ShellSyntaxError(
                f"`{ops[0]}` needs a shell, but cmd is run directly, not through one. To use a shell inside the "
                "container pass cmd='sh -c \"...\"' (quote the whole script); to feed data to the command use "
                "the `stdin` argument instead of a heredoc or pipe. To pipe one container's output into another (or any "
                "host-side pipeline), use the `bash` tool, e.g. `docker exec a cat f | docker exec -i b tee g`."
            )
        return parts
    return [str(part) for part in user_cmd]


# ---------------------------------------------------------------- skill


def _skill(args: dict, ctx: ToolContext) -> ToolResult:
    name = args["name"]
    skill = skills_mod.find(ctx.skills, name)
    if skill is None:
        names = ", ".join(s.name for s in ctx.skills) or "(none installed)"
        return text_result(f"error: unknown skill '{name}'. available: {names}", True)
    loaded = (
        f"# Loaded skill: {skill.name}\nSource: {skill.path}\n\n{skill.body}\n\n---\n"
        "These instructions are now active. Follow them for the current task, in place "
        "of your default approach."
    )
    return text_result(loaded)


def _todo(args: dict, ctx: ToolContext) -> ToolResult:
    from . import todo as todo_mod

    action = args.get("action", "list")
    fn = todo_mod.ACTIONS.get(action)
    if fn is None:
        return text_result(
            f"error: action must be one of {', '.join(todo_mod.ACTIONS)}", True
        )
    return text_result(fn(args, ctx.cwd))


def _gitlab_mr(args: dict, ctx: ToolContext) -> ToolResult:
    import json as json_mod

    from . import gitlab as gitlab_mod

    action = args.get("action", "status")
    try:
        if action == "status":
            mr = gitlab_mod.mr_status(ctx.cwd, int(args["mr_iid"]))
            return text_result(json_mod.dumps(mr, indent=2))
        if action == "propose":
            result = gitlab_mod.propose_change(
                ctx.cwd,
                args["title"],
                args.get("body", ""),
                branch=args.get("branch"),
                files=args.get("files"),
                on_step=ctx.on_step,
            )
            url = result.get("mr_url", "")
            return text_result(
                ("merge request created: " + url)
                if url
                else f"branch {result['branch']} pushed but MR not created: "
                "/setup-gitlab for the API token"
            )
        if action == "propose_from_fork":
            import urllib.parse

            host = args.get("host", "gitlab.com")
            from .gitlab import GitlabProject, _parse_remote

            origin = gitlab_mod._git(ctx.cwd, "remote", "get-url", "origin")
            # explicit upstream in args; if none, fall back to origin detection
            if args.get("upstream_path"):
                encoded = urllib.parse.quote(args["upstream_path"], safe="")
            elif origin:
                host, path = _parse_remote(origin)
                encoded = urllib.parse.quote(path, safe="")
            else:
                return text_result(
                    "error: supply upstream_path or a git remote origin", True
                )
            project = GitlabProject(
                host=host,
                path=encoded,
                api_base=f"https://{host}/api/v4",
                token=gitlab_mod.load_token(),
            )
            result = gitlab_mod.propose_from_fork(
                ctx.cwd,
                project,
                args["title"],
                args.get("body", ""),
                on_step=ctx.on_step,
            )
            return text_result(
                f"merge request from fork created: {result.get('mr_url', '')}"
            )
    except gitlab_mod.GitlabError as exc:
        return text_result(f"error: {exc}", True)
    return text_result("error: action must be status|propose|propose_from_fork", True)


# ---------------------------------------------------------------- made tools


def _make_tool(args: dict, ctx: ToolContext) -> ToolResult:
    """Hexiel writes a tool for itself: file → import check → hot-register → usable next request.
    The contract the agent sees is in the ToolDef description below."""
    import json as json_mod
    from . import custom_tools

    name = str(args.get("name", "")).strip()
    description = str(args.get("description", "")).strip()
    code = str(args.get("code", "")).replace("\t", "    ")
    params = (
        args.get("parameters")
        if isinstance(args.get("parameters"), dict)
        else _params_hints(code)
    )
    if not custom_tools.NAME_OK.match(name):
        return text_result(
            f"error: tool name must be [a-z][a-z0-9_]* (31 chars max), got {name!r}",
            True,
        )
    if not description:
        return text_result(
            "error: tell me what the tool does (description is required)", True
        )
    if not code.strip():
        return text_result(
            "error: code is required — the run(args, ctx) function source", True
        )
    if not re.search(
        r"^def run\s*\(\s*args\b[^,)]*(,\s*ctx\b[^,)]*)?\s*\)", code, re.M
    ):
        return text_result(
            "error: code must define `def run(args, ctx)` (args dict in, "
            "ToolResult or text out)",
            True,
        )
    if any(t.name == name for t in (ctx.tools or ())):
        return text_result(
            f"error: {name} is already a registered tool — reuse or edit "
            f".hexiel/tools instead",
            True,
        )
    try:  # the schema must be a valid JSON object schema
        params_json = json_mod.dumps(params)
    except (TypeError, ValueError) as exc:
        return text_result(f"error: parameters must be a JSON-safe dict: {exc}", True)
    if params.get("type") == "object" and not isinstance(
        params.get("properties"), dict
    ):
        return text_result(
            'error: parameters needs `properties` as a dict of {arg: {"type": ...}}',
            True,
        )
    try:
        compile(code, name, "exec")
    except SyntaxError as exc:
        return text_result(f"error: code does not compile: {exc}", True)

    module_src = (
        f'"""{description}\n\n(hexiel-made tool via make_tool — edit freely; delete the file to unload it.)\n'
        f'ctx gives: .cwd .chain .note_file() .stop_event .skills — see hexiel.tools.ToolContext"""\n\n'
        f"import json, os, re, subprocess, sys, time\n"
        f"from pathlib import Path\n"
        f"from hexiel.tools import ToolContext, ToolResult, text_result, head_tail, Toolchain\n\n"
        f"{code.rstrip()}\n\n"
        f"TOOLS = [{{\n"
        f'    "name": "{name}",\n'
        f'    "description": {json_mod.dumps(description)},\n'
        f'    "parameters": {params_json},\n'
        f'    "run": run,\n'
        f"}}]\n"
    )

    path = Path(ctx.cwd) / custom_tools.MOUNT / f"{name}.py"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(module_src)
    except OSError as exc:
        return text_result(f"error: could not write {path}: {exc}", True)

    imported = custom_tools.load_file(
        path
    )  # the real test: does the file load and define TOOLS?
    if not imported:
        path.unlink(
            missing_ok=True
        )  # start clean so the next make_tool call is a fresh try
        return text_result(
            f"error: wrote {path} but it did not import/define a valid TOOLS entry — "
            f"check the log and try again with fixed code",
            True,
        )
    tool = imported[0]
    tool.description = f"{tool.description}  (made tool, {path})"
    ctx.tools = ctx.tools if ctx.tools is not None else [tool]
    if tool not in ctx.tools:
        ctx.tools.append(tool)
    hint = ", ".join((tool.parameters.get("properties") or {}))
    note = (
        f"registered `{name}` → {path}; parameters: {hint or 'none'}; "
        f"requests ask approval like any write tool"
    )
    return text_result(
        f"{note}. It is callable right now (next request); tell the user you made it."
    )


def _params_hints(code: str) -> dict:
    """One arg per `args["xxx"]` the code touches — agents that skip the parameters
    dict still get a working schema."""
    return {
        "type": "object",
        "properties": {
            k: {"type": "string"}
            for k in re.findall(r'args\[["\']([a-z_][a-z0-9_]*)["\']\]', code)
        },
    }


# ---------------------------------------------------------------- registry


def container_tool() -> ToolDef:
    """The container tool, in the optional `containers` group (toolsets.py): loaded when the project has a
    Dockerfile/Containerfile/compose file, or on demand with load_tools."""
    obj = lambda **props: {"type": "object", "properties": props}  # noqa: E731
    return ToolDef(
        "container",
        "Docker, Docker Compose and Podman, natively — prefer it over bash for container work. "
        "runtime: 'docker' or 'podman' (default: the detected one; both work when both are installed). "
        "actions: list, images, run (image, name, ports[], volumes[], cmd), exec (container, cmd, stdin?), "
        "logs (container, tail), build (path, tag), pull (image), start|stop|restart|rm|inspect (container), "
        "compose (compose_action: up|down|ps|logs|build|pull|restart|stop|start|exec|config; "
        "path = compose file(s), project, services[], build=true for up --build; exec needs one service + cmd). "
        "Compose uses `<runtime> compose`, falling back to docker-compose / podman-compose. "
        "cmd is run directly, NOT through a shell: no pipes, heredocs or redirects — use "
        "cmd='sh -c \"...\"' for a shell, and `stdin` to send text (e.g. a patch) to the command; "
        "for pipelines between containers use the bash tool.",
        obj(
            action={"type": "string"},
            runtime={"type": "string", "enum": ["docker", "podman"]},
            image={"type": "string"},
            name={"type": "string"},
            container={"type": "string"},
            cmd={"type": "string"},
            stdin={"type": "string"},
            path={"type": "string"},
            tag={"type": "string"},
            project={"type": "string"},
            services={"type": "array", "items": {"type": "string"}},
            build={"type": "boolean"},
            ports={"type": "array", "items": {"type": "string"}},
            volumes={"type": "array", "items": {"type": "string"}},
            tail={"type": "integer"},
            compose_action={"type": "string"},
            timeout=_TIMEOUT_PROP,
        ),
        run=_container,
    )


def henv_tool() -> ToolDef:
    """Persistent named environments: Linux containers and Windows VMs (in the `containers` group)."""
    obj = lambda **props: {"type": "object", "properties": props}  # noqa: E731
    from .henv import ACTIONS

    def _costly(args, ctx):
        from . import henv

        return henv.costly(args, ctx)

    def _run(args, ctx):
        from . import henv

        return henv.dispatch(args, ctx)

    return ToolDef(
        "henv",
        'Persistent named environments ("hexiel env") for an OS/kernel this host lacks: '
        "kind='linux' is a lightweight container (image, default ubuntu:24.04) with the project at "
        "/work and a persistent /root home; kind='windows' is a real Windows 11 VM "
        "(dockur/windows, version 10/11/2022; needs native Linux Docker + /dev/kvm, or "
        "henv_remote_host over SSH — Docker Desktop/VMM/Sandboxes cannot run Windows guests). "
        "First Windows boot installs Windows (10–30 min); exec via SSH works once status says ready. "
        "actions: list; status (name; progress/readiness, ports, disk, auto-stop); create (name, kind, "
        "image, version, ram e.g. 8G, cpus, disk e.g. 64G, share=host dir default project, ports[]); "
        "start/stop/restart (name; stop keeps disk and installed software); exec (name, cmd, stdin?, "
        "timeout?; Linux via sh -c, Windows over SSH in cmd/PowerShell); copy (name, src=local path, "
        "dst=path inside Linux env, or for Windows lands in the shared folder as Z:\\<name>); logs "
        "(name, tail?); pin/unpin (exempt from auto-stop); destroy (name, purge=true deletes the disk, "
        "purge=false keeps data for recovery); prune (days=30, removes old stopped envs); tunnel "
        "(name, remote Windows console/RDP/SSH ports). list first to reuse an existing env. "
        "create and destroy always ask the user first. Envs auto-stop after henv_idle_minutes idle.",
        obj(
            action={"type": "string", "enum": list(ACTIONS)},
            name={"type": "string"},
            kind={"type": "string", "enum": ["linux", "windows"]},
            image={"type": "string"},
            version={"type": "string"},
            ram={"type": "string"},
            cpus={"type": "integer"},
            disk={"type": "string"},
            share={"type": "string"},
            ports={"type": "array", "items": {"type": "string"}},
            cmd={"type": "string"},
            stdin={"type": "string"},
            src={"type": "string"},
            dst={"type": "string"},
            purge={"type": "boolean"},
            days={"type": "number"},
            tail={"type": "integer"},
            timeout=_TIMEOUT_PROP,
        ),
        run=_run,
        costly=_costly,
    )


def build_tools(chain: Toolchain) -> list[ToolDef]:
    from . import sandbox as sandbox_mod
    from .config import load_config

    try:
        sandbox_mod.apply(
            load_config().settings
        )  # [settings].sandbox (opt-in) wired before any shell runs
    except Exception:  # noqa: BLE001 - a bad config must not kill the build
        pass
    obj = lambda **props: {"type": "object", "properties": props}  # noqa: E731
    return [
        ToolDef(
            "bash",
            "Run a shell command (/bin/bash -lc) in the project directory. "
            "Use for git, builds, installs, anything without a dedicated tool. "
            "Set run_in_background=true for dev servers / builds / watchers: you get a task id, "
            "can read its output with the tasks tool, and are told when it finishes. "
            "Test suites (pytest, jest, go test, cargo test, mvn/gradle test, rspec, dotnet test, make test... "
            "any framework) are recognised automatically: the user sees a live progress bar, this call waits "
            "for the run without a short timeout, and run_in_background=true wakes you with the result — "
            "never poll or sleep-loop a test run. "
            "On Windows this falls back to PowerShell when bash is absent.",
            obj(
                command={"type": "string"},
                timeout=_TIMEOUT_PROP,
                run_in_background={"type": "boolean"},
            ),
            run=_run_bash,
        ),
        ToolDef(
            "python",
            "Run a Python 3 script in the project directory (project venv if "
            "present) and get its stdout/stderr. Prefer ONE script over many tool "
            "calls: read several files, search, parse logs/JSON/XML, count, diff, "
            "transform, compute — then print only the lines you actually need.",
            obj(
                code={"type": "string", "description": "complete Python script"},
                timeout=_TIMEOUT_PROP,
            ),
            run=_run_python,
        ),
        ToolDef(
            "make_tool",
            "Extend your own toolset: write a new Python tool into "
            ".hexiel/tools/<name>.py and call it from your very next request. Use this when a "
            "needed capability repeats or outgrew one-off scripts — a bespoke parser, a "
            "project-specific checker, a multi-step procedure you'd otherwise retype as "
            "another bash/python chain. code = complete Python source defining "
            "`def run(args: dict, ctx) -> ToolResult | str` (helpers allowed above it; "
            "imports like `from hexiel.tools import text_result` work; ctx gives cwd, chain, "
            "note_file, stop_event). parameters = the JSON schema of args. The file is import-"
            "checked and hot-registered — no restart. Keep it small, readonly when it only "
            "reads; made tools ask approval like any write tool (or edit /hexiel config rules "
            "as the user allows).",
            obj(
                name={"type": "string"},
                description={"type": "string"},
                code={"type": "string"},
                parameters={"type": "object"},
            ),
            run=_make_tool,
        ),
        ToolDef(
            "powershell",
            "Run a PowerShell command (pwsh) in the project directory — "
            "Windows-native paths, registry, services, WMI, etc. Use instead of "
            "bash for Windows-specific operations.",
            obj(
                command={"type": "string"},
                timeout=_TIMEOUT_PROP,
                run_in_background={"type": "boolean"},
            ),
            run=_run_powershell,
        ),
        ToolDef(
            "tasks",
            "This window's background shell tasks: list them, read a task's output, "
            "wait for one to finish (op='wait', optional seconds up to 300; match='<regex>' returns as soon as its "
            "output has a matching line, e.g. a server's 'listening on'), or kill one (op must be "
            "list | output | wait | kill; output/wait/kill need the task id, e.g. 'bg-1' or just '1').",
            obj(
                op={"type": "string", "enum": ["list", "output", "wait", "kill"]},
                id={"type": "string"},
                seconds={"type": "number"},
                match={"type": "string"},
            ),
            readonly=True,
            always_ok=True,
            run=_tasks_tool,
        ),
        ToolDef(
            "read",
            "Read a text file with line numbers; supports offset/limit for long files. PDFs come "
            "back as text by page (scanned pages are read as images). "
            "symbol=NAME (or Class.method) reads just that definition; around=LINE reads ±context "
            "lines (default 20) — both far cheaper than the whole file.",
            obj(
                path={"type": "string"},
                offset={"type": "integer"},
                limit={"type": "integer"},
                symbol={"type": "string"},
                around={"type": "integer"},
                context={"type": "integer"},
            ),
            readonly=True,
            run=_read,
        ),
        ToolDef(
            "find",
            "Find code by meaning or by an approximate name in ONE call instead of a grep "
            "chain: typo-tolerant symbol and file names plus a ranked word search over docstrings "
            "and comments. e.g. find query='where is the config loaded' or 'parse_confg'.",
            obj(query={"type": "string"}, limit={"type": "integer"}),
            readonly=True,
            run=_find,
        ),
        ToolDef(
            "util",
            "Exact answers instead of mental arithmetic (local, instant). op=calc expr='(17*3.2)**2/7'; "
            "op=date expr='2026-11-11 + 45 days' | 'today - 3 weeks' | '2026-01-01 to 2026-11-11' | "
            "'weekday 2027-02-14' | '1767225600'; op=units expr='5 mi to km' | '72 F to C' | '3.5 GiB to MB'; "
            "op=regex pattern=… text=… (or path=…) flags='im'; op=json expr='items[*].name' text=… (or path=…); "
            "op=csv path=… (rows, columns, per-column stats); op=hash algo=sha256 text=… (or path=…); "
            "op=base64 mode=encode|decode text=…; op=semver expr='1.2.3 < 1.10.0' | 'sort …' | 'bump minor 1.4.2' "
            "| '1.5.0 satisfies ^1.2'.",
            obj(
                op={
                    "type": "string",
                    "enum": [
                        "calc",
                        "date",
                        "units",
                        "regex",
                        "json",
                        "csv",
                        "hash",
                        "base64",
                        "semver",
                    ],
                },
                expr={"type": "string"},
                pattern={"type": "string"},
                text={"type": "string"},
                path={"type": "string"},
                flags={"type": "string"},
                algo={"type": "string"},
                mode={"type": "string"},
            ),
            readonly=True,
            run=_util,
        ),
        ToolDef(
            "have",
            "Is a program or Python package installed here? Its path, or the exact install "
            "command for this OS — instead of probing with `which`/`--version` in bash. "
            "Several names at once: names='ffmpeg,tesseract,PIL'.",
            obj(names={"type": "string"}),
            readonly=True,
            run=_have,
        ),
        ToolDef(
            "where_is",
            "Where a function/class/method/type is defined (fuzzy, all languages): "
            "file:start-end, kind and the docstring. Then read path=… symbol=NAME.",
            obj(name={"type": "string"}),
            readonly=True,
            run=_where_is,
        ),
        ToolDef(
            "callers",
            "Every line that calls or references a name, with the function each one is in.",
            obj(name={"type": "string"}),
            readonly=True,
            run=_callers,
        ),
        ToolDef(
            "outline",
            "A file's definitions with line ranges and one-line docs — the shape of a "
            "file without reading it.",
            obj(path={"type": "string"}),
            readonly=True,
            run=_outline,
        ),
        ToolDef(
            "symbols",
            "List the project's definitions, optionally filtered by a fuzzy name, a "
            "kind (function/method/class/type/module) or a path prefix.",
            obj(
                query={"type": "string"},
                kind={"type": "string"},
                path={"type": "string"},
                limit={"type": "integer"},
            ),
            readonly=True,
            run=_symbols,
        ),
        ToolDef(
            "write",
            "Create or overwrite a file with content. The file is formatted with the "
            "project's formatter (ruff/prettier/gofmt/rustfmt) when set to auto — pass "
            "format=false to leave it exactly as written.",
            obj(
                path={"type": "string"},
                content={"type": "string"},
                format={"type": "boolean"},
            ),
            run=_write,
        ),
        ToolDef(
            "edit",
            "Replace an exact string in a file. Read the file first; "
            "old_string must match exactly, and be unique unless replace_all=true. A "
            "whitespace-equivalent anchor still matches (indentation drift is fine); the file "
            "is formatted after the edit when set to auto — pass format=false to skip.",
            obj(
                path={"type": "string"},
                old_string={"type": "string"},
                new_string={"type": "string"},
                replace_all={"type": "boolean"},
                format={"type": "boolean"},
            ),
            run=_edit,
        ),
        ToolDef(
            "glob",
            "Find files by glob pattern (e.g. **/*.py) under a path.",
            obj(pattern={"type": "string"}, path={"type": "string"}),
            readonly=True,
            run=_glob,
        ),
        ToolDef(
            "grep",
            "Regex search file contents (uses ripgrep when available).",
            obj(
                pattern={"type": "string"},
                path={"type": "string"},
                glob={"type": "string"},
                ignore_case={"type": "boolean"},
                timeout=_TIMEOUT_PROP,
            ),
            readonly=True,
            run=_grep,
        ),
        ToolDef(
            "list",
            "List a directory's entries with sizes.",
            obj(path={"type": "string"}),
            readonly=True,
            run=_list,
        ),
        ToolDef(
            "map",
            "Compact project tree (dirs + file sizes) for orientation — "
            "one cheap local call instead of chained list/glob probing. Cached.",
            obj(path={"type": "string"}, depth={"type": "integer"}),
            readonly=True,
            run=_map,
        ),
        ToolDef(
            "file_info",
            "Stat a file: size, mtime, permissions, line count, first lines.",
            obj(path={"type": "string"}),
            readonly=True,
            run=_file_info,
        ),
        ToolDef(
            "view_image",
            "Look at a local image (png/jpeg/gif/webp). A model that can see gets the picture "
            "attached; a text-only model gets a description instead (so it is always safe to call). "
            "Optional `question` steers the description.",
            obj(path={"type": "string"}, question={"type": "string"}),
            readonly=True,
            run=_view_image,
        ),
        ToolDef(
            "render",
            "Look at what a page really looks like: draws a local .html/.md/.svg file or an "
            "http(s) URL (e.g. your dev server) in a headless browser and shows you the screenshot — "
            "described in words if you can't see images. Use it to check UI work.",
            obj(
                target={"type": "string"},
                width={"type": "integer"},
                height={"type": "integer"},
                question={"type": "string"},
            ),
            readonly=True,
            run=_render,
        ),
        ToolDef(
            "describe_image",
            "What an image (png/jpeg/gif/webp) shows, as text — for a "
            "text-only model, or to read text in a screenshot. A vision model answers; "
            "the roster comes from [tool_models] describe_image in config.toml.",
            obj(path={"type": "string"}, question={"type": "string"}),
            readonly=True,
            run=_describe_image,
        ),
        __import__("hexiel.image_desc", fromlist=["tool_def"]).tool_def(),
        __import__("hexiel.phone", fromlist=["tool_def"]).tool_def(),
        ToolDef(
            "web_fetch",
            "Fetch a URL and return its text content (HTML stripped).",
            obj(url={"type": "string"}, max_chars={"type": "integer"}),
            readonly=True,
            run=_web_fetch,
        ),
        ToolDef(
            "web_search",
            "Search the web (DuckDuckGo HTML or a configured SearXNG instance).",
            obj(query={"type": "string"}, max_results={"type": "integer"}),
            readonly=True,
            run=_web_search,
        ),
        __import__("hexiel.httptool", fromlist=["http_tool"]).http_tool(),
        ToolDef(
            "test",
            "Run this project's natively-detected test runner (pytest, vitest/jest, "
            "go test, cargo test, make test). Pass `runner` only to pick among several.",
            obj(runner={"type": "string"}, timeout=_TIMEOUT_PROP),
            run=_test,
        ),
        ToolDef(
            "diagnostics",
            "Type/lint diagnostics for ONE file (best) — pyright for Python, "
            "tsc for TypeScript/JavaScript (needs a tsconfig.json), go vet, cargo check for Rust. "
            "A read-only accuracy check: run it after your own edits before saying done, when a "
            "report looks stale, or before committing. Empty result = clean. Nothing here just "
            "runs python compile checks; no network.",
            obj(path={"type": "string"}, timeout=_TIMEOUT_PROP),
            readonly=True,
            run=_diagnostics,
        ),
        ToolDef(
            "lsp",
            "Exact code intelligence from the installed language server: action definition | references | hover "
            "for `symbol` in `path` (add `line` if the name repeats), diagnostics for a file, or symbols "
            "(`query`) across the workspace. Follows imports and types that grep cannot. If no server "
            "is installed it says so; use where_is / callers",
            obj(
                action={
                    "type": "string",
                    "enum": [
                        "definition",
                        "references",
                        "hover",
                        "diagnostics",
                        "symbols",
                    ],
                },
                path={"type": "string"},
                symbol={"type": "string"},
                line={"type": "integer"},
                column={"type": "integer"},
                query={"type": "string"},
            ),
            readonly=True,
            run=_lsp,
        ),
        ToolDef(
            "blast_radius",
            "What a change affects: for a symbol, a file, or target='changes' (uncommitted edits): its "
            "definition, callers (two hops), the test files that touch it and the command to run only those. "
            "Call before changing shared code and on 'changes' before committing. Any language; "
            "matched by name (lsp for exact)",
            obj(target={"type": "string"}, base={"type": "string"}),
            readonly=True,
            run=_blast_radius,
        ),
        ToolDef(
            "review_pack",
            "One-page summary of the uncommitted changes (or since `base`) for the human reviewer: files by kind, "
            "interface changes that can break callers, changed code no test mentions, tests to run, checker "
            "output. Facts only; paste it into the PR or final report",
            obj(base={"type": "string"}),
            readonly=True,
            run=_review_pack,
        ),
        ToolDef(
            "lsp_install",
            "Install a missing language server for the lsp tool. The user sees the exact command and must "
            "approve it. Only when lsp reported it missing AND the user wants that language",
            obj(server={"type": "string"}),
            always_ok=True,
            run=_lsp_install,
        ),
        ToolDef(
            "skill",
            "Load an installed skill's instructions into context so its methodology "
            "replaces the default approach for the current task.",
            obj(name={"type": "string"}),
            readonly=True,
            run=_skill,
        ),
        ToolDef(
            "todo",
            "Maintain the project's todo.md (in the directory hexiel was opened in; an existing one is used, never a second file) so multi-step work survives "
            "any interruption. Actions: create (title, steps[]), add (step, after?), "
            "update (step, state: ' '~' '), left_off (note), list (open steps; all=true includes done ones).",
            obj(
                action={
                    "type": "string",
                    "enum": ["create", "add", "update", "left_off", "list"],
                },
                title={"type": "string"},
                steps={"type": "array", "items": {"type": "string"}},
                step={"type": "string"},
                state={"type": "string"},
                after={"type": "string"},
                note={"type": "string"},
                all={"type": "boolean"},
            ),
            always_ok=True,
            run=_todo,
        ),
        ToolDef(
            "gitlab_mr",
            "GitLab collaboration: propose (branch+commit+push+merge "
            "request to the project's origin), propose_from_fork (contributor flow: "
            "fork upstream, push your branch, open the MR for review), or "
            "status (mr_iid). The user approves each step via the approval gate.",
            obj(
                action={
                    "type": "string",
                    "enum": ["propose", "propose_from_fork", "status"],
                },
                title={"type": "string"},
                body={"type": "string"},
                branch={"type": "string"},
                mr_iid={"type": "integer"},
                upstream_path={"type": "string"},
                host={"type": "string"},
            ),
            run=_gitlab_mr,
        ),
    ]
