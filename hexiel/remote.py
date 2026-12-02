"""Hexiel Remote (paid add-on): drive this machine's hexiel from a browser or phone, and let
cloud triggers (schedules, webhooks) start runs here.

The client is open source; the subscription is enforced by the relay (remote.hexiel.tech).
This machine dials OUT to the relay over a websocket — nothing is exposed locally. The relay
tunnels HTTP and websocket traffic from the signed-in browser to the local web UI, and
dispatches automation runs. Everything the web UI can do (including shell commands, behind
its normal approval prompts) is reachable by whoever is signed in to your account, so the
relay requires a valid subscription AND your login on every connection.

Each chat with remote control on holds its own connection and shows as its own session on the account page
(up to the relay's per-account limit). The background service holds one more that only runs automations."""

import asyncio
import base64
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from .config import home_data_dir

DEFAULT_RELAY = "https://remote.hexiel.tech"
ALLOWED_PREFIXES = ("/static/", "/api/")
ALLOWED_EXACT = ("/", "/ws")
MAX_BODY = 8 * 1024 * 1024
BACKOFF_CAP = 60
STABLE_AFTER = 30         # seconds a relay connection must last before the reconnect backoff starts over
RUN_TIMEOUT = 30 * 60
SERVICE_PORT = 8778           # the background service's local web UI (8777 stays free for `hexiel --serve`)
SERVICE_NAME = "hexiel-remote"


def config_file() -> Path:
    return home_data_dir() / "remote.json"


def load_config() -> dict:
    try:
        return json.loads(config_file().read_text())
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2))
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)        # holds the device token


def path_allowed(path: str) -> bool:
    """Only the web UI's own pages and API cross the tunnel — never the /v1 model API."""
    clean = path.split("?", 1)[0]
    if clean.startswith("/api/remote/"):                 # sign-in for /remote-control: local browser only
        return False
    return clean in ALLOWED_EXACT or (clean.startswith(ALLOWED_PREFIXES) and ".." not in clean)


def _relay_ws_url(relay: str, sid: str = "", kind: str = "chat") -> str:
    url = relay.replace("https://", "wss://", 1).replace("http://", "ws://", 1).rstrip("/") + "/ws/device"
    return f"{url}?session={sid}&kind={kind}" if sid else url


def chat_title(session) -> str:
    """What the account page calls a chat: its first request, like a tab title (a compaction summary
    standing in for older messages is not a request)."""
    for msg in getattr(session, "messages", None) or []:
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        from .session import strip_env_note
        # what the person typed: not the per-turn environment note saved in front of it (every title read
        # "[environment — fresh facts for this turn only] Today's date: …"), nor hexiel's own [system] notes
        text = " ".join(strip_env_note(str(content or "")).split())
        if text and not text.startswith(("<auto-compaction>", "[system]", "(You stopped")):
            return text[:80]
    return ""


ASSISTANT_NOTE = """[Assistant mode] You are the user's personal assistant on their own computer, reached from the
Hexiel phone app — often by voice, and the reply may be read aloud. Answer briefly, in plain spoken sentences:
no tables, no code blocks and no long lists unless asked. You can look things up, read and search files, run
commands and use every tool you have; anything that changes files or runs a command still asks for approval,
which the user answers on the phone. "Turn it down", "set a timer", "open my photos" and the like mean the phone
itself: use the phone tool when it is offered."""


def assistant_sid(device_id: str) -> str:
    """The Assistant keeps one session id per machine, so the phone finds it again after a restart."""
    import hashlib
    return hashlib.sha256(f"assistant:{device_id}".encode()).hexdigest()[:16]


def load_assistant(workdir: str):
    """The reserved Assistant chat: resumed from last time (its id is kept in remote.json), working in the
    service's folder, with a note in its instructions that it is being talked to from a phone."""
    from .main import build_session
    from .session import Session
    cfg = load_config()
    resumed = None
    sid = cfg.get("assistant_session")
    if sid:
        try:
            resumed = json.loads((home_data_dir() / "sessions" / f"{sid}.json").read_text())
        except (OSError, ValueError):
            resumed = None
    session: Session = build_session(workdir, None, resumed)
    session.system_prompt += "\n\n" + ASSISTANT_NOTE
    if not resumed:
        save_config({**cfg, "assistant_session": session.id})
    return session


