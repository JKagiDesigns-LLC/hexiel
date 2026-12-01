"""Ticket evidence for 1.7.1: a millisecond-sized shell timeout no longer blocks a turn (85f292c1bddc), the
container tool covers docker, docker compose and podman with compose files placed correctly (1dcf5b607be3),
and a tool that returns a plain string or None no longer crashes the turn (17fe8e926d41).

    .venv/bin/python scripts/screenshot_171.py
    → /tmp/opencode/tickets/timeout-milliseconds.png, container-compose.png, tool-return-types.png
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["HEXIEL_NO_REPORTS"] = "1"
import hexiel  # noqa: E402
from hexiel import tools  # noqa: E402
from hexiel.tooling import ContainerRuntime, Toolchain, detect_toolchain  # noqa: E402
from screenshot_170 import _shot  # noqa: E402


def _wrap(text: str, indent: str = "  ") -> list[str]:
    return [indent + w for l in text.splitlines() for w in (textwrap.wrap(l, 110) or [""])]


def timeout_shot() -> None:
    lines = ["timeout the model sends  →  1.7.0 waited        →  1.7.1 waits", ""]
    for v in (120, 1800, 10_800, 120_000, 600_000):
        lines.append(f"  {v:>9}              →  {v:>9} s           →  {tools.tool_timeout(v, 120, tools.SHELL_TIMEOUT_CAP):>6.0f} s")
    lines += ["", "live: a command that never exits, timeout=10000 (10 s in milliseconds)", ""]
    with tempfile.TemporaryDirectory() as d:
        ctx = tools.ToolContext(cwd=d, chain=Toolchain())
        t0 = time.time()
        r = tools._run_shell({"command": "sleep 600", "timeout": 10_000}, ctx, ["/bin/bash", "-lc", "sleep 600"],
                             "/bin/bash")
        took = time.time() - t0
        task = next(t for t in tools._TASKS.values() if not t.done)
        tools._kill_tree(task.proc)
    lines += [f"  returned after {took:.1f} s (1.7.0: after 10 000 s ≈ 2.8 h)", "  tool result:", *_wrap(r.text, "    ")]
    _shot("timeout-milliseconds", f"hexiel {hexiel.__version__} — millisecond timeouts no longer block a turn", lines)


def container_shot() -> None:
    lines = []
    with tempfile.TemporaryDirectory() as d:
        Path(d, "compose.yml").write_text('services:\n  hello:\n    image: busybox:1.36\n    command: ["true"]\n')
        ctx = tools.ToolContext(cwd=d, chain=detect_toolchain(d))
        lines.append(f"detected: {ctx.chain.container.binary} + compose `{' '.join(ctx.chain.container.compose_command)}`")
        lines.append("")
        for a in ({"action": "compose", "compose_action": "config", "path": "compose.yml", "project": "evidence"},
                  {"action": "compose", "compose_action": "ps", "path": "compose.yml", "project": "evidence",
                   "services": ["hello"]}):
            r = tools._container(a, ctx)
            out = r.text.replace(d, "<project>").splitlines()
            lines += [f"container {a}", *["  " + l for l in out[:9]], f"  error: {r.is_error}", ""]
    tests = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_container_tool.py"], cwd=ROOT,
                           capture_output=True, text=True).stdout.strip().splitlines()
    lines += ["tests/test_container_tool.py (podman beside docker, podman-compose fallback, every compose action):",
              "  " + tests[-1]]
    _shot("container-compose", f"hexiel {hexiel.__version__} — docker, docker compose and podman", lines)


def return_types_shot() -> None:
    from hexiel.config import ModelConfig, Settings
    from hexiel.session import Session
    lines = ["a tool whose run() returns something other than a ToolResult:", ""]
    with tempfile.TemporaryDirectory() as d:
        for returned in ("plain text answer", None):
            tool = tools.ToolDef("odd", "x", {"type": "object", "properties": {}}, readonly=True,
                                 run=lambda a, c, v=returned: v)
            s = Session(ModelConfig(name="t", provider="openai", model="m", base_url="http://x"), Settings(), d,
                        [tool], "sys")
            s.bind_tool_ctx(tools.ToolContext(cwd=d, chain=Toolchain()))
            s.auto_approve = True
            s._execute_tool({"id": "c1", "name": "odd", "arguments": {}})
            got = [m for m in s.messages if m.get("role") == "tool"][-1]["content"]
            lines += [f"  returns {returned!r:22} →  tool message: {got.strip()[:60]!r}  (turn continues)"]
    _shot("tool-return-types", f"hexiel {hexiel.__version__} — str / None tool results are wrapped", lines)


if __name__ == "__main__":
    timeout_shot()
    container_shot()
    return_types_shot()
