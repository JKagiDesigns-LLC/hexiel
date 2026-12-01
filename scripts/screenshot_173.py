"""Ticket evidence for 1.7.3 (e8b5fc3a873b): hexiel installs new releases itself and restarts into them while idle.

    .venv/bin/python scripts/screenshot_173.py   → /tmp/opencode/tickets/auto-update.png
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hexiel  # noqa: E402
from screenshot_170 import _shot  # noqa: E402

tests = subprocess.run([sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider", "tests/test_auto_update.py"],
                       cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
lines = ["every 15 min:  a new release on GitLab/PyPI is installed in the background (one process at a time;",
         "               a failed install, e.g. local changes in a git checkout, waits 6 h before retrying)",
         "every minute:  the code on disk is compared with the running version; when it is newer and the",
         "               process is idle, it restarts into it and resumes the chat", "",
         "  TUI          idle = no turn, no dialog, empty prompt, for a full minute (it says so first)",
         "  web UI       idle = no turn running; the page reconnects to the same chat",
         "  remote run   idle = no automation running and the Assistant not working", "",
         "off switch:    auto_update = \"off\" in ~/.config/hexiel/config.toml (or HEXIEL_NO_AUTO_UPDATE=1)", "",
         "tests/test_auto_update.py:"]
lines += ["  " + l.split("::")[-1] for l in tests if "PASSED" in l or "FAILED" in l]
lines.append("  " + tests[-1].strip("= "))
_shot("auto-update", f"hexiel {hexiel.__version__} — updates install themselves and restart while idle", lines)