def chat_busy(session) -> bool:
    probe = getattr(session, "busy_probe", None)
    try:
        return bool(probe()) if probe else False
    except Exception:  # noqa: BLE001 - a status line must never break the connection
        return False


def login(relay: str, email: str, password: str, name: str) -> str:
    """Exchange account credentials for a device token (stored, revocable on the account page)."""
    import httpx
    resp = httpx.post(relay.rstrip("/") + "/api/device/register", timeout=20,
                      json={"email": email, "password": password, "name": name})
    if resp.status_code != 200:
        try:
            detail = resp.json().get("error", resp.text)
        except ValueError:
            detail = resp.text
        raise RuntimeError(f"login failed: {detail}")
    data = resp.json()
    save_config({"relay": relay.rstrip("/"), "device_id": data["device_id"],
                 "device_token": data["token"], "name": name})
    return data["device_id"]


def model_profiles() -> dict:
    """The model profiles this machine can run, for the automation form's dropdown. Names and which key a
    profile needs — never a key. `needs_key` means that key is missing here, so an unattended run on that
    profile would fail."""
    try:
        from .config import load_config as load_hexiel_config
        cfg = load_hexiel_config()
    except (Exception, SystemExit):
        return {"default": "", "profiles": []}
    return {"default": cfg.default_model,
            "profiles": [{"name": name, "model": m.model, "provider": m.provider, "key_env": m.api_key_env,
                          "needs_key": bool(m.api_key_env) and not os.environ.get(m.api_key_env)}
                         for name, m in cfg.models.items()]}


