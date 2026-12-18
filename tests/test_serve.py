"""The `serve` tool: a local web server for a folder, a site or a report.

Every test starts and stops a real server on a real port, because the thing that can go wrong here (a path
escaping the served folder, a port left listening) is not visible in a mocked socket.
"""

from __future__ import annotations

import urllib.error
import urllib.request
from pathlib import Path

import pytest

from hexiel import serve
from hexiel.tools import Toolchain, ToolContext


@pytest.fixture
def ctx(tmp_path):
    (tmp_path / "index.html").write_text("<h1>hello</h1>")
    (tmp_path / "notes.txt").write_text("nested file ok")
    (tmp_path / "deep").mkdir()
    (tmp_path / "deep" / "page.html").write_text("<p>deep</p>")
    c = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    yield c
    serve.stop_all()


def _get(port: int, path: str, timeout: int = 5) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return r.read().decode()


def _port(result_text: str) -> int:
    return int(result_text.split("127.0.0.1:")[1].split("/")[0])


def test_start_serves_the_folder_and_defaults_to_this_machine_only(ctx):
    result = serve.run({"op": "start", "path": ctx.cwd}, ctx)
    assert not result.is_error
    assert "127.0.0.1" in result.text, "the default must be loopback, never the network"
    assert "lan=true" in result.text, "the text says how to reach it from other devices"
    assert _get(_port(result.text), "/") == "<h1>hello</h1>"
    assert _get(_port(result.text), "/notes.txt") == "nested file ok"


def test_it_serves_subfolders(ctx):
    port = _port(serve.run({"op": "start", "path": ctx.cwd}, ctx).text)
    assert _get(port, "/deep/page.html") == "<p>deep</p>"


def test_a_request_cannot_escape_the_served_folder(ctx):
    """The one thing a static server must never do. Each of these is a real attempt, not a unit-level mock."""
    port = _port(serve.run({"op": "start", "path": ctx.cwd}, ctx).text)
    secret = Path(ctx.cwd).parent / "outside-the-serve-root.txt"
    secret.write_text("MUST NOT BE SERVED")
    for attack in (
        "/../../../etc/passwd",
        "/..%2f..%2fetc%2fpasswd",
        "/%2e%2e/%2e%2e/etc/passwd",
    ):
        with pytest.raises(urllib.error.HTTPError):
            _get(port, attack)
    assert "MUST NOT" not in _get(port, "/notes.txt")


def test_a_missing_file_is_a_404_not_a_crash(ctx):
    port = _port(serve.run({"op": "start", "path": ctx.cwd}, ctx).text)
    with pytest.raises(urllib.error.HTTPError) as err:
        _get(port, "/nope.txt")
    assert err.value.code == 404


def test_listing_shows_what_is_running(ctx):
    port = _port(serve.run({"op": "start", "path": ctx.cwd}, ctx).text)
    listing = serve.run({"op": "list"}, ctx).text
    assert (
        str(port) in listing and "notes.txt" not in listing
    )  # the port and folder, not the files
    assert Path(ctx.cwd).name in listing


def test_stop_closes_the_port_and_says_what_it_stopped(ctx):
    port = _port(serve.run({"op": "start", "path": ctx.cwd}, ctx).text)
    stopped = serve.run({"op": "stop", "port": port}, ctx).text
    assert "stopped" in stopped and str(port) in stopped
    assert port not in serve._servers
    with pytest.raises(urllib.error.URLError):
        _get(port, "/", timeout=3)


def test_stopping_a_port_that_is_not_serving_says_so_rather_than_raising(ctx):
    result = serve.run({"op": "stop", "port": 9}, ctx)
    assert (
        result.is_error
    )  # stopping nothing is a caller mistake, and it is reported as one
    assert "nothing is being served" in result.text


def test_the_number_of_servers_is_bounded(ctx):
    """A model that keeps calling start must not leave a hundred ports listening."""
    started = [
        serve.run({"op": "start", "path": ctx.cwd}, ctx)
        for _ in range(serve.MAX_SERVERS + 3)
    ]
    assert len(serve._servers) <= serve.MAX_SERVERS
    assert "already serving" in started[-1].text
    assert started[-1].text.count("ports") == 1


def test_a_folder_that_does_not_exist_is_refused(ctx):
    result = serve.run(
        {"op": "start", "path": str(Path(ctx.cwd) / "no-such-folder")}, ctx
    )
    assert (
        result.is_error
    )  # refused with a reason, and (importantly) without an exception escaping
    assert "not a folder" in result.text.lower()
    assert not serve._servers


def test_a_file_instead_of_a_folder_is_refused(ctx):
    result = serve.run({"op": "start", "path": str(Path(ctx.cwd) / "notes.txt")}, ctx)
    assert "not a folder" in result.text.lower()
    assert not serve._servers


def test_known_op_is_validated(ctx):
    assert serve.run({"op": "explode"}, ctx).is_error


def test_the_tool_is_read_only_so_it_never_asks_for_approval():
    """Starting a server on loopback changes nothing on disk; the LAN case is the caller's explicit choice."""
    tool = serve.tool_def()
    assert tool.readonly is True
    assert tool.name == "serve"


def test_a_secret_file_inside_the_served_folder_is_not_served(ctx):
    """A folder shared on the LAN is readable by anyone on it, and these files hold that network's keys."""
    from hexiel.serve import SECRET_EXTS

    for name in (".env", "server.pem", "id_rsa"):
        (Path(ctx.cwd) / name).write_text("must-not-leak")
    port = _port(serve.run({"op": "start", "path": ctx.cwd}, ctx).text)
    for name in (".env", "server.pem", "id_rsa"):
        # .env matters most: Path(".env").suffix is "" so a suffix-only rule would serve it
        assert Path(ctx.cwd, name).suffix.lower() in SECRET_EXTS or name in serve.SECRET_NAMES
        with pytest.raises(urllib.error.HTTPError) as err:
            _get(port, f"/{name}")
        assert err.value.code == 403, f"{name} must be forbidden, not served"
    # the ordinary files beside them are still served, so the rule is narrow
    assert _get(port, "/notes.txt") == "nested file ok"


def test_the_server_only_answers_get(ctx):
    """It is a read-only preview: a write verb must not reach the handler at all."""
    port = _port(serve.run({"op": "start", "path": ctx.cwd}, ctx).text)
    req = urllib.request.Request(f"http://127.0.0.1:{port}/notes.txt", method="DELETE")
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 405


def test_the_lan_bind_is_opt_in_only(ctx):
    """The default must be loopback: an accidental LAN preview would expose the folder with no auth."""
    loopback = serve.run({"op": "start", "path": ctx.cwd}, ctx)
    assert "127.0.0.1" in loopback.text and "0.0.0.0" not in loopback.text
    assert "this machine only" in loopback.text


def test_lan_false_as_a_string_does_not_expose_the_folder(ctx):
    """bool("false") is True: a model sending lan="false" must not bind 0.0.0.0."""
    started = serve.run({"op": "start", "path": ctx.cwd, "lan": "false"}, ctx)
    assert "0.0.0.0" not in started.text, "a string 'false' means loopback only"
    assert "127.0.0.1" in started.text
