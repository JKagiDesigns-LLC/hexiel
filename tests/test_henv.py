"""henv: persistent Linux containers and Windows VMs — registry, compose, lifecycle, auto-stop, approval."""

import datetime
import json
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hexiel import henv, jobs, tools, toolsets
from hexiel import tooling
from hexiel.config import DEFAULT_CONFIG, Settings, _settings_from, home_data_dir


def _settings(**overrides):
    s = Settings()
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


def _meta(name="env1", **overrides):
    meta = {
        "name": name,
        "kind": "linux",
        "driver": "container",
        "container_name": f"henv-{name}",
        "share": f"/tmp/share-{name}",
        "created_at": 1000.0,
        "last_used": 1000.0,
        "state": "running",
        "pinned": False,
        "busy_until": 0,
        "last_stop_reason": "",
        "remote_host": "",
        "remote_home": "",
        "remote_dir": "",
        "image": "ubuntu:24.04",
        "ports": [],
    }
    if overrides.get("kind") == "windows":
        meta.update(
            image=henv.DEFAULT_WINDOWS_IMAGE,
            version="11",
            ram="8G",
            cpus=4,
            disk="64G",
            username="hexiel",
            password="Secret123!abcdefghij",  # pragma: allowlist secret
            ports={"console": 18006, "rdp": 13389, "ssh": 10022},
        )
    meta.update(overrides)
    return meta


def test_name_validation():
    for ok in ("win11", "u", "a-1", "x" * 32):
        assert henv.validate_name(ok) == ok
    for bad in ("", "Win11", "-x", "a.b", "a/b", "../x", "a b", "x" * 33):
        with pytest.raises(henv.HenvError, match="invalid environment name"):
            henv.validate_name(bad)
        with pytest.raises(henv.HenvError):
            henv._env_dir(bad)


def test_registry_round_trip_and_permissions():
    meta = _meta("win11", kind="windows", password="pw-secret")
    henv.save_meta(meta)
    assert henv.root() == home_data_dir() / "henv"
    assert stat.S_IMODE(henv.registry_file().stat().st_mode) == 0o600
    assert stat.S_IMODE(henv._meta_file("win11").stat().st_mode) == 0o600
    reg = json.loads(henv.registry_file().read_text())
    summary = reg["envs"]["win11"]
    assert summary["kind"] == "windows"
    assert summary["driver"] == "container"
    assert "password" not in summary and "share" in summary
    loaded = henv.load_meta("win11")
    assert loaded["password"] == "pw-secret"  # pragma: allowlist secret
    assert henv.load_registry()["envs"]["win11"]["name"] == "win11"

    with pytest.raises(henv.HenvError, match="no environment named 'missing'"):
        henv.load_meta("missing")
    henv._meta_file("win11").write_text("{broken", encoding="utf-8")
    with pytest.raises(henv.HenvError, match="corrupt env.json"):
        henv.load_meta("win11")


def test_henv_settings_defaults_and_override():
    s = Settings()
    assert (s.henv_idle_minutes, s.henv_max_disk_gb, s.henv_max_count) == (30, 64, 3)
    assert s.henv_remote_host == ""
    assert s.henv_windows_image == "dockurr/windows:6.06"
    parsed = _settings_from(
        {
            "henv_idle_minutes": 0,
            "henv_max_disk_gb": 8,
            "henv_max_count": 0,
            "henv_remote_host": "  josh@build-linux  ",
            "henv_windows_image": "dockurr/windows:custom",
        }
    )
    assert parsed.henv_idle_minutes == 0
    assert parsed.henv_max_disk_gb == 16
    assert parsed.henv_max_count == 1
    assert parsed.henv_remote_host == "josh@build-linux"
    assert parsed.henv_windows_image == "dockurr/windows:custom"
    for key in (
        "henv_idle_minutes = 30",
        "henv_max_disk_gb = 64",
        "henv_max_count = 3",
        "henv_remote_host =",
        "henv_windows_image = \"dockurr/windows:6.06\"",
    ):
        assert key in DEFAULT_CONFIG


def test_spec_parsing_linux():
    s = _settings()
    ctx = SimpleNamespace(cwd="/tmp/project")
    spec = henv._parse_spec({"name": "ub20", "image": "ubuntu:20.04"}, ctx, s)
    assert (spec.name, spec.kind, spec.image) == ("ub20", "linux", "ubuntu:20.04")
    spec = henv._parse_spec({"name": "boxes", "ports": "8080, 18080:80"}, ctx, s)
    assert spec.image == henv.DEFAULT_LINUX_IMAGE
    assert spec.ports == ["127.0.0.1:8080:8080", "127.0.0.1:18080:80"]
    with pytest.raises(henv.HenvError, match="kind must be"):
        henv._parse_spec({"name": "x", "kind": "plan9"}, ctx, s)
    with pytest.raises(henv.HenvError, match="invalid image"):
        henv._parse_spec({"name": "x", "image": "bad image"}, ctx, s)
    for bad in ("70000", "abc", "80:99999"):
        with pytest.raises(henv.HenvError, match="ports entries|out of range"):
            henv._parse_spec({"name": "x", "ports": [bad]}, ctx, s)


def test_spec_parsing_windows():
    ctx = SimpleNamespace(cwd="/tmp/project")
    s = _settings()
    spec = henv._parse_spec({"name": "win11", "kind": "windows"}, ctx, s)
    assert (spec.version, spec.ram, spec.cpus, spec.disk) == ("11", "8G", 4, "64G")
    assert spec.image == "dockurr/windows:6.06"
    custom = _settings(henv_windows_image="dockurr/windows:7.0", henv_max_disk_gb=128)
    spec = henv._parse_spec(
        {"name": "win10", "kind": "win", "version": "10", "ram": "16g", "cpus": 8, "disk": "96g"},
        ctx,
        custom,
    )
    assert (spec.kind, spec.version, spec.ram, spec.cpus, spec.disk) == (
        "windows", "10", "16G", 8, "96G"
    )
    assert spec.image == "dockurr/windows:7.0"
    for args in (
        {"name": "w", "kind": "windows", "version": "11; rm"},
        {"name": "w", "kind": "windows", "ram": "512M"},
        {"name": "w", "kind": "windows", "ram": "512G"},
        {"name": "w", "kind": "windows", "cpus": 0},
        {"name": "w", "kind": "windows", "cpus": 65},
        {"name": "w", "kind": "windows", "cpus": "four"},
        {"name": "w", "kind": "windows", "disk": "8G"},
        {"name": "w", "kind": "windows", "disk": "128G"},
    ):
        with pytest.raises(henv.HenvError):
            henv._parse_spec(args, ctx, s)