class Tunnel:
    """One live connection to the relay. kind "chat": one chat, its web UI tunneled to the browser (Stop and End
    from the account page reach it). kind "runner": the background service, which only runs automations.
    kind "assistant": the service's reserved Assistant chat, which the phone app talks to (never ended remotely)."""

    STATUS_EVERY = 1.5

    def __init__(self, cfg: dict, local_base: str, cwd: str, session, say=None, kind: str = "chat",
                 ui: str = "", on_end=None) -> None:
        self.cfg, self.local, self.cwd, self.session = cfg, local_base.rstrip("/"), cwd, session
        self.say = say or (lambda text: print(f"  remote: {text}", file=sys.stderr))
        self.kind, self.ui, self.on_end = kind, ui, on_end
        self.sid = uuid.uuid4().hex[:16]          # this chat's session on the relay, the same across reconnects
        self._loop: asyncio.AbstractEventLoop | None = None
        if session is not None and kind != "runner":
            session.remote_notify = self.notify   # e.g. an approval nobody answered: the relay pushes it to the phone
        self.connected = False
        self.problem = ""
        self.ended = False                        # turned off from the account page
        self.attempted = threading.Event()        # the first connection attempt has an outcome
        self._ws = None
        self.local_ws: dict[str, object] = {}
        self.stop = asyncio.Event()

    async def run_forever(self) -> None:
        import aiohttp
        delay = 1
        while not self.stop.is_set():
            began = time.monotonic()
            try:
                await self._connect_once(aiohttp)
                # back to a quick retry only after a connection that lasted: a relay that accepts and closes
                # at once (duplicate chat, limit enforced after the handshake) must not be hammered every second
                if time.monotonic() - began > STABLE_AFTER:
                    delay = 1
                elif not self.stop.is_set():
                    self.say("the relay closed the connection right away — retrying")
            except aiohttp.WSServerHandshakeError as exc:
                note = {401: "device token rejected — run `hexiel remote login`",
                        402: "no active Hexiel Remote subscription — see https://remote.hexiel.tech",
                        409: "the remote session limit is reached — end one on https://remote.hexiel.tech "
                             "or type /remote-control off in another chat"}
                self.problem = note.get(exc.status, f"relay refused ({exc.status})")
                self.say(self.problem)
                if exc.status in (401, 402, 409):
                    delay = BACKOFF_CAP
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                self.problem = self.problem or f"can't reach the relay ({type(exc).__name__})"
                self.say(f"disconnected ({type(exc).__name__}); retrying in {delay}s")
            finally:
                self.attempted.set()
            if self.ended:
                return
            try:
                await asyncio.wait_for(self.stop.wait(), delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, BACKOFF_CAP)

    async def close(self) -> None:
        """Stop for good: leave the relay now rather than at the next reconnect."""
        self.stop.set()
        if self._ws is not None:
            await self._ws.close()

    async def _connect_once(self, aiohttp) -> None:
        headers = {"Authorization": f"Bearer {self.cfg['device_token']}"}
        # The relay connection honours HTTP(S)_PROXY / NO_PROXY; the session for the local web UI must not.
        async with aiohttp.ClientSession() as http, aiohttp.ClientSession(trust_env=True) as relay_http:
            async with relay_http.ws_connect(_relay_ws_url(self.cfg["relay"], self.sid, self.kind), headers=headers,
                                       heartbeat=25, max_msg_size=32 * 1024 * 1024) as ws:
                hello = {"t": "hello", "name": self.cfg.get("name", ""), "cwd": self.cwd, "ui": self.ui, **self._status()}
                if self.kind == "runner":
                    hello["models"] = model_profiles()        # the automation form offers what the runner can use
                await ws.send_json(hello)
                self._ws, self._loop = ws, asyncio.get_running_loop()
                self.connected, self.problem = True, ""
                self.attempted.set()
                self.say("connected — open https://remote.hexiel.tech to drive this chat" if self.kind == "chat"
                         else "connected — automations can run on this machine")
                status = asyncio.create_task(self._report_status(ws, {k: hello[k] for k in ("title", "busy") if k in hello}))
                try:
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            asyncio.create_task(self._handle(ws, http, json.loads(msg.data)))
                finally:
                    self.connected = False
                    status.cancel()
            for sid in list(self.local_ws):
                await self._close_local(sid)

    @property
    def has_chat(self) -> bool:
        return self.kind in ("chat", "assistant")

    def _status(self) -> dict:
        if not self.has_chat:
            return {}
        title = "Assistant" if self.kind == "assistant" else chat_title(self.session)
        return {"title": title, "busy": chat_busy(self.session)}

    def notify(self, kind: str, text: str) -> None:
        """From any thread: ask the relay to push this to the user's phone."""
        ws, loop = self._ws, self._loop
        if ws is None or loop is None or not self.connected or loop.is_closed():
            return
        sent = asyncio.run_coroutine_threadsafe(ws.send_json({"t": "notify", "kind": kind, "text": text[:300]}), loop)
        sent.add_done_callback(lambda fut: fut.exception())

    async def _report_status(self, ws, last: dict) -> None:
        """Keep the account page's session list current: what the chat is about and whether it is working."""
        while self.has_chat:
            await asyncio.sleep(self.STATUS_EVERY)
            now = self._status()
            if now != last:
                await ws.send_json({"t": "status", **now})
                last = now

    def _end(self) -> None:
        """Remote control was turned off from the account page: stop for good; the chat itself stays open."""
        self.ended = True
        self.stop.set()
        if self.on_end is not None:
            threading.Thread(target=self.on_end, daemon=True, name="hexiel-remote-end").start()

    async def _handle(self, ws, http, frame: dict) -> None:
        kind = frame.get("t")
        try:
            if kind in ("http", "ws_open") and not self.has_chat:
                if kind == "http":                   # the background service has no chat to show
                    await self._reply(ws, frame["id"], 404, {}, b"no chat here")
                else:
                    await ws.send_json({"t": "ws_close", "sid": frame["sid"]})
            elif kind == "http":
                await self._http(ws, http, frame)
            elif kind == "ws_open":
                await self._ws_open(ws, http, frame)
            elif kind == "stop" and self.session is not None:
                self.session.stop()
            elif kind == "end" and self.kind == "chat":       # the Assistant is reserved: not ended from the web
                self._end()
            elif kind == "ws_msg":
                local = await self._await_local(frame["sid"])
                if local is not None:
                    await local.send_str(frame["data"])
                else:                                # no local socket came up: make the browser reconnect
                    await ws.send_json({"t": "ws_close", "sid": frame["sid"]})
            elif kind == "ws_close":
                await self._close_local(frame["sid"])
            elif kind == "run" and self.kind == "runner":
                await self._run(ws, frame)
        except Exception as exc:  # noqa: BLE001 - one bad frame must not drop the tunnel
            if kind == "http":
                await ws.send_json({"t": "http_res", "id": frame.get("id"), "status": 502,
                                    "headers": {}, "body": base64.b64encode(str(exc).encode()).decode()})

    async def _http(self, ws, http, f: dict) -> None:
        path = f["path"]
        if not path_allowed(path):
            return await self._reply(ws, f["id"], 404, {}, b"not found")
        body = base64.b64decode(f.get("body", ""))
        keep = {k: v for k, v in f.get("headers", {}).items() if k.lower() in ("content-type", "accept")}
        async with http.request(f["method"], self.local + path, data=body or None, headers=keep) as r:
            data = await r.content.read(MAX_BODY + 1)
            if len(data) > MAX_BODY:
                return await self._reply(ws, f["id"], 502, {}, b"response too large")
            ctype = r.headers.get("content-type", "")
            await self._reply(ws, f["id"], r.status, {"content-type": ctype}, data)

    @staticmethod
    async def _reply(ws, rid, status: int, headers: dict, data: bytes) -> None:
        await ws.send_json({"t": "http_res", "id": rid, "status": status, "headers": headers,
                            "body": base64.b64encode(data).decode()})

    async def _ws_open(self, ws, http, f: dict) -> None:
        sid = f["sid"]
        try:
            local = await http.ws_connect(self.local.replace("http", "ws", 1) + "/ws",
                                          max_msg_size=32 * 1024 * 1024)
        except Exception:                        # noqa: BLE001 - e.g. the local server is restarting
            # tell the browser, so it reconnects — otherwise its socket looks open and every message is lost
            await ws.send_json({"t": "ws_close", "sid": sid})
            return
        self.local_ws[sid] = local
        async for msg in local:
            if msg.type.name == "TEXT":
                await ws.send_json({"t": "ws_msg", "sid": sid, "data": msg.data})
        self.local_ws.pop(sid, None)
        await ws.send_json({"t": "ws_close", "sid": sid})

    async def _await_local(self, sid: str):
        for _ in range(50):                      # the browser may speak before the local socket is up
            local = self.local_ws.get(sid)
            if local is not None:
                return local
            await asyncio.sleep(0.1)
        return None

    async def _close_local(self, sid: str) -> None:
        local = self.local_ws.pop(sid, None)
        if local is not None:
            await local.close()

    async def _run(self, ws, f: dict) -> None:
        """An automation fired: run it headless (read-only unless the job says otherwise)."""
        from . import jobs
        job = {"name": f.get("name", "automation"), "prompt": f["prompt"], "cwd": self.cwd,
               "access": "full" if f.get("access") == "full" else "readonly",
               "model": str(f.get("model") or "")}
        loop = asyncio.get_running_loop()
        global RUNNING_JOBS
        RUNNING_JOBS += 1                        # the auto-updater never restarts the service under a job

        def progress(text: str) -> None:        # called from the job's thread; the page shows it live
            sent = asyncio.run_coroutine_threadsafe(ws.send_json({"t": "run_progress", "id": f["id"], "text": text}), loop)
            sent.add_done_callback(lambda fut: fut.exception())     # a dropped connection is not the job's problem
        try:
            ok, answer = await asyncio.wait_for(loop.run_in_executor(None, lambda: jobs.run_job(job, progress)), RUN_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - report failure to the relay instead of hanging
            ok, answer = False, f"run failed: {type(exc).__name__}: {exc}"
        finally:
            RUNNING_JOBS -= 1
        jobs.deliver(job, ok, answer)
        await ws.send_json({"t": "run_result", "id": f["id"], "ok": ok, "answer": answer[:20000]})


_lock_handle = None
RUNNING_JOBS = 0          # automations running in this process right now


def acquire_single_instance() -> bool:
    """One background service per machine: two would both take every automation."""
    global _lock_handle
    path = home_data_dir() / "remote.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)                        # msvcrt locks from the current position
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _lock_handle = handle                         # keep open: the lock lives as long as this process
    return True


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)


