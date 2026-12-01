"""Ask the person for a password a command needs — sudo first, also ssh and git (ticket 55b991e6273d).

A model's shell command has no terminal (it runs in its own session), so `sudo` used to fail with
"a terminal is required" and an ssh password prompt hung until the timeout. While a foreground
command runs, hexiel now puts an askpass helper in front of it:

  - a `sudo` shim on PATH that adds `-A`, so sudo asks the helper (SUDO_ASKPASS) for its password
  - SSH_ASKPASS / GIT_ASKPASS pointing at the same helper (only when the person hasn't set their own)

The helper connects to a Unix socket in a private (0700) directory, hexiel shows a masked input in
its UI, and the typed text goes back over that socket to sudo/ssh/git ONLY: it never appears in
the command's output, the chat, the saved session, logs or error reports. The model is told that
a password was asked for, never what it was.

A sudo password is kept in memory for the session so the next sudo doesn't ask again, but it is
offered at most once per command: if sudo asks a second time it was wrong, the cached copy is
dropped and the person is asked (repeated wrong answers can lock an account via faillock).
"""

from __future__ import annotations

import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Self

_HELPER = """#!{python} -I
import socket, sys
prompt = " ".join(sys.argv[1:]).strip() or "Password:"
try:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect({sock!r})
    s.sendall(prompt.encode("utf-8", "replace")[:500].replace(b"\\n", b" ") + b"\\n")
    data = b""
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
except OSError:
    sys.exit(1)
if not data.startswith(b"+"):
    sys.exit(1)
sys.stdout.write(data[1:].decode("utf-8", "replace") + "\\n")
"""

# -S (stdin), -A (already askpass), -n (non-interactive) and the info-only flags keep sudo as typed.
_SUDO_SHIM = """#!/bin/sh
for a in "$@"; do
  case "$a" in
    -S|--stdin|-A|--askpass|-n|--non-interactive|-V|--version|-h|--help|-k|-K|--reset-timestamp|--remove-timestamp) exec {sudo} "$@" ;;
    -*) ;;
    *) break ;;
  esac
done
exec {sudo} -A "$@"
"""


PROMPT_TIMEOUT = 600   # an unanswered password prompt gives up after this (the person is away): never wait all night


def _is_sudo_prompt(prompt: str) -> bool:
    return "[sudo]" in prompt or prompt.lower().startswith("password for ") or "sudo" in prompt.lower()


