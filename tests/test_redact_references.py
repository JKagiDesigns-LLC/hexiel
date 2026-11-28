"""Ticket c7dbef196c04: values that only REFER to a secret stay readable, and a write carrying a
redaction placeholder is refused, so a model can never copy <redacted> into a file."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import redact
from hexiel.config import ModelConfig, Settings
from hexiel.session import Session
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext, build_tools

MC = ModelConfig(name="t", provider="openai", model="m", base_url="http://x")

REFERENCES = [
    'printf \'%s\' "${NEXUS_PASSWORD:?NEXUS_PASSWORD required}" > /tmp/pw',
    'TOKEN="${GITLAB_TOKEN:-fallback-value}"',
    'args+=(-H "Authorization: Bearer $token")',
    "  --secret id=nexus_password,src=/tmp/ss_nexus_password \\",
    "password = os.environ['DB_PASSWORD']",
    "api_key = settings.api_key",
    "token = get_token(user)",
    'self.token=request.headers.get("x")',
    "auth_token: process.env.AUTH_TOKEN",
    "password: !vault |",
    "session_id = uuid.uuid4().hex",
    'kubectl --token "$(cat /run/secrets/k8s)" get pods',
]


def test_references_to_secrets_are_not_masked():
    for text in REFERENCES:
        assert redact.scrub(text) == text, (text, redact.scrub(text))


def test_literal_secrets_are_still_masked():
    for text, secret in [
        ('export GITHUB_TOKEN="Zx81bc7GHqq2"', "Zx81bc7GHqq2"),
        ("password: 'S3cr3t!Pass'", "S3cr3t!Pass"),  # pragma: allowlist secret (test fixture)
        ("NEXUS_PASSWORD=Hunter2Hunter2", "Hunter2Hunter2"),
        ("Authorization: Bearer a1b2c3d4e5f6g7h8i9j0", "a1b2c3d4e5f6g7h8i9j0"),
        ("--secret Swordfish99x", "Swordfish99x"),
    ]:
        assert secret not in redact.scrub(text), text


def _session(tmp_path):
    tools = [t for t in build_tools(Toolchain()) if t.name in ("bash", "write", "edit")]
    s = Session(MC, Settings(), str(tmp_path), tools, "sys")
    s.bind_tool_ctx(ToolContext(cwd=str(tmp_path), chain=Toolchain()))
    s.auto_approve = True
    return s


def _result(s):
    return [m for m in s.messages if m.get("role") == "tool"][-1]["content"]


def test_write_with_placeholder_is_refused(tmp_path):
    s = _session(tmp_path)
    target = tmp_path / "build.sh"
    target.write_text("PW=Hunter2Hunter2\n")
    s._execute_tool({"id": "c1", "name": "write",
                     "arguments": {"path": "build.sh", "content": "PW=<redacted>\necho hi\n"}})
    assert "Refused" in _result(s)
    assert target.read_text() == "PW=Hunter2Hunter2\n"


def test_edit_and_bash_with_new_placeholder_are_refused(tmp_path):
    s = _session(tmp_path)
    target = tmp_path / "build.sh"
    target.write_text("line one\n")
    s._execute_tool({"id": "c1", "name": "edit", "arguments": {
        "path": "build.sh", "old_string": "line one", "new_string": "line one\nPW=<redacted>"}})
    assert "Refused" in _result(s) and target.read_text() == "line one\n"
    s._execute_tool({"id": "c2", "name": "bash", "arguments": {
        "command": "echo 'PW=<redacted>' >> build.sh"}})
    assert "Refused" in _result(s) and target.read_text() == "line one\n"


def test_writes_without_new_placeholders_pass(tmp_path):
    s = _session(tmp_path)
    target = tmp_path / "doc.md"
    target.write_text("shown as <redacted> in the chat\n")
    s._execute_tool({"id": "c1", "name": "write", "arguments": {
        "path": "doc.md", "content": "shown as <redacted> in the chat\nmore\n"}})
    assert "Refused" not in _result(s) and target.read_text().endswith("more\n")
    s._execute_tool({"id": "c2", "name": "bash", "arguments": {"command": "grep -c 'redacted>' doc.md"}})
    assert "Refused" not in _result(s)


def test_guard_is_off_with_redaction_off(tmp_path):
    s = _session(tmp_path)
    s.settings.redact_secrets = "off"  # pragma: allowlist secret
    s._execute_tool({"id": "c1", "name": "write", "arguments": {"path": "x.txt", "content": "<redacted>"}})
    assert (tmp_path / "x.txt").read_text() == "<redacted>"