def log_file() -> Path:
    return home_data_dir() / "remote.log"


def ensure_streams() -> None:
    """Started without a console (pythonw, a scheduled task): there is no stdout/stderr, so anything
    that prints would crash. Send it to the log file instead."""
    if sys.stderr is None or sys.stdout is None:
        log_file().parent.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = open(log_file(), "a", buffering=1, encoding="utf-8")


def workspace_dir() -> Path:
    """Where the background service (and so every automation) works. A dedicated folder, not the home
    directory: macOS parks a background process that touches Documents/Desktop behind a privacy prompt
    nobody sees, and a read-only automation has no business scanning everything you own."""
    chosen = load_config().get("workdir")
    path = Path(chosen) if chosen else home_data_dir() / "remote-workspace"
    path.mkdir(parents=True, exist_ok=True)
    return path


SERVICE_ENV_EXTRA = ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy")


def service_env_file() -> Path:
    return home_data_dir() / "service.env"


def write_service_env() -> tuple[list[str], list[str]]:
    """A service started by systemd/launchd/Task Scheduler never sees the keys you export in your shell
    profile, so unattended runs could not use a cloud model. Record the ones your configured models need
    (and any proxy settings) in a private file hexiel loads at startup. Returns (captured, missing) names."""
    try:
        from .config import load_config
        profiles = load_config().models.values()
    except (Exception, SystemExit):
        profiles = []
    wanted = list(dict.fromkeys(p.api_key_env for p in profiles if getattr(p, "api_key_env", "")))
    captured = [name for name in wanted if os.environ.get(name)]
    missing = [name for name in wanted if not os.environ.get(name)]
    lines = [f"{name}={os.environ[name]}" for name in [*captured, *(n for n in SERVICE_ENV_EXTRA if os.environ.get(n))]]
    path = service_env_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + ("\n" if lines else ""))
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)        # holds API keys
    return captured, missing


