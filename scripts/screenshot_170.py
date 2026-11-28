"""Ticket evidence for 1.7.0: redaction no longer rewrites code that only names a secret, a write carrying a
<redacted> placeholder is refused (c7dbef196c04), and a command that needs a sudo password asks in a masked
dialog and continues (55b991e6273d).

    .venv/bin/python scripts/screenshot_170.py OLD_REDACT_PY   (redact.py from 1.6.1, for the before column)
    → /tmp/opencode/tickets/redaction-references.png, redaction-write-guard.png, sudo-password-dialog.png
"""
import asyncio
import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["HEXIEL_NO_REPORTS"] = "1"
import hexiel  # noqa: E402
from hexiel import redact  # noqa: E402
from screenshot_0810 import OUT, _terminal_svg  # noqa: E402

SAMPLES = [
    'printf \'%s\' "${NEXUS_PASSWORD:?NEXUS_PASSWORD required}" > /tmp/pw',
    'args+=(-H "Authorization: Bearer $token")',
    "--secret id=nexus_password,src=/tmp/ss_nexus_password",
    "password = os.environ['DB_PASSWORD']",
    "api_key = settings.api_key",
    "auth_token: process.env.AUTH_TOKEN",
]
REAL = ["NEXUS_PASSWORD=Hunter2Hunter2", "Authorization: Bearer a1b2c3d4e5f6g7h8i9j0"]  # pragma: allowlist secret


def _png(svg: Path, name: str) -> None:
    png = OUT / f"{name}.png"
    subprocess.run(["magick", "-density", "144", str(svg), "-background", "#12141a", "-resize", "1440x", str(png)],
                   check=True)
    print(png)


def _shot(name: str, title: str, lines: list[str]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    svg = OUT / f"{name}.svg"
    _terminal_svg(title, lines, svg)
    _png(svg, name)


def references_shot(old_path: str) -> None:
    spec = importlib.util.spec_from_file_location("redact_old", old_path)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    lines = ["code that only NAMES a secret — what the model is shown", ""]
    for s in SAMPLES:
        lines += [f"  1.6.1  {old.scrub(s)}", f"  {hexiel.__version__}  {redact.scrub(s)}", ""]
    lines += ["real secrets are still hidden:", ""]
    lines += [f"  {hexiel.__version__}  {redact.scrub(s)}" for s in REAL]
    _shot("redaction-references", f"hexiel {hexiel.__version__} — redaction keeps references readable", lines)


def guard_shot() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
    from test_redact_references import _session
    with tempfile.TemporaryDirectory() as d:
        s = _session(Path(d))
        (Path(d) / "build.sh").write_text('printf "%s" "${NEXUS_PASSWORD:?required}" > /tmp/pw\n')
        before = (Path(d) / "build.sh").read_text().rstrip()
        s._execute_tool({"id": "c1", "name": "write", "arguments": {
            "path": "build.sh", "content": 'printf "%s" "${NEXUS_PASSWORD:<redacted>}" > /tmp/pw\n'}})
        reply = [m for m in s.messages if m.get("role") == "tool"][-1]["content"]
        after = (Path(d) / "build.sh").read_text().rstrip()
    import textwrap
    lines = ["the model tries to write masked text back into build.sh:", "",
             '  write build.sh  ←  printf "%s" "${NEXUS_PASSWORD:<redacted>}" > /tmp/pw', "",
             "tool result the model gets:", *["  " + l for l in textwrap.wrap(reply, 110)], "",
             f"build.sh before:  {before}", f"build.sh after:   {after}   (unchanged)"]
    _shot("redaction-write-guard", f"hexiel {hexiel.__version__} — a <redacted> placeholder is never written",
          lines)


def dialog_shot() -> None:
    from textual.app import App

    from hexiel.tui import SecretScreen

    class Host(App):
        CSS = "Screen { background: #12141a; }"

        def on_mount(self):
            self.push_screen(SecretScreen("[sudo] password for josh:", "sudo pacman -S --needed ripgrep"))

    async def go():
        app = Host()
        async with app.run_test(size=(100, 22)) as pilot:
            await pilot.pause()
            await pilot.press(*"hunter22")
            await pilot.pause()
            svg = OUT / "sudo-password-dialog.svg"
            svg.write_text(app.export_screenshot())
            return svg
    OUT.mkdir(parents=True, exist_ok=True)
    _png(asyncio.run(go()), "sudo-password-dialog")


def sudo_flow_shot() -> None:
    """The end-to-end run behind the dialog: a sudo stand-in that, like sudo -A, calls $SUDO_ASKPASS."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
    import test_askpass as t
    with tempfile.TemporaryDirectory() as d:
        bindir = Path(d, "fakebin")
        bindir.mkdir()
        (bindir / "sudo").write_text(t.FAKE_SUDO)
        (bindir / "sudo").chmod(0o755 | stat.S_IXUSR)
        os.environ["PATH"] = f"{bindir}{os.pathsep}{os.environ['PATH']}"
        s, asked = t._session(Path(d), [t.PW])
        s._execute_tool({"id": "c1", "name": "bash", "arguments": {"command": "sudo -u root whoami"}})
        out = [m for m in s.messages if m.get("role") == "tool"][-1]["content"]
    lines = ["model runs:  sudo -u root whoami", "", f"hexiel shows the masked dialog for:  {asked[0]}",
             "user types the password, presses Enter", "", "tool result the model gets:",
             *["  " + w for l in out.splitlines() for w in (__import__("textwrap").wrap(l, 110) or [""])], "",
             f"password present anywhere in the chat history: {t.PW in str(s.messages)}"]
    _shot("sudo-password-flow", f"hexiel {hexiel.__version__} — sudo asks the user, then continues", lines)


if __name__ == "__main__":
    references_shot(sys.argv[1])
    guard_shot()
    dialog_shot()
    sudo_flow_shot()
