"""A saved assistant message may carry `"tool_calls": null` (some servers stream
null tool_calls, other tools write it, a hand-edited chat can have it). `.get(k, [])`
only falls back when the KEY is absent, so history carrying an explicit null used to
raise TypeError: 'NoneType' object is not iterable — on every request, because token
accounting walks the whole history, and again when a resumed chat is repainted.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from hexiel import share
from hexiel.session import Session

# one assistant message with a tool call, one with an explicit null, one with none
WITH_NULL = [
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": "one moment", "tool_calls": None},
    {"role": "assistant", "content": "done"},
]


def test_token_accounting_survives_null_tool_calls():
    """session.py — runs on every request, so this crashed every turn once it was in history."""
    assert Session._msgs_tokens(WITH_NULL) > 0


def test_token_accounting_still_counts_real_tool_calls():
    calls = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "a", "name": "read", "arguments": {"path": "x.py"}}],
        }
    ]
    assert Session._msgs_tokens(calls) > Session._msgs_tokens(
        [{"role": "assistant", "content": ""}]
    )


def test_share_export_survives_null_tool_calls(tmp_path: Path):
    """share.py — /share folds tool calls; a null one must not stop the export."""

    class Held:
        pass

    s = Held()
    s.id = "abc123"
    s.cwd = str(tmp_path)
    s.messages = WITH_NULL
    path = share.export_html(s)
    assert path.exists()
    assert "one moment" in path.read_text()