def load_service_env() -> None:
    """Add the recorded keys to this process — never overriding anything already set."""
    try:
        for line in service_env_file().read_text().splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() and not name.startswith("#"):
                os.environ.setdefault(name.strip(), value)
    except OSError:
        pass


def _service_command() -> list[str]:
    exe = sys.executable
    if sys.platform == "win32":                    # no console window at every login
        windowless = Path(exe).with_name("pythonw.exe")
        exe = str(windowless) if windowless.exists() else exe
    return [exe, "-m", "hexiel", "remote", "run"]


def systemd_unit() -> str:
    exec_start = " ".join(f'"{a}"' if " " in a else a for a in _service_command())
    return ("[Unit]\nDescription=Hexiel Remote: keeps this machine connected to remote.hexiel.tech\n"
            "After=network-online.target\nWants=network-online.target\n\n"
            f"[Service]\nExecStart={exec_start}\nWorkingDirectory={workspace_dir()}\nRestart=always\nRestartSec=10\n\n"
            "[Install]\nWantedBy=default.target\n")


def launchd_plist() -> str:
    args = "".join(f"<string>{a}</string>" for a in _service_command())
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
            "<key>Label</key><string>tech.hexiel.remote</string>"
            f"<key>ProgramArguments</key><array>{args}</array>"
            f"<key>WorkingDirectory</key><string>{workspace_dir()}</string>"
            f"<key>StandardOutPath</key><string>{log_file()}</string>"
            f"<key>StandardErrorPath</key><string>{log_file()}</string>"
            "<key>RunAtLoad</key><true/><key>KeepAlive</key><true/></dict></plist>\n")


def _unit_path() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / "tech.hexiel.remote.plist"
    return Path.home() / ".config" / "systemd" / "user" / f"{SERVICE_NAME}.service"


def _env_note() -> str:
    captured, missing = write_service_env()
    note = f"\n  gave the service these keys from your environment: {', '.join(captured)}" if captured else ""
    if missing:
        note += (f"\n  ! not set in this shell, so unattended runs can't use those models: {', '.join(missing)} "
                 "— export them and run `hexiel remote install` again")
    return note


