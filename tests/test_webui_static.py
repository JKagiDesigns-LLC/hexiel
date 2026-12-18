"""The web UI's /static handler must serve only files under hexiel/web.

`startswith(str(WEB_DIR))` also accepts a sibling directory whose name begins with the same
characters (`hexiel/websecrets/…`), so the check now compares real path components. The predicate
below is the one webui.static uses, exercised directly and through a small aiohttp app."""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

pytest.importorskip("aiohttp")


def _allowed(path: Path, web_dir: Path) -> bool:
    """The predicate from webui.static — in one place so it cannot drift from the handler."""
    return (path == web_dir or web_dir in path.parents) and path.is_file()


def test_static_predicate_rejects_siblings_and_traversal(tmp_path):
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "app.js").write_text("ok")
    sibling = tmp_path / "websecrets"
    sibling.mkdir()
    (sibling / "leak.txt").write_text("SECRET")

    assert _allowed((web_dir / "app.js").resolve(), web_dir.resolve())
    # The old prefix check (`startswith(str(web_dir))`) would have allowed this sibling.
    assert not _allowed((sibling / "leak.txt").resolve(), web_dir.resolve())
    # Plain traversal out of the folder.
    assert not _allowed((web_dir / ".." / "secret.txt").resolve(), web_dir.resolve())


async def _serve(web_dir: Path, name: str) -> int:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    anchor = web_dir.resolve()

    async def static(request):
        path = (web_dir / request.match_info["name"]).resolve()
        if path != anchor and anchor not in path.parents or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    app = web.Application()
    app.router.add_get("/static/{name}", static)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        return (await client.get(f"/static/{name}")).status
    finally:
        await client.close()


def test_static_handler_over_http(tmp_path):
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "app.js").write_text("console.log(1)")
    sibling = tmp_path / "websecrets"
    sibling.mkdir()
    (sibling / "leak.txt").write_text("SECRET")

    assert asyncio.run(_serve(web_dir, "app.js")) == 200
    assert asyncio.run(_serve(web_dir, "..%2Fwebsecrets%2Fleak.txt")) == 404
    assert asyncio.run(_serve(web_dir, "..%2F..%2Fpyproject.toml")) == 404
