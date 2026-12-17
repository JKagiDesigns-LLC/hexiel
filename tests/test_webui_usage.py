"""Tests for /api/usage: the live statistics behind the phone's pull-down panel — budgeted
account balances, the accounts hexiel is skipping right now, and the session's context use."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel.config import ModelConfig, Settings
from hexiel.session import Session
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext, build_tools
from hexiel.webui import make_app

aiohttp = pytest.importorskip("aiohttp")


@pytest.fixture()
def usage_app():
    tools = build_tools(Toolchain())
    ctx = ToolContext(cwd=str(Path(__file__).parent), chain=Toolchain())
    session = Session(
        ModelConfig(name="t", provider="openai", model="m", base_url="http://127.0.0.1:9/v1"),
        Settings(),
        cwd=str(Path(__file__).parent),
        tools=tools,
        system_prompt="t",
    )
    session.bind_tool_ctx(ctx)
    return make_app(session), session


async def _start_site(app):
    from aiohttp import web

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port


def _run(coro):
    return asyncio.run(coro)


def test_usage_lists_budgeted_accounts_and_skips(usage_app, monkeypatch):
    app, _ = usage_app
    row = {
        "account": "deepinfra",
        "usd": 29.4,
        "limit": 67.74,
        "pct": 43,
        "left": 38.34,
        "source": "provider",
        "renews": None,
        "today": 1.2,
        "per_day": 2.0,
        "limit_source": "plan",
        "purchased_left": None,
    }
    monkeypatch.setattr("hexiel.spend.snapshot", lambda s: [row])
    monkeypatch.setattr(
        "hexiel.availability.entries",
        lambda: {
            "ollama": {
                "until": 9999999999,
                "kind": "credit",
                "reason": "monthly usage limit",
                "at": 1,
            }
        },
    )

    async def run():
        async with aiohttp.ClientSession() as client:
            runner, port = await _start_site(app)
            try:
                async with client.get(f"http://127.0.0.1:{port}/api/usage") as resp:
                    assert resp.status == 200
                    return await resp.json()
            finally:
                await runner.cleanup()

    data = _run(run())
    acct = data["accounts"][0]
    assert acct["account"] == "deepinfra"
    assert acct["usd"] == 29.4 and acct["left"] == 38.34
    assert acct["label"] == "plan"
    assert acct["estimate"] is False
    assert data["skipped"] == [
        {"account": "ollama", "kind": "credit", "reason": "monthly usage limit", "until": 9999999999}
    ]
    ctx = data["session"]["context"]
    assert set(ctx) >= {"tokens", "window", "pct"}
    assert isinstance(data["now"], float)


def test_usage_is_empty_lists_not_an_error_when_nothing_is_budgeted(usage_app, monkeypatch):
    """A fresh install budgets nothing; the panel must draw an empty state, not a 500."""
    app, _ = usage_app
    monkeypatch.setattr("hexiel.spend.snapshot", lambda s: [])
    monkeypatch.setattr("hexiel.availability.entries", lambda: {})

    async def run():
        async with aiohttp.ClientSession() as client:
            runner, port = await _start_site(app)
            try:
                async with client.get(f"http://127.0.0.1:{port}/api/usage") as resp:
                    assert resp.status == 200
                    return await resp.json()
            finally:
                await runner.cleanup()

    data = _run(run())
    assert data["accounts"] == []
    assert data["skipped"] == []
    assert data["session"]["model"] == "t"