def install_service(workdir: str | None = None) -> str:
    """Keep this machine connected whenever it is on and you are logged in. Returns a status line."""
    cfg = load_config()
    if not cfg.get("device_token"):
        raise RuntimeError("not signed in — run `hexiel remote login` first")
    if workdir:
        folder = Path(workdir).expanduser().resolve()
        if not folder.is_dir():
            raise RuntimeError(f"{folder} is not a folder")
        save_config({**cfg, "workdir": str(folder)})
    if sys.platform == "win32":
        note = _env_note()
        cmd = subprocess.list2cmdline(_service_command())
        done = _run(["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/TN", "HexielRemote", "/TR", cmd])
        if done.returncode:
            raise RuntimeError(f"could not create the scheduled task: {done.stderr.strip() or done.stdout.strip()}")
        _run(["schtasks", "/Run", "/TN", "HexielRemote"])
        return "installed the HexielRemote scheduled task (starts at login) and started it" + note
    note = _env_note()
    path = _unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        log_file().parent.mkdir(parents=True, exist_ok=True)
        path.write_text(launchd_plist())
        domain = f"gui/{os.getuid()}"
        _run(["launchctl", "bootout", domain, str(path)])             # replace an older copy, if any
        done = _run(["launchctl", "bootstrap", domain, str(path)])
        if done.returncode:                                           # older macOS: the legacy verb
            done = _run(["launchctl", "load", "-w", str(path)])
        if done.returncode:
            raise RuntimeError(f"launchctl failed: {done.stderr.strip()}")
        return f"installed {path} and started it (starts at login)" + note
    if not shutil.which("systemctl"):
        raise RuntimeError("no systemd found — keep `hexiel remote run` running with your init system")
    path.write_text(systemd_unit())
    for step in (["daemon-reload"], ["enable", "--now", SERVICE_NAME]):
        done = _run(["systemctl", "--user", *step])
        if done.returncode:
            raise RuntimeError(f"systemctl {step[0]} failed: {done.stderr.strip()}")
    return (f"installed {path} and started it (starts at login). To also run while nobody is logged in: "
            "loginctl enable-linger $USER" + note)


def uninstall_service() -> str:
    service_env_file().unlink(missing_ok=True)             # it holds API keys
    if sys.platform == "win32":
        _run(["schtasks", "/Delete", "/F", "/TN", "HexielRemote"])
        return "removed the HexielRemote scheduled task"
    path = _unit_path()
    if sys.platform == "darwin":
        if _run(["launchctl", "bootout", f"gui/{os.getuid()}", str(path)]).returncode:
            _run(["launchctl", "unload", str(path)])
    elif shutil.which("systemctl"):
        _run(["systemctl", "--user", "disable", "--now", SERVICE_NAME])
    path.unlink(missing_ok=True)
    return "removed the background service"


def service_active() -> bool:
    try:
        if sys.platform == "win32":
            return _run(["schtasks", "/Query", "/TN", "HexielRemote"]).returncode == 0
        if sys.platform == "darwin":
            return _run(["launchctl", "list", "tech.hexiel.remote"]).returncode == 0
        return shutil.which("systemctl") is not None and \
            _run(["systemctl", "--user", "is-active", SERVICE_NAME]).stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def _service_names() -> tuple[list[str], list[str]]:
    """(stop command, start command) for the background service on this OS."""
    if sys.platform == "win32":
        return ["schtasks", "/End", "/TN", "HexielRemote"], ["schtasks", "/Run", "/TN", "HexielRemote"]
    if sys.platform == "darwin":
        return (["launchctl", "bootout", f"gui/{os.getuid()}", str(_unit_path())],
                ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(_unit_path())])
    return ["systemctl", "--user", "stop", SERVICE_NAME], ["systemctl", "--user", "start", SERVICE_NAME]


def pause_file() -> Path:
    return home_data_dir() / "remote.paused"            # written by versions before 0.4.7, which paused the service


def resume_service() -> None:
    marker = pause_file()
    if not marker.exists():
        return
    marker.unlink(missing_ok=True)
    start = _service_names()[1]
    if _run(start).returncode and sys.platform == "darwin":
        _run(["launchctl", "load", "-w", str(_unit_path())])


def resume_if_orphaned() -> None:
    """A chat from an older version paused the service and was killed without cleaning up: bring it back."""
    try:
        pid = int(pause_file().read_text().strip())
    except (OSError, ValueError):
        return
    try:
        os.kill(pid, 0)
        if pid != os.getpid():
            return                                            # that chat is still alive and owns the connection
    except PermissionError:
        return
    except OSError:
        pass
    resume_service()


def release_single_instance() -> None:
    global _lock_handle
    if _lock_handle is not None:
        try:
            _lock_handle.close()
        finally:
            _lock_handle = None