def test_compose_snapshots():
    linux_meta = _meta("ub20", share="/srv/project")
    linux_meta["ports"] = ["127.0.0.1:8080:80"]
    text = henv.compose_text(linux_meta)
    assert text == henv.compose_text(linux_meta)
    for line in (
        'image: "ubuntu:24.04"',
        'container_name: "henv-ub20"',
        'command: ["sleep", "infinity"]',
        "init: true",
        "working_dir: /work",
        '      - "/srv/project:/work"',
        "      - \"127.0.0.1:8080:80\"",
        'restart: "no"',
    ):
        assert line in text
    assert f"{henv.root() / 'ub20' / 'home'}:/root" in text

    win_meta = _meta("win11", kind="windows", share="/srv/project")
    wtext = henv.compose_text(win_meta)
    for line in (
        'image: "dockurr/windows:6.06"',
        'container_name: "henv-win11"',
        'VERSION: "11"',
        'RAM_SIZE: "8G"',
        'CPU_CORES: "4"',
        'DISK_SIZE: "64G"',
        'USERNAME: "hexiel"',
        '      - "/dev/kvm"',
        '      - "/dev/net/tun"',
        '      - "127.0.0.1::8006"',
        '      - "127.0.0.1::3389"',
        '      - "127.0.0.1::22"',
        "stop_grace_period: 2m",
        '      - "/srv/project:/shared"',
    ):
        assert line in wtext
    assert "OpenSSH.Server" in wtext
    assert "PASSWORD" in wtext and "Secret123!abcdefghij" in wtext
    assert f"{henv.root() / 'win11' / 'storage'}:/storage" in wtext

    remote_meta = _meta("win11", kind="windows", driver="remote",
                        remote_host="u@box", remote_dir="/home/u/.local/share/hexiel/henv/win11",
                        share="/home/u/.local/share/hexiel/henv/win11/share")
    rtext = henv.compose_text(remote_meta)
    assert "/home/u/.local/share/hexiel/henv/win11/storage:/storage" in rtext
    assert "/home/u/.local/share/hexiel/henv/win11/share:/shared" in rtext
    remote_linux = _meta("ub", driver="remote", remote_host="u@box",
                         remote_dir="/home/u/.local/share/hexiel/henv/ub", share="/home/u/proj")
    ltext = henv.compose_text(remote_linux)
    assert "/home/u/.local/share/hexiel/henv/ub/home:/root" in ltext
    assert "/home/u/proj:/work" in ltext


def test_password_generation():
    a, b = henv._rand_password(), henv._rand_password()
    assert len(a) == 20 and a != b
    assert any(c.isupper() for c in a) and any(c.islower() for c in a)
    assert any(c.isdigit() for c in a)
    assert any(c in "!@#%^*-_=+" for c in a)
    assert not any(c in "\"'\\ \t\n" for c in a)


def test_costly_rules():
    tool = tools.henv_tool()
    assert tool.name == "henv"
    assert "Windows 11" in tool.description and "auto-stop" in tool.description
    ctx = SimpleNamespace()
    assert tool.costly({"action": "create", "name": "ub"}, ctx)
    win = tool.costly({"action": "create", "name": "win11", "kind": "windows"}, ctx)
    assert "Windows 11" in win and "10–30 min" in win
    destroyed = tool.costly({"action": "destroy", "name": "ub"}, ctx)
    assert "permanently delete" in destroyed
    kept = tool.costly({"action": "destroy", "name": "ub", "purge": False}, ctx)
    assert "keeping" in kept
    assert "older than 7 days" in tool.costly({"action": "prune", "name": "x", "days": 7}, ctx)
    for action in ("list", "status", "start", "stop", "restart", "exec", "copy", "logs", "pin"):
        assert tool.costly({"action": action, "name": "ub"}, ctx) == ""


def test_wants_henv_and_autoload(tmp_path):
    for text in (
        "please run install.exe",
        "build this .msi",
        "use PowerShell to check the registry",
        "this is Windows-only software",
        "test on windows server",
        "compile with Visual Studio",
        "spin up a virtual machine",
        "needs an old ubuntu with glibc 2.31",
    ):
        assert toolsets.wants_henv(text), text
    for text in ("fix the python tests", "make me a logo", "ubuntu is a linux distro"):
        assert not toolsets.wants_henv(text), text
    session = SimpleNamespace(
        tools=[], cwd=str(tmp_path), loaded_toolsets=set(),
        settings=SimpleNamespace(toolsets="auto"),
    )
    loaded = toolsets.autoload(session, "run app.exe for me")
    assert "containers" in session.loaded_toolsets or "containers" in loaded
    assert "henv" in loaded
    assert {"container", "henv"} <= {t.name for t in session.tools}
    assert toolsets.autoload(session, "run another .exe") == ""
    media_session = SimpleNamespace(
        tools=[], cwd=str(tmp_path), loaded_toolsets=set(),
        settings=SimpleNamespace(toolsets="auto"),
    )
    loaded_media = toolsets.autoload(media_session, "make me a logo")
    assert "image" in loaded_media and "media" in media_session.loaded_toolsets
    assert "henv" not in {t.name for t in media_session.tools}
    off_session = SimpleNamespace(
        tools=[], cwd=str(tmp_path), loaded_toolsets=set(),
        settings=SimpleNamespace(toolsets="off"),
    )
    assert toolsets.autoload(off_session, "run app.exe") == ""


