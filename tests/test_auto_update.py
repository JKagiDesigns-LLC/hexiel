"""auto_update: install a newer release once (one process at a time, failures back off) and restart only when idle."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import updater


@pytest.fixture(autouse=True)
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "home_data_dir", lambda: tmp_path)
    monkeypatch.delenv("HEXIEL_NO_AUTO_UPDATE", raising=False)
    monkeypatch.delenv("HEXIEL_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(updater, "__version__", "1.7.1")


def test_stale_compares_the_code_on_disk_with_the_running_version(monkeypatch):
    monkeypatch.setattr(updater, "_installed_version", lambda: "1.7.2")
    assert updater.stale() == "1.7.2"
    monkeypatch.setattr(updater, "_installed_version", lambda: "1.7.1")
    assert updater.stale() is None
    monkeypatch.setattr(updater, "_installed_version", lambda: "?")
    assert updater.stale() is None


def test_setting_and_env_turn_it_off(monkeypatch):
    assert updater.auto_enabled(SimpleNamespace(auto_update="on"))
    assert not updater.auto_enabled(SimpleNamespace(auto_update="off"))
    monkeypatch.setenv("HEXIEL_NO_AUTO_UPDATE", "1")
    assert not updater.auto_enabled(SimpleNamespace(auto_update="on"))


def test_installs_a_new_release_and_backs_off_after_a_failure(monkeypatch):
    monkeypatch.setattr(updater, "_installed_version", lambda: "1.7.1")
    monkeypatch.setattr(updater, "check", lambda force=False: {"current": "1.7.1", "latest": "1.7.2", "available": True})
    calls = []
    monkeypatch.setattr(updater, "apply_update", lambda: (calls.append(1), (False, "local changes"))[1])
    assert "failed" in updater.auto_install()
    assert updater.auto_install() == "" and len(calls) == 1          # not retried every 15 minutes
    monkeypatch.setattr(updater, "check", lambda force=False: {"current": "1.7.1", "latest": "1.7.3", "available": True})
    monkeypatch.setattr(updater, "apply_update", lambda: (True, "ok"))
    assert updater.auto_install() == "installed hexiel 1.7.3 automatically"   # a newer release is tried at once


def test_nothing_is_installed_when_up_to_date_or_already_on_disk(monkeypatch):
    monkeypatch.setattr(updater, "apply_update", lambda: pytest.fail("must not install"))
    monkeypatch.setattr(updater, "check", lambda force=False: {"current": "1.7.1", "latest": "1.7.1", "available": False})
    assert updater.auto_install() == ""
    monkeypatch.setattr(updater, "check", lambda force=False: {"current": "1.7.1", "latest": "1.7.2", "available": True})
    monkeypatch.setattr(updater, "_installed_version", lambda: "1.7.2")       # installed, just not restarted yet
    assert updater.auto_install() == ""


def test_watch_restarts_only_once_idle(monkeypatch):
    monkeypatch.setattr(updater, "STALE_EVERY", 0)
    monkeypatch.setattr(updater, "auto_install", lambda: "")
    monkeypatch.setattr(updater, "stale", lambda: "1.7.2")
    idle = iter([False, False, True])
    said = []

    class Restarted(Exception):
        pass

    def relaunch():
        raise Restarted

    async def go():
        task = asyncio.ensure_future(updater.watch_async(lambda: next(idle), say=said.append,
                                                         settings=SimpleNamespace(auto_update="on"),
                                                         relaunch=relaunch))
        await asyncio.sleep(0.05)
        return task
    # relaunch raises inside the loop's try: the watcher swallows it and keeps going, so check what it said
    task = asyncio.run(_run_briefly(go))
    assert said == ["restarting into hexiel 1.7.2"]


async def _run_briefly(start):
    task = await start()
    task.cancel()
    return task