def relay_status(cfg: dict) -> dict | None:
    """What the relay sees of this machine ({online, runner, sessions, ...}); None if it could not be asked."""
    import httpx
    try:
        resp = httpx.get(cfg["relay"] + "/api/device/status", timeout=10,
                         headers={"Authorization": f"Bearer {cfg['device_token']}"})
        return resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError, KeyError):
        return None


def relay_says_online(cfg: dict) -> bool | None:
    """Ask the relay whether it sees this machine; None if it could not be asked."""
    status = relay_status(cfg)
    return None if status is None else bool(status.get("online"))


def is_service_invocation(cwd: str, port: int) -> bool:
    """`hexiel --serve --remote --port 8778 <workspace>` is how services installed before 0.4.7 start. They
    run the automation runner now, not a chat nobody can see."""
    try:
        return port == SERVICE_PORT and Path(cwd).resolve() == workspace_dir().resolve()
    except OSError:
        return False


async def serve_runner() -> None:
    """The background service (hexiel remote run): keep this machine reachable for automations, and host the
    reserved Assistant chat the phone app talks to. The Assistant is also open locally, at
    http://127.0.0.1:8778 (`hexiel remote assistant`), so it is never a chat you can't see."""
    cfg = load_config()
    if not cfg.get("device_token"):
        raise SystemExit("not signed in to Hexiel Remote — run:  hexiel remote login")
    waited = False
    while not acquire_single_instance():          # wait (quietly) instead of exiting into a restart loop
        if not waited:
            print("  remote: another background service holds this machine's automation connection — waiting",
                  file=sys.stderr)
            waited = True
        await asyncio.sleep(30)
    workdir = str(workspace_dir())
    os.chdir(workdir)
    tunnels = [Tunnel(cfg, "", workdir, None, kind="runner")]
    runner = None
    if cfg.get("assistant", "on") != "off":
        from aiohttp import web
        from .webui import make_app
        session = load_assistant(workdir)
        runner = web.AppRunner(make_app(session))
        await runner.setup()
        try:
            site = web.TCPSite(runner, "127.0.0.1", SERVICE_PORT)
            await site.start()
        except OSError:                           # the port is taken: any free one (`hexiel remote assistant` finds it)
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
        port = site._server.sockets[0].getsockname()[1]
        session.web_base = f"http://127.0.0.1:{port}"
        save_config({**load_config(), "assistant_url": session.web_base})
        helper = Tunnel(cfg, session.web_base, workdir, session, kind="assistant", ui="assistant")
        helper.sid = assistant_sid(cfg.get("device_id", ""))
        tunnels.append(helper)
    from . import updater
    assistant = tunnels[-1].session if runner is not None else None

    def idle() -> bool:
        if RUNNING_JOBS or (assistant is not None and chat_busy(assistant)):
            return False
        if assistant is not None:
            assistant.save()
        return True
    try:
        await asyncio.gather(*(t.run_forever() for t in tunnels),
                             updater.watch_async(idle, say=lambda m: print(f"  remote: {m}", file=sys.stderr)))
    finally:
        if runner is not None:
            await runner.cleanup()


async def serve_with_remote(session, host: str, port: int) -> None:
    """hexiel --serve --remote: this web console's chat, with remote control on from the start. It is one of
    your remote sessions; Ctrl+C ends both."""
    from aiohttp import web
    from . import remote_control
    from .webui import banner, make_app
    if not load_config().get("device_token"):
        raise SystemExit("not signed in to Hexiel Remote — run:  hexiel remote login")
    runner = web.AppRunner(make_app(session))
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    session.web_base = f"http://127.0.0.1:{port}"
    banner(host, port, session)
    loop = asyncio.get_running_loop()
    note = await loop.run_in_executor(None, lambda: remote_control.start(session, local_base=session.web_base,
                                                                         say=lambda m: print(f"  remote: {m}")))
    print(f"  {note}")
    try:
        await asyncio.Event().wait()
    finally:
        await loop.run_in_executor(None, lambda: remote_control.stop(session))
        await runner.cleanup()