def test_backend_capability_matrix(monkeypatch):
    runtime = SimpleNamespace(binary="docker", version="29", compose_command=["docker", "compose"])
    monkeypatch.setattr(henv, "_runtime_info", lambda: (runtime, ""))
    assert henv._backend("linux", _settings())["driver"] == "container"

    monkeypatch.setattr(henv, "_runtime_info", lambda: (None, "no container runtime detected"))
    with pytest.raises(henv.HenvError, match="no container runtime"):
        henv._backend("linux", _settings())

    monkeypatch.setattr(henv, "_runtime_info", lambda: (runtime, ""))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(henv, "_has_kvm", lambda: "")
    assert henv._backend("windows", _settings(henv_remote_host="u@box"))["driver"] == "dockur-windows"

    monkeypatch.setattr(henv, "_has_kvm", lambda: "no /dev/kvm")
    with pytest.raises(henv.HenvError) as info:
        henv._backend("windows", _settings())
    msg = str(info.value)
    assert "Docker Desktop" in msg and "Docker VMM" in msg and "Sandboxes" in msg
    assert "henv_remote_host" in msg

    seen = {}

    def probe(host, need_kvm=True):
        seen["host"], seen["need_kvm"] = host, need_kvm
        if host == "bad":
            return False, {}, "remote host bad: ssh denied"
        return True, {"home": "/home/u", "df_kb": 10**9, "mem_kb": 10**9}, ""

    monkeypatch.setattr(henv, "_remote_probe", probe)
    with pytest.raises(henv.HenvError, match="ssh denied"):
        henv._backend("windows", _settings(henv_remote_host="bad"))
    assert seen == {"host": "bad", "need_kvm": True}
    remote = henv._backend("windows", _settings(henv_remote_host="good"))
    assert (remote["driver"], remote["remote_host"], remote["remote_home"]) == (
        "remote", "good", "/home/u"
    )

    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(henv.HenvError) as info:
        henv._backend("windows", _settings())
    msg = str(info.value)
    assert "UTM" in msg and "Parallels" in msg and "VMware" in msg
    assert "Docker Desktop" in msg and "henv_remote_host" in msg
    assert henv._backend("windows", _settings(henv_remote_host="good"))["driver"] == "remote"
    assert henv._backend("linux", _settings())["driver"] == "container"