class Askpass:
    """Context manager around one foreground command. `ask(prompt) -> str | None` shows the masked
    input (None = the person cancelled); `cache` is the session's dict of remembered sudo passwords."""

    def __init__(self, ask, cache: dict | None = None, stop=None) -> None:
        self.ask = ask
        self.cache = cache if cache is not None else {}
        self.stop = stop
        self.prompts: list[str] = []       # what was asked (shown to the model; never the answers)
        self.declined = False
        self._waited = 0.0                 # finished waits for the person (see `waited`)
        self._asking_since: float | None = None
        self.unanswered = False            # the prompt timed out with nobody there
        self.gone = threading.Event()      # the command finished or was parked: an open prompt gives up
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()
        self._dir: str | None = None
        self._server: socket.socket | None = None

    @property
    def waited(self) -> float:
        """Seconds spent waiting for the person, INCLUDING a prompt open right now — it is added to the command's
        timeout, so a person still typing never sees their command parked under the dialog."""
        since = self._asking_since
        return self._waited + (time.time() - since if since is not None else 0.0)

    # ------------------------------------------------------------------ lifecycle

    def __enter__(self) -> Self:
        self._dir = tempfile.mkdtemp(prefix="hexiel-askpass-")      # mkdtemp is 0700: only this user
        sock_path = os.path.join(self._dir, "s")
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(sock_path)
        self._server.listen(4)
        self._server.settimeout(0.25)
        helper = Path(self._dir, "askpass")
        helper.write_text(_HELPER.format(python=sys.executable, sock=sock_path))
        helper.chmod(0o700)
        bindir = Path(self._dir, "bin")
        bindir.mkdir()
        real_sudo = shutil.which("sudo")
        if real_sudo:
            shim = bindir / "sudo"
            shim.write_text(_SUDO_SHIM.format(sudo=_sh_quote(real_sudo)))
            shim.chmod(0o700)
        self._helper, self._bindir = str(helper), str(bindir)
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True, name="hexiel-askpass")
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.gone.set()                    # an unanswered prompt closes; the helper gets "no password"
        self._closing.set()
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
        self._thread.join(timeout=1)
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)

    def env(self, base: dict | None = None) -> dict:
        env = dict(os.environ if base is None else base)
        env["PATH"] = self._bindir + os.pathsep + env.get("PATH", "")
        env["SUDO_ASKPASS"] = self._helper
        if not env.get("SSH_ASKPASS"):
            env["SSH_ASKPASS"] = self._helper
            env.setdefault("SSH_ASKPASS_REQUIRE", "force")      # no terminal and maybe no DISPLAY: use it anyway
        if not env.get("GIT_ASKPASS") and env.get("GIT_TERMINAL_PROMPT") != "0":
            env["GIT_ASKPASS"] = self._helper
        return env

    # ------------------------------------------------------------------ serving

    def _serve(self) -> None:
        while not self._closing.is_set():
            try:
                conn, _ = self._server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(5)
                    prompt = _readline(conn)
                    conn.settimeout(None)
                    answer = self._answer(prompt)
                    conn.sendall(b"+" + answer.encode("utf-8") if answer else b"-")
                except OSError:
                    continue

    def _answer(self, prompt: str) -> str | None:
        with self._lock:
            key = prompt.strip()
            self.prompts.append(key)
            self._seen[key] = self._seen.get(key, 0) + 1
            if self.declined or (self.stop is not None and self.stop.is_set()):
                return None
            sudo = _is_sudo_prompt(key)
            if sudo and self._seen[key] == 1 and self.cache.get(key):
                return self.cache[key]                   # remembered from earlier in this session: offered once
            if self._seen[key] > 1:
                self.cache.pop(key, None)                # asked again: what we gave was wrong
            started = time.time()
            self._asking_since = started
            try:
                answer = self.ask(key + (" (that was not accepted — try again)" if self._seen[key] > 1 else ""))
            except Exception:  # noqa: BLE001 - a broken UI must fail the prompt, not hang the command
                answer = None
            finally:
                self._asking_since = None
                self._waited += time.time() - started
            if not answer and time.time() - started >= PROMPT_TIMEOUT - 1:
                self.unanswered = True
            if not answer:
                self.declined = True
                return None
            if sudo:
                self.cache[key] = answer
            return answer

    # ------------------------------------------------------------------ for the model

    def note(self) -> str:
        """One line for the tool result: that a password was asked for, never what it was."""
        if not self.prompts:
            return ""
        asked = "; ".join(dict.fromkeys(p[:80] for p in self.prompts))
        if self.unanswered:
            return (f"\n[hexiel asked the user for a password ({asked}) and nobody answered within "
                    f"{PROMPT_TIMEOUT // 60} minutes, so the command got none. The user is probably away: do not retry "
                    "it; continue with work that needs no password, or end your turn and say what needs their password.]")
        if self.declined:
            return (f"\n[hexiel asked the user for a password ({asked}) and they cancelled. Do not retry the "
                    "command; ask the user how they want to proceed.]")
        return (f"\n[hexiel asked the user for a password ({asked}); it was passed to the command directly "
                "and is not visible to you.]")


def _readline(conn: socket.socket) -> str:
    data = b""
    while b"\n" not in data and len(data) < 1024:
        chunk = conn.recv(1024)
        if not chunk:
            break
        data += chunk
    return data.split(b"\n", 1)[0].decode("utf-8", "replace")


def _sh_quote(path: str) -> str:
    return "'" + path.replace("'", "'\\''") + "'"


def available() -> bool:
    return os.name != "nt" and hasattr(socket, "AF_UNIX")