def remote_cli(argv: list[str]) -> int:
    """hexiel remote login [--relay URL] | logout | status | sessions | install [--dir FOLDER] | uninstall | run
    | assistant [on|off]"""
    import getpass
    import platform
    cmd = argv[0] if argv else "status"
    cfg = load_config()
    if cmd == "login":
        relay = os.environ.get("HEXIEL_RELAY", cfg.get("relay", DEFAULT_RELAY))
        email = input("Hexiel Remote email: ").strip()
        password = getpass.getpass("Password: ")
        try:
            device = login(relay, email, password, platform.node() or "this machine")
        except (RuntimeError, OSError) as exc:
            print(exc)
            return 1
        print(f"signed in — this machine is device {device}.")
        # Being signed in is not being connected: something has to keep the connection open.
        keep = "n"
        if sys.stdin.isatty():
            keep = input("Keep it connected in the background whenever this computer is on, so automations "
                         "can run? [Y/n] ").strip().lower() or "y"
        if keep.startswith("y"):
            try:
                print(install_service())
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                print(f"could not set that up: {exc}\nRun it yourself with:  hexiel remote run")
                return 1
        else:
            print("Automations need the background service: hexiel remote install (or keep `hexiel remote run` going)")
        print("To drive a chat from remote.hexiel.tech, type /remote-control in it.")
        return 0
    if cmd == "assistant":
        if len(argv) > 1 and argv[1] in ("on", "off"):
            save_config({**cfg, "assistant": argv[1]})
            print(f"Assistant {argv[1]} — restart the background service to apply (hexiel remote install)")
            return 0
        if cfg.get("assistant") == "off":
            print("the Assistant is off — `hexiel remote assistant on` turns it on")
            return 0
        url = cfg.get("assistant_url") or f"http://127.0.0.1:{SERVICE_PORT}"
        print(f"the Assistant chat (what the Hexiel phone app talks to): {url}")
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
        return 0
    if cmd == "run":
        ensure_streams()
        try:
            asyncio.run(serve_runner())
        except KeyboardInterrupt:
            pass
        return 0
    if cmd == "install":
        workdir = argv[argv.index("--dir") + 1] if "--dir" in argv and argv.index("--dir") + 1 < len(argv) else None
        try:
            print(install_service(workdir))
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(exc)
            return 1
        return 0
    if cmd == "uninstall":
        print(uninstall_service())
        return 0
    if cmd == "logout":
        try:
            uninstall_service()
        except (OSError, subprocess.SubprocessError):
            pass
        config_file().unlink(missing_ok=True)
        print("signed out and stopped the background service (revoke the device on the account page too if it was lost)")
        return 0
    if not cfg.get("device_token"):
        print("hexiel remote: not signed in — run `hexiel remote login`")
        return 0
    status = relay_status(cfg)
    if cmd == "sessions":
        if status is None:
            print("hexiel remote: no answer from the relay")
            return 1
        print(format_sessions(status))
        return 0
    print(f"hexiel remote: signed in as device {cfg['device_id']} → {cfg['relay']}")
    print("  background service (automations): " + ("running" if service_active() else "NOT running — `hexiel remote install`"))
    if status is None:
        print("  relay: no answer to the status check")
    else:
        print("  relay sees the service: " + ("yes" if status.get("runner", status.get("online")) else
                                              "no (automations will queue)"))
        print(format_sessions(status))
        helper = next((s for s in status.get("sessions", []) if s.get("kind") == "assistant"), None)
        print("  Assistant (for the phone app): " + (("working" if helper.get("busy") else "ready")
                                                     + " — see it here with `hexiel remote assistant`" if helper else
                                                     "not connected" if cfg.get("assistant") != "off" else "off"))
    return 0


def format_sessions(status: dict) -> str:
    chats = [s for s in status.get("sessions", []) if s.get("kind") == "chat"]
    if not chats:
        return "  remote sessions: none — type /remote-control in a chat to drive it from remote.hexiel.tech"
    lines = [f"  remote sessions on this machine ({len(chats)}; at most {status.get('max_sessions', 3)} per account):"]
    for s in chats:
        where = {"terminal": "terminal", "web": "web console"}.get(s.get("ui", ""), "chat")
        lines.append(f"    • {s.get('title') or 'new chat'} — {where}, {s.get('cwd', '')}"
                     + (" (working)" if s.get("busy") else ""))
    return "\n".join(lines)
