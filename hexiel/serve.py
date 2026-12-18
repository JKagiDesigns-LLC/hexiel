"""A local web server for a folder, a built site or a generated report.

`serve start` binds an aiohttp server on the loopback address (or the LAN when `lan=true`) and returns the
URL. It runs in a background thread so the turn is not blocked, keeps at most `MAX_SERVERS` running at once,
and `serve stop` frees the port. Pure stdlib + aiohttp when installed: with no aiohttp it reports what to
install rather than failing at import.

Nothing here writes to disk; the server only reads. `op=open` is left to the caller (the views show the URL).
"""

import mimetypes
import socket
import threading
import time
from pathlib import Path

from .tools import ToolContext, ToolDef, ToolResult, text_result

MAX_SERVERS = 4
# Never served, even when they sit inside the folder the caller asked for: these are the files that hold keys.
SECRET_EXTS = {".pem", ".key", ".p12", ".pfx", ".kdbx", ".keychain"}
# Files whose NAME is the whole signal: Path(".env").suffix is "" because a dotfile IS the suffix, so a
# suffix check alone would serve .env - the one file most likely to hold the keys.
SECRET_NAMES = {".env", ".netrc", ".npmrc", ".pypirc", ".git-credentials", "id_rsa", "id_ed25519"}
START_TIMEOUT = 5.0
_servers: dict[int, dict] = {}
_handles: dict[
    int, tuple
] = {}  # port -> (event loop, aiohttp runner): what actually holds the socket
_lock = threading.Lock()


def _stop(port: int) -> dict | None:
    """Close the listener on `port` and forget it. Returns what was stopped, or None if nothing was.

    Two things must happen: the runner has to tear the socket down, and the loop has to stop running. Dropping
    the dict entry alone leaves the port listening - the thread keeps the loop alive - which is the bug this
    function exists to avoid."""
    import asyncio

    with _lock:
        info = _servers.pop(port, None)
        handle = _handles.pop(port, None)
    if handle is not None:
        loop, runner = handle
        try:
            asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(timeout=5)
        except Exception:  # noqa: BLE001, S110 - a failed cleanup must still leave the loop stopped
            pass  # the port is about to be closed anyway; raising here would strand the loop
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:  # the loop was already closed
            pass
    return info


def stop_all() -> int:
    """Stop every server this process started; returns how many were closed.

    The caller may not be the thing that ends a session (a turn can be cancelled, a test can fail), and a
    Python thread holding a listening socket is not freed by dropping the reference to it - so a single call
    that closes them all is the only way to leave the port closed."""
    with _lock:
        ports = list(_servers)
    for port in ports:
        _stop(port)
    return len(ports)


def _free_port() -> int:
    """An unused port on the loopback interface. The OS picks it, so two calls never collide."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _aiohttp_ready() -> bool:
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        return False
    return True


def _wait_until_up(port: int, timeout: float = START_TIMEOUT) -> bool:
    """Poll the port until it accepts a connection. Bounded: never waits longer than `timeout`."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def _make_handler(root: Path, spa: bool):
    """A static file handler rooted at `root`, refusing to escape it.

    `spa=true` serves index.html for a path that is not a file, which is what a single-page app needs."""
    from aiohttp import web

    root = root.resolve()

    async def handler(request):
        # Read-only and unauthenticated, so a write verb must never change anything.
        if request.method != "GET":
            raise web.HTTPMethodNotAllowed(request.method, ["GET"])
        rel = request.match_info.get("tail", "") or "index.html"
        target = (root / rel).resolve()
        # Refuse anything that resolves outside the served folder, including via a symlink.
        if target != root and root not in target.parents:
            raise web.HTTPForbidden()
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            if spa and (root / "index.html").is_file():
                target = root / "index.html"
            else:
                raise web.HTTPNotFound()
        if target.suffix.lower() in SECRET_EXTS or target.name.lower() in SECRET_NAMES:
            # A folder shared on the LAN is read by anyone on it. These files hold that network's keys, so
            # they are not served even when they are inside the folder the caller asked for. The name is
            # checked as well as the suffix because a dotfile's whole name IS its suffix.
            raise web.HTTPForbidden()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        return web.FileResponse(target, headers={"Content-Type": ctype})

    return handler


def _run_server(
    app, port: int, host: str, started: threading.Event, failed: list
) -> None:
    """Own thread; aiohttp needs its own loop. Records a failure instead of dying silently."""
    import asyncio

    from aiohttp import web

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        runner = web.AppRunner(app)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, host, port)
        loop.run_until_complete(site.start())
        # Publsh the handles BEFORE signalling success: stop() has to be able to reach the listener, and a
        # reader that saw `started` would otherwise be racing a stop that finds nothing to close.
        with _lock:
            _handles[port] = (loop, runner)
        started.set()
        loop.run_forever()
    except Exception as exc:  # noqa: BLE001 - report the reason to the caller
        failed.append(str(exc))
        started.set()


