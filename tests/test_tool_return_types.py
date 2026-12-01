"""A tool (built-in or made with make_tool) that returns a bare string or None instead of a ToolResult
must not crash the turn: the session wraps it before hooks, digest and history see it."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel.config import ModelConfig, Settings
from hexiel.session import Session
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext, ToolDef

MC = ModelConfig(name="t", provider="openai", model="m", base_url="http://x")


@pytest.mark.parametrize("returned, want", [("plain text answer", "plain text answer"), (None, ""), (42, "42")])
def test_non_toolresult_return_is_wrapped(tmp_path, returned, want):
    tool = ToolDef("odd", "returns a non-ToolResult", {"type": "object", "properties": {}}, readonly=True,
                   run=lambda args, ctx: returned)
    s = Session(MC, Settings(), str(tmp_path), [tool], "sys")
    s.bind_tool_ctx(ToolContext(cwd=str(tmp_path), chain=Toolchain()))
    s.auto_approve = True
    s._execute_tool({"id": "c1", "name": "odd", "arguments": {}})
    msg = [m for m in s.messages if m.get("role") == "tool"][-1]
    assert want in msg["content"] and "internal error" not in msg["content"]