def test_remote_probe_parsing(monkeypatch):
    script_out = "\n".join([
        "HOME=/home/josh",
        "DOCKER=1",
        "COMPOSE=1",
        "DOCKERRUN=1",
        "KVM=1",
        "TUN=1",
        "__DF__",
        "Filesystem 1K-blocks Used Available Use% Mounted on",
        "/dev/sda1 100000000 1000 99999000 1% /home/josh",
        "__MEM__",
        "MemTotal:       16000000 kB",
        "MemFree:          100000 kB",
    ])
    monkeypatch.setattr(henv.shutil, "which", lambda name: "/usr/bin/ssh")
    monkeypatch.setattr(henv, "_run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, script_out, ""))
    ok, info, err = henv._remote_probe("u@host", need_kvm=True)
    assert ok and err == ""
    assert info == {"home": "/home/josh", "df_kb": 99999000, "mem_kb": 16000000}

    monkeypatch.setattr(henv, "_run", lambda *a, **k: subprocess.CompletedProcess(a[0], 255, "", "Permission denied"))
    ok, info, err = henv._remote_probe("u@host")
    assert not ok and "cannot reach remote host" in err and "SSH key" in err

    no_docker = script_out.replace("DOCKER=1", "DOCKER=0")
    monkeypatch.setattr(henv, "_run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, no_docker, ""))
    ok, _info, err = henv._remote_probe("u@host")
    assert not ok and "Docker with Compose" in err

    no_kvm = script_out.replace("KVM=1", "KVM=0")
    monkeypatch.setattr(henv, "_run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, no_kvm, ""))
    ok, _info, err = henv._remote_probe("u@host", need_kvm=True)
    assert not ok and "/dev/kvm" in err
    ok, _info, err = henv._remote_probe("u@host", need_kvm=False)
    assert ok

    monkeypatch.setattr(henv.shutil, "which", lambda name: None)
    ok, _info, err = henv._remote_probe("u@host")
    assert not ok and "ssh client" in err


def test_resolve_share_and_remote_paths(tmp_path):
    ctx = SimpleNamespace(cwd=str(tmp_path))
    linux_backend = {"driver": "container", "remote_home": ""}
    assert henv._resolve_share("", ctx, linux_backend, "x") == str(tmp_path.resolve())
    (tmp_path / "proj").mkdir()
    assert henv._resolve_share("proj", ctx, linux_backend, "x") == str((tmp_path / "proj").resolve())

    remote = {"driver": "remote", "remote_home": "/home/u"}
    base = "/home/u/.local/share/hexiel/henv/win11"
    assert henv._resolve_share("", ctx, remote, "win11") == base + "/share"
    assert henv._resolve_share("~/code/p", ctx, remote, "win11") == "/home/u/code/p"
    assert henv._resolve_share("~", ctx, remote, "win11") == "/home/u"
    assert henv._resolve_share("/srv/a/../b", ctx, remote, "win11") == "/srv/b"
    with pytest.raises(henv.HenvError, match="absolute path or ~/"):
        henv._resolve_share("relative/dir", ctx, remote, "win11")
    assert henv._remote_dir("/home/u/", "win11") == base


def test_ssh_helpers_and_tunnel_safety(monkeypatch):
    calls = []

    def fake_ssh(host, cmd, *, timeout=30, input=None, stop=None):
        calls.append((host, cmd, input))
        return subprocess.CompletedProcess(["ssh"], 0, "", "")

    monkeypatch.setattr(henv, "_ssh_run", fake_ssh)
    henv._ssh_mkdir("u@h", "/home/u/dir with space")
    assert calls[-1][1] == "umask 077 && mkdir -p '/home/u/dir with space'"
    henv._ssh_write("u@h", "/home/u/x/compose.yml", "services: {}\n")
    assert calls[-1][2] == "services: {}\n"
    assert "cat > /home/u/x/compose.yml" in calls[-1][1]
    henv._ssh_rm("u@h", "/home/u/env")
    assert calls[-1][1] == "rm -rf -- /home/u/env"
    for bad in ("", "/", "/*", "relative/path", "/tmp/a\nrm"):
        with pytest.raises(henv.HenvError, match="refusing to delete"):
            henv._ssh_rm("u@h", bad)

    monkeypatch.setattr(
        henv, "_ssh_run",
        lambda *a, **k: subprocess.CompletedProcess(["ssh"], 1, "", "denied"),
    )
    with pytest.raises(henv.HenvError, match="could not create"):
        henv._ssh_mkdir("u@h", "/home/u/dir")


def test_askpass_and_guest_ssh_argv(tmp_path, monkeypatch):
    with henv._askpass_env("s3cret pw") as env:
        helper = Path(env["SSH_ASKPASS"])
        assert helper.exists()
        assert env["SSH_ASKPASS_REQUIRE"] == "force"
        assert env["HENV_SSH_PASSWORD"] == "s3cret pw"  # pragma: allowlist secret
        assert stat.S_IMODE(helper.stat().st_mode) == 0o700
        out = subprocess.run([str(helper)], env=env, capture_output=True, text=True)
        assert out.stdout == "s3cret pw\n"
        tempdir = helper.parent
    assert not tempdir.exists()

    meta = _meta("win11", kind="windows")
    argv = henv._guest_ssh_argv(meta, "cmd /c ver")
    assert argv[0] == "ssh" and argv[-1] == "cmd /c ver"
    assert argv[argv.index("-p") + 1] == "10022"
    assert "StrictHostKeyChecking=no" in argv
    assert argv[-2] == "hexiel@127.0.0.1"
    assert not any("ProxyCommand" in chunk for chunk in argv)
    remote = _meta("win11", kind="windows", driver="remote", remote_host="u@box")
    rargv = henv._guest_ssh_argv(remote, "whoami")
    proxy = next(chunk for chunk in rargv if chunk.startswith("ProxyCommand="))
    assert "-W 127.0.0.1:10022 u@box" in proxy
    with pytest.raises(henv.HenvError, match="no Windows SSH port"):
        henv._guest_ssh_argv(_meta("win11", kind="windows", ports={}), "x")

    captured = {}

    def fake_run(argv, **kwargs):
        captured.update(argv=argv, env=kwargs.get("env"), input=kwargs.get("input"))
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr(henv, "_run", fake_run)
    proc = henv.guest_ssh(meta, "echo ok", stdin="typed")
    assert proc.returncode == 0 and captured["input"] == "typed"
    assert captured["env"]["SSH_ASKPASS_REQUIRE"] == "force"
    assert "SSH_ASKPASS" in captured["env"] and "HENV_SSH_PASSWORD" in captured["env"]


def test_windows_ports_and_progress(monkeypatch):
    assert henv._parse_port("127.0.0.1:32768\n") == 32768
    assert henv._parse_port("0.0.0.0:49153") == 49153
    assert henv._parse_port("") is None
    assert henv._parse_port("garbage") is None

    ports = {"8006": "0.0.0.0:40001", "3389": "127.0.0.1:40002", "22": "127.0.0.1:40003"}
    monkeypatch.setattr(
        henv, "_compose_exec",
        lambda meta, sub, **k: subprocess.CompletedProcess(sub, 0, ports[sub[-1]] + "\n", ""),
    )
    meta = _meta("win11", kind="windows", ports={})
    assert henv.refresh_ports(meta) is True
    assert meta["ports"] == {"console": 40001, "rdp": 40002, "ssh": 40003}
    assert henv.refresh_ports(meta) is False
    assert henv.refresh_ports(_meta("ub")) is False

    logs = "boot\n\x1b[32mDownloading Windows 11... 45%\x1b[0m\r\n\n"
    monkeypatch.setattr(
        henv, "_docker_exec",
        lambda meta, argv, **k: subprocess.CompletedProcess(argv, 0, logs, ""),
    )
    assert henv._windows_progress(meta) == "Downloading Windows 11... 45%"
    monkeypatch.setattr(
        henv, "_docker_exec",
        lambda meta, argv, **k: subprocess.CompletedProcess(argv, 0, " \n", ""),
    )
    assert henv._windows_progress(meta) == ""


def test_windows_readiness_and_status(monkeypatch):
    meta = _meta("win11", kind="windows", last_used=time.time())
    _ready = henv._windows_ssh_ready
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    monkeypatch.setattr(henv, "refresh_ports", lambda m: False)
    monkeypatch.setattr(henv, "_windows_progress", lambda m: "Installing Windows...")
    monkeypatch.setattr(henv, "_windows_ssh_ready", lambda m, timeout=10: False)
    text = henv.status_env(meta, _settings())
    assert "state: installing/starting" in text
    assert "10–30 min" in text and "progress: Installing Windows..." in text
    assert "console: http://127.0.0.1:18006/" in text
    assert "rdp: 127.0.0.1:13389" in text
    assert "ssh: 127.0.0.1:10022" in text
    monkeypatch.setattr(henv, "_windows_ssh_ready", lambda m, timeout=10: True)
    text = henv.status_env(meta, _settings())
    assert "state: ready" in text and "SSH accepts commands" in text

    remote = _meta("win11", kind="windows", driver="remote", remote_host="u@box")
    text = henv.status_env(remote, _settings())
    assert "remote ports on u@box" in text and "henv action=tunnel name=win11" in text

    monkeypatch.setattr(henv, "refresh_ports", lambda m: False)
    no_ssh = _meta("win11", kind="windows", ports={"console": 1})
    assert _ready(no_ssh) is False
    monkeypatch.setattr(
        henv, "guest_ssh",
        lambda m, cmd, **k: subprocess.CompletedProcess(cmd, 0, "henv-ready\n", ""),
    )
    ok_meta = _meta("win11", kind="windows", ports={"ssh": 10022})
    assert _ready(ok_meta) is True
    monkeypatch.setattr(
        henv, "guest_ssh",
        lambda m, cmd, **k: subprocess.CompletedProcess(cmd, 255, "", "denied"),
    )
    assert _ready(ok_meta) is False


def test_copy_windows_rel_paths(tmp_path):
    src = tmp_path / "ok.txt"
    src.write_text("x")
    assert henv._copy_windows_rel("Z:\\work\\app.exe", src) == "work/app.exe"
    assert henv._copy_windows_rel("z:/work/sub/a.txt", src) == "work/sub/a.txt"
    assert henv._copy_windows_rel("\\\\host.lan\\Data\\foo\\bar.txt", src) == "foo/bar.txt"
    assert henv._copy_windows_rel("//host.lan/data/foo.txt", src) == "foo.txt"
    for bad in ("", "Z:\\", "..\\..\\evil.txt", "Z:\\..\\evil.txt", "Z:\\C:evil.txt", "/etc/passwd"):
        assert henv._copy_windows_rel(bad, src) == "ok.txt"


def test_copy_env_linux_and_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    settings = _settings()
    ctx = SimpleNamespace(cwd=str(tmp_path))
    src = tmp_path / "data.bin"
    src.write_bytes(b"abc")
    meta = _meta("ub", last_used=1.0)
    henv.save_meta(meta)
    seen = []

    def fake_docker_exec(m, argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(henv, "_docker_exec", fake_docker_exec)
    out = henv.copy_env(meta, {"src": str(src), "dst": "dir/file.bin"}, ctx, settings)
    assert seen[-1] == ["cp", str(src), "henv-ub:/work/dir/file.bin"]
    assert "copied" in out and "3B" in out
    fresh = henv.load_meta("ub")
    assert fresh["last_used"] > 1.0 and fresh["busy_until"] == 0
    with pytest.raises(henv.HenvError, match="needs `dst`"):
        henv.copy_env(meta, {"src": str(src)}, ctx, settings)
    with pytest.raises(henv.HenvError, match="does not exist"):
        henv.copy_env(meta, {"src": str(tmp_path / "nope"), "dst": "/work/x"}, ctx, settings)

    share = tmp_path / "winshare"
    wmeta = _meta("win11", kind="windows", share=str(share), last_used=1.0)
    henv.save_meta(wmeta)
    out = henv.copy_env(wmeta, {"src": str(src), "dst": r"Z:\work\data.bin"}, ctx, settings)
    assert (share / "work" / "data.bin").read_bytes() == b"abc"
    assert "Z:\\work\\data.bin" in out
    assert "\\\\host.lan\\Data\\work\\data.bin" in out
    folder = tmp_path / "pkg"
    folder.mkdir()
    (folder / "inner.txt").write_text("hi")
    out = henv.copy_env(wmeta, {"src": str(folder)}, ctx, settings)
    assert (share / "pkg" / "inner.txt").read_text() == "hi"
    assert "Z:\\pkg" in out


def test_exec_env_linux_and_windows(tmp_path, monkeypatch):
    settings = _settings()
    ctx = SimpleNamespace(cwd=str(tmp_path))
    meta = _meta("ub", last_used=1.0)
    henv.save_meta(meta)
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    seen = []

    def fake_docker_exec(m, argv, **kwargs):
        seen.append((argv, kwargs.get("input")))
        return subprocess.CompletedProcess(argv, 0, "hello\n", "")

    monkeypatch.setattr(henv, "_docker_exec", fake_docker_exec)
    out = henv.exec_env(meta, {"cmd": "cat /work/x", "stdin": "typed"}, ctx, settings)
    assert "hello" in out and "$ cat /work/x" in out
    assert seen[-1][0] == ["exec", "-i", "henv-ub", "sh", "-c", "cat /work/x"]
    assert seen[-1][1] == "typed"
    fresh = henv.load_meta("ub")
    assert fresh["last_used"] > 1.0 and fresh["busy_until"] == 0
    with pytest.raises(henv.HenvError, match="needs `cmd`"):
        henv.exec_env(meta, {}, ctx, settings)
    monkeypatch.setattr(henv, "container_state", lambda m: "stopped")
    with pytest.raises(henv.HenvError, match="start it first"):
        henv.exec_env(meta, {"cmd": "true"}, ctx, settings)
    monkeypatch.setattr(henv, "container_state", lambda m: "missing")
    with pytest.raises(henv.HenvError, match="has no container"):
        henv.exec_env(meta, {"cmd": "true"}, ctx, settings)

    wmeta = _meta("win11", kind="windows", last_used=1.0)
    henv.save_meta(wmeta)
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    calls = []

    def fake_ssh(m, cmd, *, timeout=60, stdin=None, stop=None):
        calls.append((cmd, stdin))
        return subprocess.CompletedProcess(["ssh"], 0, "Microsoft Windows\n", "")

    monkeypatch.setattr(henv, "guest_ssh", fake_ssh)
    out = henv.exec_env(wmeta, {"cmd": "cmd /c ver"}, ctx, settings)
    assert "Microsoft Windows" in out and calls == [("cmd /c ver", None)]
    monkeypatch.setattr(
        henv, "guest_ssh",
        lambda m, cmd, **k: subprocess.CompletedProcess(["ssh"], 255, "", "connection refused"),
    )
    with pytest.raises(henv.HenvError, match="still be installing"):
        henv.exec_env(wmeta, {"cmd": "cmd /c ver"}, ctx, settings)
    assert henv.load_meta("win11")["busy_until"] == 0


def test_create_idempotency_mismatch_max_count_and_cleanup(tmp_path, monkeypatch):
    ctx = SimpleNamespace(cwd=str(tmp_path))
    settings = _settings(henv_max_count=1, henv_idle_minutes=0)
    runtime = SimpleNamespace(binary="docker", version="29", compose_command=["docker", "compose"])
    backend = {"driver": "container", "runtime": runtime, "remote_host": "", "remote_home": "", "remote_info": {}}
    monkeypatch.setattr(henv, "_backend", lambda kind, s: backend)
    monkeypatch.setattr(henv, "_seed_dirs", lambda meta: henv._env_dir(meta["name"]).mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(henv, "write_compose", lambda meta: henv._write_private(henv._compose_file(meta["name"]), "services: {}\n"))
    monkeypatch.setattr(
        henv, "_compose_exec",
        lambda meta, sub, **k: subprocess.CompletedProcess(sub, 0, "", ""),
    )
    out = henv.create_env({"name": "one", "image": "ubuntu:24.04"}, ctx, settings)
    assert "created Linux container" in out and "auto-stop off" in out
    assert stat.S_IMODE(henv._meta_file("one").stat().st_mode) == 0o600
    assert "already exists" in henv.create_env({"name": "one", "image": "ubuntu:24.04"}, ctx, settings)
    with pytest.raises(henv.HenvError, match="different spec"):
        henv.create_env({"name": "one", "image": "debian:bookworm"}, ctx, settings)
    with pytest.raises(henv.HenvError, match="henv_max_count"):
        henv.create_env({"name": "two"}, ctx, settings)
    assert henv._load_meta_optional("two") is None

    monkeypatch.setattr(settings, "henv_max_count", 3)

    def fail_up(meta, sub, **k):
        return subprocess.CompletedProcess(sub, 1, "", "compose boom" if sub[0] == "up" else "")

    monkeypatch.setattr(henv, "_compose_exec", fail_up)
    with pytest.raises(henv.HenvError, match="docker compose up failed"):
        henv.create_env({"name": "broken", "image": "alpine:3"}, ctx, settings)
    assert not henv._env_dir("broken").exists()
    assert "broken" not in henv.load_registry()["envs"]


def test_create_windows_and_resource_checks(tmp_path, monkeypatch):
    ctx = SimpleNamespace(cwd=str(tmp_path))
    settings = _settings(henv_idle_minutes=0, henv_windows_image="dockurr/windows:6.06", henv_max_disk_gb=128)
    runtime = SimpleNamespace(binary="docker", version="29", compose_command=["docker", "compose"])
    backend = {"driver": "dockur-windows", "runtime": runtime, "remote_host": "",
               "remote_home": "", "remote_info": {}}
    monkeypatch.setattr(henv, "_backend", lambda kind, s: backend)
    check_resources = henv._check_windows_resources
    monkeypatch.setattr(henv, "_check_windows_resources", lambda spec, b, c: None)
    monkeypatch.setattr(henv, "_seed_dirs", lambda meta: henv._env_dir(meta["name"]).mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(henv, "write_compose", lambda meta: henv._write_private(henv._compose_file(meta["name"]), "services: {}\n"))
    monkeypatch.setattr(henv, "_compose_exec", lambda meta, sub, **k: subprocess.CompletedProcess(sub, 0, "", ""))
    monkeypatch.setattr(
        henv, "refresh_ports",
        lambda meta: meta.update(ports={"console": 18006, "rdp": 13389, "ssh": 10022}) or True,
    )
    out = henv.create_env({"name": "win11", "kind": "windows", "ram": "12G", "cpus": 6, "disk": "80G"}, ctx, settings)
    assert "created Windows 11 VM 'win11' (dockur-windows)" in out
    assert "10–30 min" in out and "first boot" in out
    meta = henv.load_meta("win11")
    assert meta["image"] == "dockurr/windows:6.06"
    assert (meta["version"], meta["ram"], meta["cpus"], meta["disk"]) == ("11", "12G", 6, "80G")
    assert meta["username"] == "hexiel" and len(meta["password"]) == 20
    assert meta["ports"] == {"console": 18006, "rdp": 13389, "ssh": 10022}

    monkeypatch.setattr(henv.shutil, "disk_usage", lambda p: SimpleNamespace(free=10 * 1024**3))
    spec = henv._parse_spec({"name": "w", "kind": "windows", "disk": "32G"}, ctx, settings)
    with pytest.raises(henv.HenvError, match="free"):
        check_resources(spec, backend, ctx)
    remote_backend = dict(backend, driver="remote", remote_host="u@box", remote_home="/home/u",
                          remote_info={"df_kb": 1024, "mem_kb": 10**12})
    with pytest.raises(henv.HenvError, match="remote host u@box"):
        check_resources(spec, remote_backend, ctx)
    remote_mem = dict(remote_backend, remote_info={"df_kb": 10**12, "mem_kb": 1024})
    with pytest.raises(henv.HenvError, match="RAM"):
        check_resources(spec, remote_mem, ctx)


def test_autostop_matrix(tmp_path, monkeypatch):
    now = 10_000.0
    old = now - 31 * 60
    entries = {
        "idle": _meta("idle", last_used=old),
        "recent": _meta("recent", last_used=now - 600),
        "busy": _meta("busy", last_used=old, busy_until=now + 100),
        "pinned": _meta("pinned", last_used=old, pinned=True),
        "connected": _meta("connected", last_used=old),
        "stopped": _meta("stopped", last_used=old),
    }
    for meta in entries.values():
        henv.save_meta(meta)
    monkeypatch.setattr(
        henv, "container_state",
        lambda m: "stopped" if m["name"] == "stopped" or m.get("state") == "stopped" else "running",
    )
    monkeypatch.setattr(henv, "_has_connections", lambda m: m["name"] == "connected")
    stopped = []

    def fake_stop(m, reason="user"):
        stopped.append((m["name"], reason))
        henv._patch_meta(m["name"], state="stopped", last_stop_reason=reason)
        return "stopped"

    monkeypatch.setattr(henv, "stop_env", fake_stop)
    assert henv.autostop(now=now, settings=_settings(henv_idle_minutes=30)) == ["idle"]
    assert stopped == [("idle", "idle")]
    assert henv.load_meta("idle")["last_stop_reason"] == "idle"
    entries["idle"]["last_stop_reason"] = "idle"
    assert henv.autostop(now=now, settings=_settings(henv_idle_minutes=0)) == []
    assert henv.autostop(now=datetime.datetime.fromtimestamp(now), settings=_settings()) == []
    henv.save_meta(_meta("idle", last_used=old))
    assert henv.autostop(now=datetime.datetime.fromtimestamp(now), settings=_settings()) == ["idle"]


def test_autostop_exempts_the_environment_a_call_targets(tmp_path, monkeypatch):
    """`henv exec name=X` runs autostop first; it must not stop X, or the exec then fails 'stopped'."""
    now = 20_000.0
    old = now - 31 * 60
    henv.save_meta(_meta("target", last_used=old))
    henv.save_meta(_meta("other", last_used=old))
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    monkeypatch.setattr(henv, "_has_connections", lambda m: False)
    stopped = []
    monkeypatch.setattr(henv, "stop_env", lambda m, reason="user": stopped.append(m["name"]) or "stopped")

    # the real autostop, called with the target's name, leaves it alone but stops the other
    assert henv.autostop(now=now, settings=_settings(henv_idle_minutes=30), exempt="target") == ["other"]
    assert stopped == ["other"]

    # and dispatch passes the named env through as the exemption
    seen = {}
    real_autostop = henv.autostop
    monkeypatch.setattr(
        henv, "autostop", lambda *a, **k: seen.update(k) or real_autostop(now=now, settings=_settings())
    )
    monkeypatch.setattr(henv, "exec_env", lambda meta, args, ctx, settings: "ran")
    out = henv.dispatch({"action": "exec", "name": "target", "cmd": "true"}, SimpleNamespace(cwd="/tmp"))
    assert getattr(out, "is_error", False) is False
    assert seen.get("exempt") == "target"


def test_autostop_connection_probe(monkeypatch):
    meta = _meta("ub", ports=["127.0.0.1:8080:80"])
    assert henv._meta_ports(meta) == [8080]
    win = _meta("win11", kind="windows")
    assert sorted(henv._meta_ports(win)) == [10022, 13389, 18006]

    ss_out = "0 0 127.0.0.1:8006 127.0.0.1:54321\n0 0 10.0.0.1:22 10.0.0.2:4444\n"
    monkeypatch.setattr(henv.shutil, "which", lambda name: "/usr/bin/ss" if name == "ss" else None)
    monkeypatch.setattr(henv, "_run", lambda argv, **k: subprocess.CompletedProcess(argv, 0, ss_out, ""))
    assert henv._port_has_connection(meta, 8006) is True
    assert henv._port_has_connection(meta, 22) is True
    assert henv._port_has_connection(meta, 9000) is False

    monkeypatch.setattr(henv.shutil, "which", lambda name: "/usr/bin/lsof" if name == "lsof" else None)
    monkeypatch.setattr(henv, "_run", lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", ""))
    assert henv._port_has_connection(meta, 8006) is False
    monkeypatch.setattr(henv, "_run", lambda argv, **k: subprocess.CompletedProcess(argv, 0, "123\n", ""))
    assert henv._port_has_connection(meta, 8006) is True

    monkeypatch.setattr(
        henv, "_ssh_run",
        lambda host, cmd, **k: subprocess.CompletedProcess(cmd, 0, "0 0 127.0.0.1:18006 127.0.0.1:5555\n", ""),
    )
    remote = _meta("win11", kind="windows", driver="remote", remote_host="u@box")
    assert henv._has_connections(remote) is True
    monkeypatch.setattr(
        henv, "_ssh_run",
        lambda host, cmd, **k: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    assert henv._has_connections(remote) is False


def test_jobs_tick_calls_autostop(monkeypatch):
    called = []
    monkeypatch.setattr(henv, "autostop", lambda now=None, settings=None: called.append(now) or [])
    assert jobs.tick() == []
    assert len(called) == 1 and isinstance(called[0], datetime.datetime)
    assert not (home_data_dir() / "jobs.lock").exists()


def test_list_and_status_do_not_update_last_used(monkeypatch, tmp_path):
    meta = _meta("ub", share=str(tmp_path), last_used=1234.0)
    henv.save_meta(meta)
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    settings = _settings()
    assert "ub" in henv.list_envs(settings)
    assert "state: running" in henv.status_env(meta, settings)
    assert henv.load_meta("ub")["last_used"] == 1234.0
    brief = henv._brief(meta, settings, "stopped")
    assert "auto-stop paused" in brief
    stopped = henv._patch_meta("ub", state="stopped", last_stop_reason="idle")
    assert "auto-stopped idle" in henv._brief(stopped, settings, "stopped")


def test_start_stop_pin_restart_and_destroy(tmp_path, monkeypatch):
    settings = _settings()
    meta = _meta("ub", share=str(tmp_path), last_used=1.0)
    henv.save_meta(meta)
    compose_calls = []
    monkeypatch.setattr(
        henv, "_compose_exec",
        lambda m, sub, **k: compose_calls.append(sub) or subprocess.CompletedProcess(sub, 0, "", ""),
    )
    monkeypatch.setattr(henv, "container_state", lambda m: "stopped")
    out = henv.start_env(meta, settings)
    assert "started Linux container" in out and compose_calls[-1] == ["up", "-d"]
    fresh = henv.load_meta("ub")
    assert fresh["state"] == "running" and fresh["last_stop_reason"] == ""
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    before = len(compose_calls)
    out = henv.start_env(fresh, settings)
    assert "already running" in out and len(compose_calls) == before
    out = henv.stop_env(fresh)
    assert "stopped Linux container" in out and compose_calls[-1] == ["stop"]
    assert henv.load_meta("ub")["state"] == "stopped"
    monkeypatch.setattr(henv, "container_state", lambda m: "stopped")
    assert "already stopped" in henv.stop_env(henv.load_meta("ub"))
    assert "pinned" in henv.pin_env(henv.load_meta("ub"), True)
    assert henv.load_meta("ub")["pinned"] is True
    assert "unpinned" in henv.pin_env(henv.load_meta("ub"), False)
    assert henv.load_meta("ub")["pinned"] is False

    (henv._env_dir("ub") / "home").mkdir(parents=True, exist_ok=True)
    (henv._env_dir("ub") / "home" / "file").write_text("keep")
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    out = henv.destroy_env(henv.load_meta("ub"), purge=False)
    assert "data kept" in out and henv._env_dir("ub").exists()
    assert not henv._meta_file("ub").exists() and "ub" not in henv.load_registry()["envs"]

    metb = _meta("ub2", share=str(tmp_path), last_used=1.0)
    henv.save_meta(metb)
    (henv._env_dir("ub2") / "home").mkdir(parents=True, exist_ok=True)
    out = henv.destroy_env(metb, purge=True)
    assert "permanently" in out and not henv._env_dir("ub2").exists()
    assert "ub2" not in henv.load_registry()["envs"]

    monkeypatch.setattr(
        henv, "_compose_exec",
        lambda m, sub, **k: subprocess.CompletedProcess(sub, 1, "", "stop failed"),
    )
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    with pytest.raises(henv.HenvError, match="could not stop"):
        henv.stop_env(_meta("ub3"))


def test_destroy_remote_and_fallback(monkeypatch):
    remote = _meta("win11", kind="windows", driver="remote", remote_host="u@box",
                   remote_dir="/home/u/.local/share/hexiel/henv/win11")
    monkeypatch.setattr(henv, "container_state", lambda m: "running")
    monkeypatch.setattr(
        henv, "_compose_exec",
        lambda m, sub, **k: subprocess.CompletedProcess(sub, 1, "", "compose down failed"),
    )
    runtime = SimpleNamespace(binary="docker", version="29", compose_command=["docker", "compose"])
    monkeypatch.setattr(henv, "_runtime_info", lambda: (runtime, ""))
    runs = []

    def fake_run(argv, **kwargs):
        runs.append((argv, kwargs.get("env")))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(henv, "_run", fake_run)
    rms = []
    monkeypatch.setattr(henv, "_ssh_rm", lambda host, path: rms.append((host, path)))
    out = henv.destroy_env(remote, purge=True)
    assert "destroyed 'win11'" in out
    assert runs[-1][0] == ["docker", "rm", "-f", "henv-win11"]
    assert runs[-1][1]["DOCKER_HOST"] == "ssh://u@box"
    assert rms == [("u@box", "/home/u/.local/share/hexiel/henv/win11")]


def test_tunnel_env(monkeypatch, tmp_path):
    meta = _meta("ub", share=str(tmp_path))
    assert "already reachable" in henv.tunnel_env(meta)
    with pytest.raises(henv.HenvError, match="Windows ports"):
        henv.tunnel_env(_meta("ub", driver="remote", remote_host="u@box"))
    monkeypatch.setattr(henv, "refresh_ports", lambda m: False)
    no_ports = _meta("win11", kind="windows", driver="remote", remote_host="u@box", ports={})
    with pytest.raises(henv.HenvError, match="no published ports"):
        henv.tunnel_env(no_ports)
    win = _meta("win11", kind="windows", driver="remote", remote_host="u@box")
    monkeypatch.setattr(henv, "_local_port_busy", lambda port: port == 18006)
    with pytest.raises(henv.HenvError, match="already in use"):
        henv.tunnel_env(win)
    monkeypatch.setattr(henv, "_local_port_busy", lambda port: False)
    started = {}

    class FakePopen:
        pid = 4242

        def __init__(self, argv, **kwargs):
            started.update(argv=argv, kwargs=kwargs)

    monkeypatch.setattr(henv.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(henv.os, "kill", lambda pid, sig: None)
    henv.save_meta(win)
    out = henv.tunnel_env(win)
    assert "pid 4242" in out and "console: http://127.0.0.1:18006/" in out
    assert "-L" in started["argv"] and "127.0.0.1:10022:127.0.0.1:10022" in started["argv"]
    assert started["argv"][-1] == "u@box"
    assert started["kwargs"]["stdin"] == subprocess.DEVNULL
    fresh = henv.load_meta("win11")
    assert fresh["tunnel"]["pid"] == 4242
    assert "tunnel already running" in henv.tunnel_env(fresh)


def test_dispatch_errors_and_prune(tmp_path, monkeypatch):
    ctx = SimpleNamespace(cwd=str(tmp_path))
    res = henv.dispatch({"action": "bogus"}, ctx)
    assert res.is_error and "action must be one of" in res.text
    res = henv.dispatch({"action": "list"}, ctx)
    assert not res.is_error and "no environments yet" in res.text
    res = henv.dispatch({"action": "status"}, ctx)
    assert res.is_error and "`name` is required" in res.text
    res = henv.dispatch({"action": "status", "name": "missing"}, ctx)
    assert res.is_error and "no environment named" in res.text
    res = henv.dispatch({"action": "autostop"}, ctx)
    assert res.text == "nothing to auto-stop"

    now = time.time()
    old = _meta("old", share=str(tmp_path), last_used=now - 40 * 86400)
    pinned = _meta("pinned", share=str(tmp_path), last_used=now - 40 * 86400, pinned=True)
    running = _meta("running", share=str(tmp_path), last_used=now - 40 * 86400)
    recent = _meta("recent", share=str(tmp_path), last_used=now - 5 * 86400)
    for m in (old, pinned, running, recent):
        henv.save_meta(m)
    monkeypatch.setattr(
        henv, "container_state",
        lambda m: "running" if m["name"] == "running" else "stopped",
    )
    monkeypatch.setattr(henv, "_compose_exec", lambda m, sub, **k: subprocess.CompletedProcess(sub, 0, "", ""))
    out = henv.prune_envs(30, _settings())
    assert "pruned: old" in out and "skipped: pinned (pinned)" in out
    assert "running (running)" in out and "recent" not in out
    with pytest.raises(henv.HenvError, match="days must be"):
        henv.prune_envs("soon", _settings())
    with pytest.raises(henv.HenvError, match="days must be >= 0"):
        henv.prune_envs(-1, _settings())


def test_windows_impossible_message_and_virtualization(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    msg = henv._windows_impossible_message(_settings())
    assert "Docker Desktop" in msg and "Docker VMM" in msg and "Sandboxes" in msg
    assert "UTM/Parallels/VMware" in msg and "henv_remote_host" in msg
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(henv, "_has_kvm", lambda: "no /dev/kvm")
    msg = henv._windows_impossible_message(_settings())
    assert "no /dev/kvm" in msg and "Docker Desktop" in msg and "henv_remote_host" in msg

    import platform

    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    virt = tooling.detect_virtualization()
    assert virt.system == "Darwin" and virt.kvm is False and "Darwin" in virt.kvm_detail
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(tooling.os.path, "exists", lambda p: False)
    virt = tooling.detect_virtualization()
    assert virt.kvm is False and "no /dev/kvm" in virt.kvm_detail
    monkeypatch.setattr(tooling.os.path, "exists", lambda p: True)
    monkeypatch.setattr(tooling.os, "access", lambda p, mode: False)
    virt = tooling.detect_virtualization()
    assert virt.kvm is False and "kvm group" in virt.kvm_detail
    monkeypatch.setattr(tooling.os, "access", lambda p, mode: True)
    virt = tooling.detect_virtualization()
    assert virt.kvm is True
    chain = tooling.Toolchain(virt=virt)
    section = tooling.toolchain_section(chain, str(tmp_path))
    assert "virtualization" in section and "KVM available" in section


def test_doctor_henv_checks(monkeypatch, tmp_path):
    from hexiel import doctor

    monkeypatch.setattr(tooling, "detect_virtualization", lambda: tooling.Virtualization(
        system="Linux", kvm=True, kvm_detail="/dev/kvm available (KVM)"
    ))
    cfg = SimpleNamespace(settings=_settings(henv_remote_host=""))
    checks = doctor._henv_checks(cfg, probe=False)
    titles = {c.name: c for c in checks}
    assert titles["henv_windows"].level == doctor.OK
    assert "henv_disk" in titles
    monkeypatch.setattr(tooling, "detect_virtualization", lambda: tooling.Virtualization(
        system="Darwin", kvm=False, kvm_detail="Darwin: no local KVM"
    ))
    cfg = SimpleNamespace(settings=_settings(henv_remote_host="u@box"))
    checks = doctor._henv_checks(cfg, probe=False)
    titles = {c.name: c for c in checks}
    assert titles["henv_windows"].level == doctor.INFO
    assert titles["henv_remote"].level == doctor.OK and "u@box" in titles["henv_remote"].detail


def test_destroy_purge_boolean_is_read_strictly(monkeypatch):
    """A model sending purge="false" (a string) must keep the data: bool("false") is True, so
    reading the flag loosely would delete the disk the caller asked to keep."""
    assert henv._bool_arg(False, "purge", True) is False
    assert henv._bool_arg("false", "purge", True) is False
    assert henv._bool_arg("FALSE", "purge", True) is False
    assert henv._bool_arg("0", "purge", True) is False
    assert henv._bool_arg("no", "purge", True) is False
    assert henv._bool_arg(True, "purge", False) is True
    assert henv._bool_arg("true", "purge", False) is True
    assert henv._bool_arg(None, "purge", True) is True
    with pytest.raises(henv.HenvError, match="must be true or false"):
        henv._bool_arg("maybe", "purge", True)

    # the approval text names the safe action for the same string
    ctx = SimpleNamespace(cwd="/tmp")
    assert "keeping its data" in henv.costly({"action": "destroy", "name": "ub", "purge": "false"}, ctx)

    seen = {}

    def fake_destroy(meta, purge=True):
        seen["purge"] = purge
        return "destroyed"

    monkeypatch.setattr(henv, "destroy_env", fake_destroy)
    monkeypatch.setattr(henv, "load_meta", lambda name: {"name": name, "kind": "linux", "driver": "container"})
    monkeypatch.setattr(henv, "autostop", lambda *a, **k: [])
    monkeypatch.setattr("hexiel.config.load_config", lambda: SimpleNamespace(settings=_settings()))
    out = henv.dispatch({"action": "destroy", "name": "ub", "purge": "false"}, ctx)
    assert seen["purge"] is False
    assert getattr(out, "is_error", False) is False