def _op_start(args: dict, ctx: ToolContext) -> ToolResult:
    from aiohttp import web

    raw = str(args.get("path") or ctx.cwd)
    root = Path(raw).expanduser()
    if not root.is_absolute():
        root = Path(ctx.cwd) / root
    if not root.is_dir():
        return text_result(f"not a folder: {root}", is_error=True)

    with _lock:
        if len(_servers) >= MAX_SERVERS:
            live = ", ".join(str(p) for p in sorted(_servers))
            return text_result(
                f"already serving {len(_servers)} folders on ports {live}. Stop one first "
                f"(serve op=stop port=N) — at most {MAX_SERVERS} run at once.",
                is_error=True,
            )

    from .helpers import as_bool_flag

    lan = as_bool_flag(args.get("lan"), default=False)
    # 0.0.0.0 only when the caller opts in with lan=true, and the default is loopback - a local preview must
    # not be reachable from the network by accident. There is no auth on this server, so a LAN bind is a real
    # exposure and the tool result says so; SECRET_EXTS keeps the obvious key files out of it either way.
    # bandit B104: the all-interfaces bind is the feature lan=true asks for, never the default.
    host = "0.0.0.0" if lan else "127.0.0.1"  # nosec B104
    port = int(args.get("port") or _free_port())
    spa = as_bool_flag(args.get("spa"), default=False)

    app = web.Application()
    app.router.add_get("/{tail:.*}", _make_handler(root, spa))
    started, failed = threading.Event(), []
    t = threading.Thread(
        target=_run_server,
        args=(app, port, host, started, failed),
        daemon=True,
        name=f"serve-{port}",
    )
    t.start()
    started.wait(START_TIMEOUT)
    if failed or not _wait_until_up(port):
        why = failed[0] if failed else "it did not start listening in time"
        return text_result(f"could not serve {root}: {why}", is_error=True)

    shown = "127.0.0.1" if not lan else _lan_ip()
    url = f"http://{shown}:{port}/"
    with _lock:
        _servers[port] = {"root": str(root), "thread": t, "lan": lan, "url": url}
    note = (
        ""
        if lan
        else " (this machine only; pass lan=true to reach it from other devices)"
    )
    if lan:
        note = " (visible on your local network)"
    return ToolResult(text=f"serving {root}\n{url}{note}")


def _lan_ip() -> str:
    """This machine's LAN address. Falls back to localhost when there is no route out."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(
                ("8.8.8.8", 80)
            )  # no packet is sent; this only picks the interface
            return str(s.getsockname()[0])
    except OSError:
        return "127.0.0.1"


def _op_stop(args: dict) -> ToolResult:
    with _lock:
        port = int(args.get("port") or 0)
        if not port:
            if not _servers:
                return text_result("nothing is being served")
            port = max(_servers)
    info = _stop(port)
    if not info:
        return text_result(f"nothing is being served on port {port}", is_error=True)
    return text_result(f"stopped the server on port {port} (was {info['root']})")


def _op_list() -> ToolResult:
    with _lock:
        items = sorted(_servers.items())
    if not items:
        return text_result("nothing is being served")
    lines = []
    for port, info in items:
        reach = "LAN" if info["lan"] else "this machine"
        lines.append(f"  {port}: {info['root']} ({reach})")
    return text_result("serving:\n" + "\n".join(lines))


def run(args: dict, ctx: ToolContext) -> ToolResult:
    op = str(args.get("op") or "list").lower()
    if op == "stop":
        return _op_stop(args)
    if op == "list":
        return _op_list()
    if not _aiohttp_ready():
        return text_result(
            "serving needs aiohttp: pip install 'hexiel[serve]' (nothing else is required)",
            is_error=True,
        )
    if op == "start":
        return _op_start(args, ctx)
    return text_result(f"unknown op: {op} (start, stop, list)", is_error=True)


def tool_def() -> ToolDef:
    """The `serve` tool: a local web server for a folder or a generated report."""
    return ToolDef(
        "serve",
        "Serve a folder over HTTP so it can be opened in a browser: a built site, a report, a "
        "generated dashboard. op=start binds a port (or takes `port`), returns the URL, and runs in "
        "the background; lan=true makes it reachable from other devices on the network instead of "
        "this machine only; spa=true serves index.html for unknown paths (single-page apps). At most "
        f"{MAX_SERVERS} servers run at once. op=list shows them, op=stop frees a port. Read-only: "
        "nothing is written.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["start", "stop", "list"]},
                "path": {
                    "type": "string",
                    "description": "the folder to serve (default: here)",
                },
                "port": {
                    "type": "integer",
                    "description": "a port to use; otherwise one is chosen",
                },
                "lan": {
                    "type": "boolean",
                    "description": "reachable from other devices on the network (default: this machine only)",
                },
                "spa": {
                    "type": "boolean",
                    "description": "serve index.html for paths that are not files (single-page apps)",
                },
            },
            "required": ["op"],
        },
        readonly=True,
        run=run,
    )
