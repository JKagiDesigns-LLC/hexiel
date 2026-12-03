"""Shared fixtures: every test gets throwaway HEXIEL_DATA and HEXIEL_HOME dirs so
sessions, memory, incidents, jobs and config never touch the user's real files."""

import os

import pytest

# Timing budgets are written for a developer machine; a shared CI runner is several times slower.
SLOW = 4.0 if os.environ.get("CI") else 1.0


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path_factory, monkeypatch):
    data = tmp_path_factory.mktemp("hexiel-data")
    home = tmp_path_factory.mktemp("hexiel-home")
    monkeypatch.setenv("HEXIEL_DATA", str(data))
    monkeypatch.setenv("HEXIEL_HOME", str(home))
    monkeypatch.setenv("HEXIEL_NO_REPORTS", "1")        # tests must never send error reports anywhere
    monkeypatch.setenv("HEXIEL_CLOUD_PROBE", "off")      # nor check cloud accounts with real requests (availability.py)
    monkeypatch.setenv("HEXIEL_EMBED", "off")            # nor embed with a real local Ollama (symbols.find by meaning)
    for key in ("OLLAMA_API_KEY", "ANTHROPIC_ADMIN_KEY", "OPENAI_ADMIN_KEY"):
        monkeypatch.delenv(key, raising=False)          # nor ask a real provider what was spent (spend.py)
    import hexiel.config as config
    import hexiel.tools as tools_mod
    monkeypatch.setattr(tools_mod, "WAKE_ENABLED", False)   # wake watchers left over from other tests must not reap tasks
    monkeypatch.setattr(config, "CONFIG_FILE", home / "config.toml")   # resolved at import time
    import hexiel.session as session_mod
    import hexiel.symbols as symbols_mod
    import hexiel.inventory as inventory_mod
    with tools_mod._task_lock:                          # a task another test killed must not be "finished" news for this one
        tools_mod._TASKS.clear()
    import hexiel.testrun as testrun_mod
    with testrun_mod._lock:                             # a run another test left going must not show up as "active" in this one
        testrun_mod.RUNS.clear()
    session_mod._limited_until.clear()                 # a cooldown left by another test must not skip this one's model
    symbols_mod._INDEXES.clear()
    monkeypatch.setattr(symbols_mod, "WARM_ENABLED", False)  # no background indexer outliving the test's HEXIEL_DATA
    monkeypatch.setattr(inventory_mod, "_CACHE", None)


_real_getaddrinfo = __import__("socket").getaddrinfo


def _fast_getaddrinfo(host, *args, **kwargs):
    """Tests use one-word and .local hosts (http://x, http://h, http://x.local) as servers that don't exist. On a machine whose
    resolver also asks the local network (systemd-resolved LLMNR/mDNS) each lookup takes ~4 s to fail, which
    doubled the suite's run time. Fail them at once, as an offline DNS would; localhost and real names resolve."""
    name = host.decode() if isinstance(host, bytes) else host
    fake = isinstance(name, str) and name and ":" not in name and (
        ("." not in name and name.lower() not in ("localhost", "ip6-localhost"))
        or name.lower().endswith((".local", ".lan")))            # mDNS names: ~7.5 s each to fail
    if fake:
        import socket
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    return _real_getaddrinfo(host, *args, **kwargs)


@pytest.fixture(autouse=True)
def no_slow_dns_for_fake_hosts(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _fast_getaddrinfo)
