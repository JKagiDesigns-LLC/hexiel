"""Screenshots for /sidequest and the commit approval preview (tickets + website).

    .venv/bin/python scripts/screenshot_whatsnew.py [output-dir]
    → sidequest.png, commit-preview.png

An isolated demo HOME/project is used, so no real path or chat is captured.
Needs `magick` on PATH to rasterise Textual's SVG export."""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/opencode/tickets").resolve()

# ---- isolated demo environment: must be set before hexiel is imported
DEMO = Path(tempfile.mkdtemp(prefix="hexiel-whatsnew-"))
HOME = DEMO / "home"
PROJECT = HOME / "code" / "storefront"
os.environ.update(HOME=str(HOME), HEXIEL_HOME=str(HOME / ".config/hexiel"),
                  HEXIEL_DATA=str(HOME / ".local/share/hexiel"), HEXIEL_NO_UPDATE_CHECK="1",
                  HEXIEL_NO_REPORTS="1", HEXIEL_CLOUD_PROBE="off", HEXIEL_EMBED="off")
(HOME / ".config/hexiel").mkdir(parents=True)
(HOME / ".config/hexiel" / "config.toml").write_text('''default = "local"

[settings]
auto_approve = false
compact_threshold = 0.82

[models.local]
provider = "openai"
base_url = "http://127.0.0.1:9/v1"
model = "qwen3.6:35b-a3b-coding"
context_window = 65536
max_output_tokens = 8192
''')
(PROJECT / "src" / "auth").mkdir(parents=True)
(PROJECT / "src" / "auth" / "session.py").write_text("def expired(token):\n    return False\n")
(PROJECT / ".git").mkdir()                       # the TUI sidebar shows the current branch
(PROJECT / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
os.chdir(PROJECT)
sys.path.insert(0, str(REPO))

from hexiel import commitview               # noqa: E402
from hexiel.config import load_config       # noqa: E402
from hexiel.session import Session          # noqa: E402
from hexiel.tui import ApproveScreen, HexielTUI  # noqa: E402


def _session(messages: list[dict] | None = None) -> Session:
    cfg = load_config()
    s = Session(cfg.model(), cfg.settings, str(PROJECT), [], "demo")
    s.messages = [dict(m) for m in (messages or [])]
    return s


def _png(svg: Path, name: str) -> None:
    png = OUT / f"{name}.png"
    subprocess.run(["magick", "-density", "144", str(svg), "-background", "#12141a",
                    "-resize", "1440x", str(png)], check=True, timeout=120)
    svg.unlink(missing_ok=True)          # only the raster is meant to be shipped
    print(png)


MAIN = [
    {"role": "user", "content": "the login page accepts expired sessions — find out why and fix it"},
    {"role": "assistant", "content": "Found it: `expired()` is a stub that always returns `False`, so the guard "
                                     "never redirects. Decoding the token's `exp` claim fixes it, and the login "
                                     "tests now pass."},
]


def sidequest_shot() -> None:
    """The detour: a fresh context, the SIDEQUEST tag, and the way back."""
    import hexiel.main as main_mod
    saved = main_mod.build_session
    main_mod.build_session = lambda *a, **k: _session()      # no MCP/config work for a screenshot
    try:
        app = HexielTUI(_session(MAIN), [], set())

        async def go():
            async with app.run_test(size=(120, 34)) as pilot:
                await pilot.pause(0.4)
                app.cmd_sidequest("")
                await pilot.pause(0.4)
                # a plausible quick detour, rendered without calling a model
                from textual.widgets import Markdown
                app.add_user_msg("sidequest: how do I squash the last four commits?")
                app.chat.mount(Markdown("Interactive rebase: run `git rebase -i HEAD~4`, keep the oldest commit "
                                        "as `pick`, change the other three to `squash`, then write one message. "
                                        "Want me to walk through the editor screen?", classes="assistant-msg"))
                await pilot.pause(0.4)
                svg = OUT / "sidequest.svg"
                svg.write_text(app.export_screenshot())
                return svg
        _png(asyncio.run(go()), "sidequest")
    finally:
        main_mod.build_session = saved


def _git(*args: str) -> None:
    subprocess.run(["git", "-C", str(PROJECT), "-c", "user.email=demo@hexiel.tech", "-c", "user.name=demo", *args],
                   check=True, capture_output=True)


def commit_shot() -> None:
    """The approval: real files and stat from git, expanded to the staged diff with `d`."""
    _git("init", "-q", "-b", "main")
    _git("add", "-A")
    _git("commit", "-qm", "initial session guard")
    (PROJECT / "src" / "auth" / "session.py").write_text(
        "import time\n\n\ndef expired(token):\n    return token.exp < time.time()\n")
    (PROJECT / "tests").mkdir(exist_ok=True)
    (PROJECT / "tests" / "test_session.py").write_text(
        "from src.auth.session import expired\n\n\ndef test_expired():\n    assert expired(type('T', (), {'exp': 0}))\n")
    (PROJECT / "notes.txt").write_text("scratch notes, not meant to be committed\n")
    _git("add", "src/auth/session.py", "tests/test_session.py")

    info = commitview.summary("bash", {"command": "git commit -m 'fix: reject expired sessions'"}, str(PROJECT))
    preview = (commitview.headline(info, max_files=12).replace(str(PROJECT), "~/code/storefront")
               + "\n\n" + '{\n  "command": "git commit -m \\"fix: reject expired sessions\\""\n}')
    screen = ApproveScreen("bash", preview, "Bash(git commit:*)", diff=commitview.diff_panel(info))

    app = HexielTUI(_session(), [], set())

    async def go():
        async with app.run_test(size=(112, 36)) as pilot:
            await pilot.pause(0.3)
            app.push_screen(screen)
            await pilot.pause(0.5)
            summary = OUT / "commit-preview.svg"
            summary.write_text(app.export_screenshot())
            await pilot.press("d")
            await pilot.pause(0.4)
            diff = OUT / "commit-diff.svg"
            diff.write_text(app.export_screenshot())
            return summary, diff
    summary, diff = asyncio.run(go())
    _png(summary, "commit-preview")
    _png(diff, "commit-diff")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    sidequest_shot()
    commit_shot()
