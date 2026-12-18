"""henv — hexiel env: persistent named environments for work this OS cannot do natively.

Three drivers behind one lifecycle (create, exec, stop, start, destroy):

  * ``container``       — a Linux container (Docker/Podman + Compose) with the project shared at
                          ``/work`` and a persistent home; works on every Docker host.
  * ``dockur-windows``  — a real Windows VM via the pinned ``dockurr/windows`` image on native
                          Linux Docker with ``/dev/kvm``; first boot installs Windows (10–30 min),
                          then ``henv exec`` talks SSH to the guest with a generated password.
  * ``remote``          — the Windows driver on a Linux + KVM host over SSH: ``DOCKER_HOST=ssh://…``
                          plus remote bind mounts; the fallback for macOS and hosts without KVM.

Docker Desktop's Linux VM, Docker VMM and Docker Sandboxes cannot run Windows guests; when a
Windows VM is not possible the error says so and points at ``henv_remote_host`` or
UTM/Parallels/VMware. State lives in ``home_data_dir()/henv`` (registry.json 0600, per-env
``env.json`` + generated ``compose.yml`` + data dirs). ``autostop`` stops running envs idle longer
than ``henv_idle_minutes`` (default 30; 0 disables), skipping pinned, busy and connected envs.
"""

from __future__ import annotations

import contextlib
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import socket
import string
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([MG])$", re.I)
PORT_RE = re.compile(r"^(\d{1,5})(?::(\d{1,5}))?$")

DEFAULT_LINUX_IMAGE = "ubuntu:24.04"
DEFAULT_WINDOWS_IMAGE = "dockurr/windows:6.06"
DEFAULT_WINDOWS_USER = "hexiel"
WINDOWS_SSH_COMMAND = (
    "powershell -NoProfile -ExecutionPolicy Bypass -Command "
    "\"Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0; "
    "Set-Service sshd -StartupType Automatic; Start-Service sshd; "
    "New-NetFirewallRule -Name sshd -DisplayName 'OpenSSH Server' -Enabled True "
    "-Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 -ErrorAction SilentlyContinue\""
)
ACTIONS = (
    "list", "status", "create", "start", "stop", "restart", "exec", "copy", "logs",
    "pin", "unpin", "destroy", "prune", "tunnel", "autostop",
)


class HenvError(Exception):
    """An expected henv failure: shown to the model as an error result, never a traceback."""


@dataclass
class EnvSpec:
    name: str
    kind: str = "linux"
    image: str = ""
    version: str = "11"
    ram: str = ""
    cpus: int = 0
    disk: str = ""
    share: str = ""
    ports: list = field(default_factory=list)


# ---------------------------------------------------------------- paths, locks, registry


def root() -> Path:
    from .config import home_data_dir

    return home_data_dir() / "henv"


def registry_file() -> Path:
    return root() / "registry.json"


def validate_name(name: str) -> str:
    name = str(name or "").strip()
    if not NAME_RE.match(name):
        raise HenvError(
            f"invalid environment name {name!r}: use 1–32 lowercase letters, digits or hyphens, "
            "starting with a letter or digit (e.g. win11, ubuntu20, build-box)"
        )
    return name


def _env_dir(name: str) -> Path:
    name = validate_name(name)
    return root() / name


def _meta_file(name: str) -> Path:
    return _env_dir(name) / "env.json"


def _compose_file(name: str) -> Path:
    return _env_dir(name) / "compose.yml"


@contextlib.contextmanager
def _locked(path: Path):
    """Advisory file lock (flock on POSIX; msvcrt on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = "fcntl"
        except ImportError:
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            locked = "msvcrt"
        yield
    finally:
        try:
            if locked == "fcntl":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            elif locked == "msvcrt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        os.close(fd)


def _write_private(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def load_registry() -> dict:
    try:
        data = json.loads(registry_file().read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("envs"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "envs": {}}


def _save_registry(data: dict) -> None:
    _write_private(registry_file(), json.dumps(data, indent=2, sort_keys=True) + "\n")


def _summary(meta: dict) -> dict:
    keys = ("name", "kind", "driver", "state", "pinned", "created_at", "last_used", "share", "remote_host")
    return {k: meta.get(k) for k in keys if k in meta}


def load_meta(name: str) -> dict:
    name = validate_name(name)
    try:
        data = json.loads(_meta_file(name).read_text(encoding="utf-8"))
    except OSError:
        raise HenvError(f"no environment named '{name}' — use henv action=list to see them") from None
    except ValueError:
        raise HenvError(f"environment '{name}' has a corrupt env.json") from None
    if not isinstance(data, dict) or not data.get("name"):
        raise HenvError(f"environment '{name}' has an invalid env.json")
    return data


def _load_meta_optional(name: str) -> dict | None:
    try:
        return load_meta(name)
    except HenvError:
        return None


def save_meta(meta: dict) -> None:
    name = validate_name(meta["name"])
    _env_dir(name).mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(_env_dir(name), 0o700)
    except OSError:
        pass
    _write_private(_meta_file(name), json.dumps(meta, indent=2, sort_keys=True) + "\n")
    with _locked(registry_file().with_suffix(".lock")):
        reg = load_registry()
        reg["envs"][name] = _summary(meta)
        _save_registry(reg)


def _patch_meta(name: str, **changes) -> dict:
    meta = load_meta(name)
    meta.update(changes)
    save_meta(meta)
    return meta


def _drop_registry(name: str) -> None:
    with _locked(registry_file().with_suffix(".lock")):
        reg = load_registry()
        if reg["envs"].pop(name, None) is not None:
            _save_registry(reg)


# ---------------------------------------------------------------- sizes, specs


def _norm_size(value, field_name: str) -> str:
    m = SIZE_RE.match(str(value or "").strip())
    if not m:
        raise HenvError(f"{field_name} must be a size like 8G or 8192M, got {value!r}")
    num, unit = m.group(1), m.group(2).upper()
    if float(num) <= 0:
        raise HenvError(f"{field_name} must be greater than zero")
    return f"{num}{unit}"


def _size_gb(value: str) -> float:
    m = SIZE_RE.match(str(value).strip())
    if not m:
        return 0.0
    num, unit = float(m.group(1)), m.group(2).upper()
    return num if unit == "G" else num / 1024.0


def _parse_spec(args: dict, ctx, settings) -> EnvSpec:
    name = validate_name(args.get("name", ""))
    raw_kind = str(args.get("kind") or "linux").strip().lower()
    kind = {"windows": "windows", "win": "windows", "linux": "linux", "container": "linux"}.get(raw_kind)
    if not kind:
        raise HenvError("kind must be 'linux' (container) or 'windows' (VM)")
    spec = EnvSpec(name=name, kind=kind, share=str(args.get("share") or "").strip())
    if kind == "linux":
        image = str(args.get("image") or DEFAULT_LINUX_IMAGE).strip()
        if not IMAGE_RE.match(image):
            raise HenvError(f"invalid image name {image!r} (e.g. ubuntu:24.04, debian:bookworm)")
        spec.image = image
        raw_ports = args.get("ports") or []
        if isinstance(raw_ports, str):
            raw_ports = [p.strip() for p in raw_ports.split(",") if p.strip()]
        for raw in raw_ports:
            m = PORT_RE.match(str(raw).strip())
            if not m:
                raise HenvError(f"ports entries must be PORT or HOST:CONTAINER (e.g. 8080 or 8080:80), got {raw!r}")
            host_p, cont_p = (int(m.group(1)), int(m.group(2) or m.group(1)))
            if not (1 <= host_p <= 65535 and 1 <= cont_p <= 65535):
                raise HenvError(f"port out of range (1-65535): {raw!r}")
            spec.ports.append(f"127.0.0.1:{host_p}:{cont_p}")
        return spec

    spec.version = str(args.get("version") or "11").strip()
    if not VERSION_RE.match(spec.version):
        raise HenvError(f"invalid Windows version {spec.version!r} (e.g. 11, 10, 2022)")
    spec.image = str(getattr(settings, "henv_windows_image", "") or DEFAULT_WINDOWS_IMAGE)
    if not IMAGE_RE.match(spec.image):
        raise HenvError(f"invalid henv_windows_image {spec.image!r} in config.toml")
    spec.ram = _norm_size(args.get("ram") or "8G", "ram")
    if not (_size_gb(spec.ram) >= 1 and _size_gb(spec.ram) <= 256):
        raise HenvError("ram must be between 1G and 256G")
    raw_cpus = args.get("cpus")
    if raw_cpus is None or raw_cpus == "":
        raw_cpus = 4
    try:
        spec.cpus = int(raw_cpus)
    except (TypeError, ValueError):
        raise HenvError(f"cpus must be a whole number 1-64, got {args.get('cpus')!r}") from None
    if not (1 <= spec.cpus <= 64):
        raise HenvError("cpus must be between 1 and 64")
    max_disk = int(getattr(settings, "henv_max_disk_gb", 64) or 64)
    spec.disk = _norm_size(args.get("disk") or f"{max_disk}G", "disk")
    disk_gb = _size_gb(spec.disk)
    if disk_gb < 16:
        raise HenvError("disk must be at least 16G for a Windows VM")
    if disk_gb > max_disk:
        raise HenvError(
            f"disk {spec.disk} is above henv_max_disk_gb = {max_disk} — raise that setting in "
            "config.toml first if you really want a larger VM disk"
        )
    return spec


def _rand_password(length: int = 20) -> str:
    """A Windows-complexity password (upper, lower, digit, symbol) with no quoting/cmd hazards."""
    letters = string.ascii_letters
    digits = string.digits
    symbols = "!@#%^*-_=+"
    chars = [secrets.choice(string.ascii_uppercase), secrets.choice(string.ascii_lowercase),
             secrets.choice(digits), secrets.choice(symbols)]
    alphabet = letters + digits + symbols
    chars += [secrets.choice(alphabet) for _ in range(max(0, length - len(chars)))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


# ---------------------------------------------------------------- capabilities


def _has_kvm() -> str:
    """'' when this Linux host can run a KVM Windows guest, else the reason."""
    if not sys.platform.startswith("linux"):
        return f"this host is {sys.platform}, not Linux"
    if not os.path.exists("/dev/kvm"):
        return "no /dev/kvm (KVM is not available)"
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        return "/dev/kvm is not readable/writable by this user (add the user to the kvm group)"
    if not os.path.exists("/dev/net/tun"):
        return "no /dev/net/tun (load the tun module: sudo modprobe tun)"
    return ""


def _runtime_info():
    """(ContainerRuntime with a compose command, error message)."""
    try:
        from .tooling import _detect_containers

        found = _detect_containers()
    except Exception as exc:  # noqa: BLE001 - detection must never crash the tool
        return None, f"could not detect a container runtime: {exc}"
    if not found:
        return None, ("no container runtime detected (neither docker nor podman) — install Docker "
                      "or Podman with Compose to use henv")
    for rt in found:
        if rt.compose_command:
            return rt, ""
    binary = found[0].binary
    return None, (f"{binary} was found but Compose is missing — install the Compose plugin "
                  f"(`{binary} compose version` must work) to use henv")


def _ssh_base(host: str, timeout: int = 10) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}", host]


def _remote_probe(host: str, need_kvm: bool = True):
    """(ok, info, error): key-based SSH, Docker + Compose on the remote Linux host, paths, resources."""
    if not host:
        return False, {}, ""
    if not shutil.which("ssh"):
        return False, {}, "henv_remote_host needs the ssh client installed locally"
    script = "\n".join([
        "printf 'HOME=%s\\n' \"$HOME\"",
        "command -v docker >/dev/null 2>&1 && echo DOCKER=1 || echo DOCKER=0",
        "docker compose version >/dev/null 2>&1 && echo COMPOSE=1 || echo COMPOSE=0",
        "docker info >/dev/null 2>&1 && echo DOCKERRUN=1 || echo DOCKERRUN=0",
        "test -e /dev/kvm && echo KVM=1 || echo KVM=0",
        "test -e /dev/net/tun && echo TUN=1 || echo TUN=0",
        "echo __DF__",
        "df -Pk \"$HOME\" 2>/dev/null || true",
        "echo __MEM__",
        "head -n 3 /proc/meminfo 2>/dev/null || true",
    ])
    proc = _run(_ssh_base(host, 8) + [script], timeout=20)
    if proc.returncode != 0:
        detail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip().splitlines()
        last = detail[-1].strip()[:200] if detail else "ssh failed"
        return False, {}, (
            f"cannot reach remote host {host} over SSH with key authentication ({last}) — "
            "check henv_remote_host and make sure your SSH key is in the host's authorized_keys"
        )
    text = proc.stdout or ""
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line and not line.startswith("__"):
            k, v = line.split("=", 1)
            parsed[k.strip()] = v.strip()
    df_kb = 0
    if "__DF__" in text:
        block = text.split("__DF__", 1)[1].split("__MEM__", 1)[0].strip().splitlines()
        if len(block) >= 2 and len(block[1].split()) >= 4:
            try:
                df_kb = int(block[1].split()[3])
            except ValueError:
                df_kb = 0
    mem_kb = 0
    if "__MEM__" in text:
        for line in text.split("__MEM__", 1)[1].splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    mem_kb = int(parts[1])
    problems = []
    if parsed.get("DOCKER") != "1" or parsed.get("COMPOSE") != "1":
        problems.append("Docker with Compose is not installed for that user")
    elif parsed.get("DOCKERRUN") != "1":
        problems.append("that user cannot reach the Docker daemon (add them to the docker group)")
    if need_kvm:
        if parsed.get("KVM") != "1":
            problems.append("no /dev/kvm on the remote host")
        if parsed.get("TUN") != "1":
            problems.append("no /dev/net/tun on the remote host")
    home = parsed.get("HOME", "").strip()
    if not home.startswith("/"):
        problems.append("could not read the remote home directory")
    if problems:
        return False, {}, f"remote host {host}: " + "; ".join(problems)
    return True, {"home": home, "df_kb": df_kb, "mem_kb": mem_kb}, ""


def _windows_impossible_message(settings) -> str:
    if sys.platform.startswith("linux"):
        reason = _has_kvm()
        return (
            f"Windows VMs via dockur/windows need a native Linux Docker host with KVM and "
            f"`/dev/kvm` + `/dev/net/tun`; {reason or 'this host is not ready'}. Docker Desktop's "
            "Linux VM, Docker VMM and Docker Sandboxes cannot run Windows guests. Enable KVM "
            "(virtualization in BIOS, kvm module, or join the kvm group), or set "
            "henv_remote_host = \"user@linux-host\" in config.toml to run the VM on a Linux box "
            "with KVM. Linux environments (kind=linux) still work as containers on this machine."
        )
    return (
        "Windows VMs must run on a Linux host with KVM: Docker Desktop's Linux VM, Docker VMM "
        "and Docker Sandboxes cannot run Windows guests. Set henv_remote_host = "
        "\"user@linux-host\" in config.toml (SSH key access; Docker + /dev/kvm there) to run the "
        "VM remotely, or use UTM/Parallels/VMware Fusion manually. Linux environments "
        "(kind=linux) still work as local containers."
    )


def _backend(kind: str, settings) -> dict:
    """Resolve the driver for a new environment: {driver, runtime, remote_host, remote_home, remote_info}."""
    host = str(getattr(settings, "henv_remote_host", "") or "").strip()
    if kind == "linux":
        rt, err = _runtime_info()
        if not rt:
            raise HenvError(err)
        return {"driver": "container", "runtime": rt, "remote_host": "", "remote_home": "", "remote_info": {}}
    rt, err = _runtime_info()
    if not rt:
        raise HenvError(err)
    linux = sys.platform.startswith("linux")
    if linux and _has_kvm():
        if host:
            ok, info, perr = _remote_probe(host, need_kvm=True)
            if not ok:
                raise HenvError(perr)
            return {"driver": "remote", "runtime": rt, "remote_host": host,
                    "remote_home": info["home"], "remote_info": info}
        raise HenvError(_windows_impossible_message(settings))
    if linux:
        return {"driver": "dockur-windows", "runtime": rt, "remote_host": "", "remote_home": "", "remote_info": {}}
    if host:
        ok, info, perr = _remote_probe(host, need_kvm=True)
        if not ok:
            raise HenvError(perr)
        return {"driver": "remote", "runtime": rt, "remote_host": host,
                "remote_home": info["home"], "remote_info": info}
    raise HenvError(_windows_impossible_message(settings))


def _remote_dir(remote_home: str, name: str) -> str:
    return posixpath.join(remote_home.rstrip("/"), ".local/share/hexiel/henv", name)


def _resolve_share(raw_share: str, ctx, backend: dict, name: str) -> str:
    if backend["driver"] == "remote":
        home = backend["remote_home"]
        default = posixpath.join(_remote_dir(home, name), "share")
        raw = (raw_share or "").strip()
        if not raw:
            return default
        if raw == "~" or raw.startswith("~/"):
            return posixpath.join(home.rstrip("/"), raw[2:].lstrip("/")) if raw.startswith("~/") else home
        if not raw.startswith("/"):
            raise HenvError(
                f"share for a remote host must be an absolute path or ~/... on that host, got {raw!r}"
            )
        return posixpath.normpath(raw)
    raw = (raw_share or "").strip() or getattr(ctx, "cwd", ".") or "."
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = Path(getattr(ctx, "cwd", ".")) / p
    return str(p.resolve())


# ---------------------------------------------------------------- process helpers


def _run(argv, *, env=None, timeout: int = 120, input: str | None = None, cwd=None, stop=None):
    from .tools import ToolCancelled, run_cancellable

    try:
        return run_cancellable(argv, cwd=cwd, timeout=timeout, stop=stop, input=input, env=env)
    except ToolCancelled:
        raise
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return subprocess.CompletedProcess(argv, 124, out, (err + f"\n(timed out after {timeout}s)").strip())
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def _runtime_env(remote_host: str = "") -> dict:
    env = os.environ.copy()
    if remote_host:
        env["DOCKER_HOST"] = f"ssh://{remote_host}"
    return env


def _combined(proc) -> str:
    out = proc.stdout or ""
    err = proc.stderr or ""
    return (out + ("\n" + err if err.strip() else "")).strip()


def _ssh_run(host: str, cmd: str, *, timeout: int = 30, input: str | None = None, stop=None):
    return _run(_ssh_base(host, 10) + [cmd], timeout=timeout, input=input, stop=stop)


def _ssh_mkdir(host: str, path: str) -> None:
    proc = _ssh_run(host, f"umask 077 && mkdir -p {shlex.quote(path)}", timeout=30)
    if proc.returncode != 0:
        raise HenvError(f"remote host {host}: could not create {path}: {_combined(proc)[-300:]}")


def _ssh_write(host: str, path: str, text: str) -> None:
    parent = posixpath.dirname(path)
    cmd = f"umask 077 && mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(path)}"
    proc = _ssh_run(host, cmd, timeout=30, input=text)
    if proc.returncode != 0:
        raise HenvError(f"remote host {host}: could not write {path}: {_combined(proc)[-300:]}")


def _ssh_rm(host: str, path: str) -> None:
    if not path.startswith("/") or "\n" in path or path in ("/", "/*"):
        raise HenvError(f"refusing to delete unexpected remote path {path!r}")
    proc = _ssh_run(host, f"rm -rf -- {shlex.quote(path)}", timeout=120)
    if proc.returncode != 0:
        raise HenvError(f"remote host {host}: could not delete {path}: {_combined(proc)[-300:]}")


# ---------------------------------------------------------------- compose generation


def _q(value) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def compose_text(meta: dict) -> str:
    """The generated compose file for one environment (deterministic; safe to show in tests)."""
    name = meta["name"]
    remote = meta.get("driver") == "remote"
    data_dir = meta.get("remote_dir") if remote and meta.get("remote_dir") else str(_env_dir(name))
    if meta["kind"] == "linux":
        return _linux_compose(meta, data_dir)
    return _windows_compose(meta, data_dir)


def _linux_compose(meta: dict, data_dir: str) -> str:
    lines = [
        "services:",
        "  env:",
        f"    image: {_q(meta.get('image') or DEFAULT_LINUX_IMAGE)}",
        f"    container_name: {_q(meta['container_name'])}",
        "    command: [\"sleep\", \"infinity\"]",
        "    init: true",
        "    working_dir: /work",
        "    environment:",
        f"      HENV_ENV: {_q(meta['name'])}",
        "      DEBIAN_FRONTEND: \"noninteractive\"",
        "    volumes:",
        f"      - {_q(str(meta['share']) + ':/work')}",
        f"      - {_q(posixpath.join(data_dir, 'home') + ':/root')}",
    ]
    if meta.get("ports"):
        lines.append("    ports:")
        for p in meta["ports"]:
            lines.append(f"      - {_q(p)}")
    lines += ["    stop_grace_period: 30s", "    restart: \"no\"", ""]
    return "\n".join(lines)


def _windows_compose(meta: dict, data_dir: str) -> str:
    lines = [
        "services:",
        "  env:",
        f"    image: {_q(meta.get('image') or DEFAULT_WINDOWS_IMAGE)}",
        f"    container_name: {_q(meta['container_name'])}",
        "    environment:",
        f"      VERSION: {_q(meta.get('version') or '11')}",
        f"      RAM_SIZE: {_q(meta.get('ram') or '8G')}",
        f"      CPU_CORES: {_q(meta.get('cpus') or 4)}",
        f"      DISK_SIZE: {_q(meta.get('disk') or '64G')}",
        f"      USERNAME: {_q(meta.get('username') or DEFAULT_WINDOWS_USER)}",
        f"      PASSWORD: {_q(meta.get('password') or '')}",
        f"      COMMAND: {_q(WINDOWS_SSH_COMMAND)}",
        "    devices:",
        "      - \"/dev/kvm\"",
        "      - \"/dev/net/tun\"",
        "    cap_add:",
        "      - NET_ADMIN",
        "    ports:",
        "      - \"127.0.0.1::8006\"",
        "      - \"127.0.0.1::3389\"",
        "      - \"127.0.0.1::22\"",
        "    volumes:",
        f"      - {_q(posixpath.join(data_dir, 'storage') + ':/storage')}",
        f"      - {_q(str(meta['share']) + ':/shared')}",
        "    stop_grace_period: 2m",
        "    restart: \"no\"",
        "",
    ]
    return "\n".join(lines)


def _seed_dirs(meta: dict) -> None:
    name = meta["name"]
    remote = meta.get("driver") == "remote"
    if remote:
        host = meta["remote_host"]
        data_dir = meta["remote_dir"]
        paths = [data_dir, meta["share"]]
        if meta["kind"] == "linux":
            paths.append(posixpath.join(data_dir, "home"))
        else:
            paths.append(posixpath.join(data_dir, "storage"))
        for path in paths:
            _ssh_mkdir(host, path)
        return
    envdir = _env_dir(name)
    envdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(envdir, 0o700)
    except OSError:
        pass
    Path(meta["share"]).mkdir(parents=True, exist_ok=True)
    if meta["kind"] == "linux":
        (envdir / "home").mkdir(parents=True, exist_ok=True)
    else:
        (envdir / "storage").mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(envdir / ("home" if meta["kind"] == "linux" else "storage"), 0o700)
    except OSError:
        pass


def write_compose(meta: dict) -> None:
    text = compose_text(meta)
    path = _compose_file(meta["name"])
    _write_private(path, text, 0o600)
    if meta.get("driver") == "remote":
        _ssh_write(meta["remote_host"], posixpath.join(meta["remote_dir"], "compose.yml"), text)


def _compose_argv(meta: dict, *sub: str) -> list[str]:
    runtime, err = _runtime_info()
    if not runtime:
        raise HenvError(err)
    path = _compose_file(meta["name"])
    if not path.exists():
        write_compose(meta)
    return [*runtime.compose_command, "-p", f"henv-{meta['name']}", "-f", str(path), *sub]


def _compose_exec(meta: dict, sub: list[str], *, timeout: int = 300, input: str | None = None, stop=None):
    argv = _compose_argv(meta, *sub)
    return _run(argv, env=_runtime_env(meta.get("remote_host", "")), timeout=timeout, input=input, stop=stop)


def _docker_exec(meta: dict, argv: list[str], *, timeout: int = 300, input: str | None = None, stop=None):
    runtime, err = _runtime_info()
    if not runtime:
        raise HenvError(err)
    return _run([runtime.binary, *argv], env=_runtime_env(meta.get("remote_host", "")),
                timeout=timeout, input=input, stop=stop)


# ---------------------------------------------------------------- container state / ports


def container_state(meta: dict) -> str:
    """running | stopped | missing | unknown, queried from the container runtime."""
    try:
        proc = _docker_exec(
            meta, ["inspect", "--format", "{{.State.Status}}", meta["container_name"]], timeout=20
        )
    except Exception:  # noqa: BLE001
        return "unknown"
    if proc.returncode != 0:
        text = ((proc.stderr or "") + (proc.stdout or "")).lower()
        if "no such" in text or "not found" in text:
            return "missing"
        return "unknown"
    status = (proc.stdout or "").strip().splitlines()
    status = status[-1].strip().lower() if status else ""
    if status == "running":
        return "running"
    if status in ("exited", "created", "paused", "dead", "removing"):
        return "stopped"
    return status or "unknown"


def _parse_port(value: str) -> int | None:
    value = (value or "").strip().splitlines()[-1].strip() if (value or "").strip() else ""
    if not value:
        return None
    try:
        return int(value.rsplit(":", 1)[-1])
    except ValueError:
        return None


def refresh_ports(meta: dict) -> bool:
    """Read the host loopback ports Docker chose for the Windows service (8006/3389/22)."""
    if meta.get("kind") != "windows":
        return False
    want = {"console": "8006", "rdp": "3389", "ssh": "22"}
    ports = dict(meta.get("ports") or {})
    old = dict(ports)
    for key, internal in want.items():
        if ports.get(key):
            continue
        try:
            proc = _compose_exec(meta, ["port", "env", internal], timeout=30)
        except Exception:  # noqa: BLE001
            continue
        if proc.returncode == 0:
            port = _parse_port(proc.stdout)
            if port:
                ports[key] = port
    meta["ports"] = ports
    return ports != old


# ---------------------------------------------------------------- descriptions


def _age(ts) -> str:
    try:
        delta = max(0.0, time.time() - float(ts))
    except (TypeError, ValueError):
        return "never"
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def _human_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "K", "M", "G", "T"):
        if value < 1024 or unit == "T":
            return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
        value /= 1024
    return f"{n}B"


def _dir_size(path: Path) -> int:
    total = 0
    seen = 0
    try:
        for base, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
            for name in files:
                try:
                    total += (Path(base) / name).stat().st_size
                except OSError:
                    pass
                seen += 1
                if seen > 20000:
                    return total
    except OSError:
        pass
    return total


def _kind_label(meta: dict) -> str:
    if meta.get("kind") == "windows":
        return f"Windows {meta.get('version', '11')} VM"
    return f"Linux container ({meta.get('image', DEFAULT_LINUX_IMAGE)})"


def _is_remote(meta: dict) -> bool:
    return meta.get("driver") == "remote"


def _auto_stop_note(meta: dict, state: str, settings) -> str:
    idle = int(getattr(settings, "henv_idle_minutes", 30) or 0)
    if idle <= 0:
        return "auto-stop off (henv_idle_minutes = 0)"
    if meta.get("pinned"):
        return "pinned (exempt from auto-stop)"
    if state != "running":
        return "auto-stop paused (not running)"
    left = idle * 60 - (time.time() - float(meta.get("last_used") or 0))
    if left <= 0:
        return "idle — stops on the next auto-stop check"
    if left >= 60:
        return f"auto-stops in {int(left // 60)}m idle (henv_idle_minutes = {idle})"
    return f"auto-stops in {int(left)}s idle (henv_idle_minutes = {idle})"


def _connection_note(meta: dict) -> str:
    parts = []
    if meta.get("kind") == "windows":
        ports = meta.get("ports") or {}
        if ports.get("console"):
            parts.append(f"console http://127.0.0.1:{ports['console']}/")
        if ports.get("rdp"):
            parts.append(f"rdp 127.0.0.1:{ports['rdp']}")
        if ports.get("ssh"):
            parts.append(f"ssh 127.0.0.1:{ports['ssh']}")
    else:
        for p in meta.get("ports") or []:
            bits = str(p).split(":")
            if len(bits) >= 2:
                parts.append(f"port {bits[-2]}:{bits[-1]}")
    if _is_remote(meta) and parts:
        return "on " + meta.get("remote_host", "the remote host") + ": " + ", ".join(parts) + \
               f" (run henv action=tunnel name={meta['name']} to forward them locally)"
    return ", ".join(parts)


# ---------------------------------------------------------------- ssh into a Windows guest


@contextlib.contextmanager
def _askpass_env(password: str):
    tempdir = tempfile.mkdtemp(prefix="henv-ssh-")
    try:
        helper = Path(tempdir) / "askpass.sh"
        helper.write_text("#!/bin/sh\nprintf '%s\\n' \"$HENV_SSH_PASSWORD\"\n", encoding="utf-8")
        os.chmod(tempdir, 0o700)
        os.chmod(helper, 0o700)
        env = os.environ.copy()
        env.update({
            "HENV_SSH_PASSWORD": password,
            "SSH_ASKPASS": str(helper),
            "SSH_ASKPASS_REQUIRE": "force",
            "DISPLAY": env.get("DISPLAY") or ":0",
        })
        yield env
    finally:
        shutil.rmtree(tempdir, ignore_errors=True)


def _guest_ssh_argv(meta: dict, cmd: str) -> list[str]:
    port = int((meta.get("ports") or {}).get("ssh") or 0)
    if not port:
        raise HenvError(
            f"environment '{meta['name']}' has no Windows SSH port yet — run henv action=status "
            f"name={meta['name']} (the VM may still be installing)"
        )
    opts = [
        "-p", str(port),
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "ConnectTimeout=10",
        "-o", "PreferredAuthentications=password",
        "-o", "PubkeyAuthentication=no",
        "-o", "NumberOfPasswordPrompts=1",
    ]
    if _is_remote(meta):
        host = meta["remote_host"]
        proxy = f"ssh -o BatchMode=yes -o ConnectTimeout=10 -W 127.0.0.1:{port} {shlex.quote(host)}"
        opts += ["-o", f"ProxyCommand={proxy}"]
    return ["ssh", *opts, f"{meta.get('username') or DEFAULT_WINDOWS_USER}@127.0.0.1", cmd]


def guest_ssh(meta: dict, cmd: str, *, timeout: int = 60, stdin: str | None = None, stop=None):
    argv = _guest_ssh_argv(meta, cmd)
    with _askpass_env(str(meta.get("password") or "")) as env:
        return _run(argv, env=env, timeout=timeout, input=stdin, stop=stop)


def _windows_ssh_ready(meta: dict, timeout: int = 10) -> bool:
    if meta.get("kind") != "windows":
        return True
    if not (meta.get("ports") or {}).get("ssh"):
        if refresh_ports(meta):
            save_meta(meta)
    if not (meta.get("ports") or {}).get("ssh"):
        return False
    try:
        proc = guest_ssh(meta, "cmd /c echo henv-ready", timeout=timeout)
    except Exception:  # noqa: BLE001
        return False
    return proc.returncode == 0 and "henv-ready" in (proc.stdout or "")


def _windows_progress(meta: dict) -> str:
    try:
        proc = _docker_exec(meta, ["logs", "--tail", "60", meta["container_name"]], timeout=20)
    except Exception:  # noqa: BLE001
        return ""
    text = _combined(proc)
    chunks = []
    for raw in text.replace("\r", "\n").splitlines():
        line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw).strip()
        if line:
            chunks.append(line)
    if not chunks:
        return ""
    return chunks[-1][:180]


# ---------------------------------------------------------------- lifecycle


def _label_ports(meta: dict) -> str:
    return _connection_note(meta)


def _ensure_timer(settings) -> str:
    if int(getattr(settings, "henv_idle_minutes", 30) or 0) <= 0:
        return ""
    try:
        from . import jobs

        if jobs.installed():
            return ""
        return f"\nauto-stop timer installed: {jobs.install()}"
    except Exception as exc:  # noqa: BLE001 - timer install is helpful, not required for create
        return f"\n(auto-stop timer not installed: {exc})"


def _check_windows_resources(spec: EnvSpec, backend: dict, ctx) -> None:
    need_disk_kb = int(_size_gb(spec.disk) * 1024 * 1024)
    need_ram_kb = int(_size_gb(spec.ram) * 1024 * 1024)
    if backend["driver"] == "remote":
        info = backend.get("remote_info") or {}
        host = backend.get("remote_host", "remote host")
        df_kb = int(info.get("df_kb") or 0)
        if df_kb and df_kb < need_disk_kb:
            raise HenvError(
                f"remote host {host} has only {df_kb / 1048576:.1f}G free at $HOME, but the VM disk "
                f"needs {spec.disk} — free space there or request a smaller disk"
            )
        mem_kb = int(info.get("mem_kb") or 0)
        if mem_kb and mem_kb < need_ram_kb:
            raise HenvError(
                f"remote host {host} has only {mem_kb / 1048576:.1f}G RAM, less than ram={spec.ram}"
            )
        return
    env_root = root()
    probe = env_root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(str(probe)).free
    except OSError:
        free = 0
    if free and free < need_disk_kb * 1024:
        raise HenvError(
            f"only {free / 1e9:.1f}G free at {probe}, but the VM disk needs {spec.disk} — free "
            "space or request a smaller disk (or raise henv_max_disk_gb for a larger one)"
        )
    try:
        if sys.platform.startswith("linux"):
            total_bytes = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        elif sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5)
            total_bytes = int(out.stdout.strip() or 0)
        else:
            total_bytes = 0
    except (ValueError, OSError, subprocess.SubprocessError):
        total_bytes = 0
    if total_bytes and total_bytes < need_ram_kb * 1024:
        raise HenvError(
            f"ram={spec.ram} is more than this machine's total RAM ({total_bytes / 1e9:.1f}G) — "
            "choose a smaller ram size"
        )


def _spec_matches(meta: dict, spec: EnvSpec, share: str) -> bool:
    if meta.get("kind") != spec.kind or meta.get("share") != share:
        return False
    if spec.kind == "linux":
        return meta.get("image") == spec.image and list(meta.get("ports") or []) == list(spec.ports)
    return (
        meta.get("version") == spec.version
        and meta.get("ram") == spec.ram
        and int(meta.get("cpus") or 0) == spec.cpus
        and meta.get("disk") == spec.disk
        and meta.get("image") == spec.image
    )


def _share_for_existing(existing: dict, spec: EnvSpec, ctx, settings) -> str:
    backend = {"driver": existing.get("driver", "container"),
               "remote_home": existing.get("remote_home", "")}
    return _resolve_share(spec.share, ctx, backend, spec.name)


def _cleanup_failed_create(meta: dict, nested: bool = True) -> None:
    try:
        if nested:
            _compose_exec(meta, ["down", "--remove-orphans"], timeout=120)
    except Exception:  # noqa: BLE001
        pass
    if _is_remote(meta):
        try:
            if meta.get("remote_dir"):
                _ssh_rm(meta["remote_host"], meta["remote_dir"])
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            envdir = _env_dir(meta["name"])
            if envdir.exists() and envdir.parent.resolve() == root().resolve():
                shutil.rmtree(envdir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass


def create_env(args: dict, ctx, settings) -> str:
    spec = _parse_spec(args, ctx, settings)
    name = spec.name
    existing = _load_meta_optional(name)
    if existing:
        share = _share_for_existing(existing, spec, ctx, settings)
        if not _spec_matches(existing, spec, share):
            raise HenvError(
                f"environment '{name}' already exists with a different spec — destroy it first "
                f"(henv action=destroy name={name}) or choose another name"
            )
        state = container_state(existing)
        if state != "unknown":
            existing["state"] = state
        return (f"environment '{name}' already exists — nothing changed "
                f"(use henv action=status name={name} to inspect it)\n"
                f"{_brief(existing, settings, state)}")

    env_dir = _env_dir(name)
    if env_dir.exists() and any(env_dir.iterdir()):
        raise HenvError(
            f"data directory {env_dir} already exists without registry metadata — remove it "
            "manually or choose another name"
        )
    with _locked(registry_file().with_suffix(".lock")):
        reg = load_registry()
        count = len(reg.get("envs") or {})
    max_count = max(1, int(getattr(settings, "henv_max_count", 3) or 3))
    if count >= max_count:
        raise HenvError(
            f"already have {count} environment(s) (henv_max_count = {max_count}) — destroy an "
            "old one first (henv action=list) or raise henv_max_count in config.toml"
        )

    backend = _backend(spec.kind, settings)
    driver = backend["driver"]
    share = _resolve_share(spec.share, ctx, backend, name)
    remote_dir = _remote_dir(backend["remote_home"], name) if driver == "remote" else ""
    if driver == "remote":
        exists = _ssh_run(backend["remote_host"], f"test -e {shlex.quote(remote_dir)} && echo yes || true", timeout=20)
        if "yes" in (exists.stdout or ""):
            raise HenvError(
                f"remote directory {remote_dir} on {backend['remote_host']} already exists without "
                "local metadata — remove it there or choose another name"
            )
    if spec.kind == "windows":
        _check_windows_resources(spec, backend, ctx)

    now = time.time()
    meta = {
        "name": name,
        "kind": spec.kind,
        "driver": driver,
        "container_name": f"henv-{name}",
        "share": share,
        "remote_host": backend["remote_host"],
        "remote_home": backend["remote_home"],
        "remote_dir": remote_dir,
        "created_at": now,
        "last_used": now,
        "state": "running",
        "pinned": False,
        "busy_until": 0,
        "last_stop_reason": "",
    }
    if spec.kind == "linux":
        meta.update({"image": spec.image, "ports": list(spec.ports)})
    else:
        meta.update({
            "image": spec.image,
            "version": spec.version,
            "ram": spec.ram,
            "cpus": spec.cpus,
            "disk": spec.disk,
            "username": DEFAULT_WINDOWS_USER,
            "password": _rand_password(),
            "ports": {},
        })

    try:
        _seed_dirs(meta)
        write_compose(meta)
        proc = _compose_exec(meta, ["up", "-d"], timeout=1800)
        if proc.returncode != 0:
            raise HenvError(f"docker compose up failed for '{name}':\n{_combined(proc)[-3000:]}")
        if spec.kind == "windows":
            refresh_ports(meta)
        save_meta(meta)
    except Exception as exc:
        _cleanup_failed_create(meta)
        if isinstance(exc, HenvError):
            raise
        raise HenvError(f"could not create environment '{name}': {exc}") from exc

    lines = [f"created {_kind_label(meta)} '{name}' ({driver})"]
    if spec.kind == "linux":
        lines.append(f"share: {share} -> /work; persistent home: {_env_dir(name) / 'home'} -> /root")
        lines.append(f"run a command: henv action=exec name={name} cmd=\"uname -a\"")
    else:
        lines.append(
            f"image {meta['image']}; {meta['ram']} RAM, {meta['cpus']} CPU(s), {meta['disk']} disk; "
            f"share: {share} (guest Z:\\ / \\\\host.lan\\Data)"
        )
        lines.append(
            "first boot installs Windows — 10–30 min; henv action=status (or action=logs) shows "
            "progress; henv action=exec works once SSH is ready"
        )
        if meta.get("ports"):
            lines.append(_label_ports(meta))
        lines.append(f"guest credentials are in {_env_dir(name) / 'env.json'} (user {DEFAULT_WINDOWS_USER})")
    lines.append(f"auto-stop: {_auto_stop_note(meta, 'running', settings)}")
    timer = _ensure_timer(settings)
    return "\n".join(lines) + timer


def _brief(meta: dict, settings, state: str | None = None) -> str:
    state = state or container_state(meta)
    shown = {"missing": "container missing"}.get(state, state)
    if state == "stopped" and meta.get("last_stop_reason") == "idle":
        shown = "stopped (auto-stopped idle)"
    bits = [f"{meta['name']}", f"{meta.get('kind', 'linux')}", shown, f"driver={meta.get('driver', '?')}",
            f"share={meta.get('share', '')}"]
    if meta.get("kind") == "windows":
        ports = meta.get("ports") or {}
        if ports:
            bits.append(f"console=127.0.0.1:{ports.get('console')} ssh=127.0.0.1:{ports.get('ssh')}")
        bits.append(f"{meta.get('ram', '')}/{meta.get('cpus', '')}c/{meta.get('disk', '')}")
    else:
        bits.append(str(meta.get("image", "")))
    if not _is_remote(meta):
        try:
            size = _dir_size(_env_dir(meta["name"]))
            bits.append(f"data={_human_size(size)}")
        except Exception:  # noqa: BLE001
            pass
    bits.append(f"last used {_age(meta.get('last_used'))}")
    if meta.get("pinned"):
        bits.append("pinned")
    bits.append(_auto_stop_note(meta, state, settings))
    return "  ".join(str(b) for b in bits if b)


def list_envs(settings) -> str:
    reg = load_registry()
    names = sorted(reg.get("envs") or {})
    if not names:
        return ("no environments yet — create one with henv action=create name=win11 kind=windows "
                "(or kind=linux image=ubuntu:24.04)")
    lines = []
    for name in names:
        try:
            meta = load_meta(name)
        except HenvError:
            continue
        lines.append(_brief(meta, settings))
    return "\n".join(lines) if lines else "no environments found (registry is empty or stale)"


def status_env(meta: dict, settings) -> str:
    name = meta["name"]
    state = container_state(meta)
    if state == "unknown":
        state = meta.get("state", "unknown")
    lines = [f"{name}: {_kind_label(meta)} ({meta.get('driver', '?')})"]
    if state == "missing":
        lines.append("state: container missing — create a new environment or destroy this one")
    elif state == "stopped":
        reason = f" ({meta.get('last_stop_reason')} stop)" if meta.get("last_stop_reason") else ""
        lines.append(f"state: stopped{reason} — disk and installed software preserved; start resumes")
    elif meta.get("kind") == "windows":
        if refresh_ports(meta):
            save_meta(meta)
        if _windows_ssh_ready(meta):
            lines.append("state: ready — Windows is running and SSH accepts commands")
        else:
            lines.append("state: installing/starting — first boot installs Windows (10–30 min); "
                         "SSH is not ready yet")
            progress = _windows_progress(meta)
            if progress:
                lines.append(f"progress: {progress}")
    else:
        lines.append("state: running")
    if meta.get("kind") == "windows":
        lines.append(
            f"resources: {meta.get('ram')} RAM, {meta.get('cpus')} CPU(s), {meta.get('disk')} disk, "
            f"image {meta.get('image')}"
        )
        share = meta.get("share", "")
        lines.append(f"share: {share} (in the guest: Z:\\ and \\\\host.lan\\Data)")
        ports = meta.get("ports") or {}
        if ports:
            if _is_remote(meta):
                lines.append(
                    "remote ports on " + meta.get("remote_host", "?") + ": "
                    + ", ".join(f"{k} 127.0.0.1:{p}" for k, p in ports.items())
                    + f" — run henv action=tunnel name={name} to forward them locally"
                )
            else:
                if ports.get("console"):
                    lines.append(f"console: http://127.0.0.1:{ports['console']}/  (web VNC console)")
                if ports.get("rdp"):
                    lines.append(f"rdp: 127.0.0.1:{ports['rdp']}")
                if ports.get("ssh"):
                    lines.append(f"ssh: 127.0.0.1:{ports['ssh']} (user {meta.get('username')})")
        tunnel = meta.get("tunnel") or {}
        if tunnel:
            lines.append(f"tunnel: pid {tunnel.get('pid')} -> local ports "
                         + ", ".join(f"{k} 127.0.0.1:{p}" for k, p in (tunnel.get("ports") or {}).items()))
        lines.append(f"credentials: {_env_dir(name) / 'env.json'} (user {meta.get('username')})")
    else:
        lines.append(f"image: {meta.get('image')}")
        lines.append(f"share: {meta.get('share')} -> /work")
        lines.append(f"home: {_env_dir(name) / 'home'} -> /root (persistent)")
        if meta.get("ports"):
            lines.append("ports: " + ", ".join(str(p) for p in meta["ports"]))
    if not _is_remote(meta):
        size = _dir_size(_env_dir(name))
        lines.append(f"data: {_human_size(size)} at {_env_dir(name)}")
    else:
        lines.append(f"remote data: {meta.get('remote_dir')} on {meta.get('remote_host')}")
    lines.append(f"last used: {_age(meta.get('last_used'))}; {_auto_stop_note(meta, state, settings)}")
    lines.append(f"created: {time.strftime('%Y-%m-%d %H:%M', time.localtime(float(meta.get('created_at') or 0)))}")
    return "\n".join(lines)


def start_env(meta: dict, settings) -> str:
    name = meta["name"]
    state = container_state(meta)
    if state == "running":
        meta = _patch_meta(name, state="running", last_used=time.time())
        return f"environment '{name}' is already running\n{_brief(meta, settings, 'running')}"
    proc = _compose_exec(meta, ["up", "-d"], timeout=900)
    if proc.returncode != 0:
        raise HenvError(f"could not start '{name}':\n{_combined(proc)[-3000:]}")
    if meta.get("kind") == "windows":
        refresh_ports(meta)
    meta = _patch_meta(name, state="running", last_used=time.time(), last_stop_reason="")
    if meta.get("kind") == "windows":
        ready = _windows_ssh_ready(meta, timeout=8)
        extra = ("Windows is ready — henv action=exec works" if ready
                 else "Windows is booting/installing; check henv action=status before exec")
    else:
        extra = f"share {meta.get('share')} is at /work; persistent home is /root"
    return f"started {_kind_label(meta)} '{name}'\n{extra}\n{_label_ports(meta)}".rstrip()


def stop_env(meta: dict, reason: str = "user") -> str:
    name = meta["name"]
    state = container_state(meta)
    if state == "missing":
        _patch_meta(name, state="stopped")
        return (f"environment '{name}' has no container (already removed); metadata marked stopped "
                f"— destroy it to clear the data directory")
    if state == "stopped":
        _patch_meta(name, state="stopped")
        return f"environment '{name}' is already stopped"
    proc = _compose_exec(meta, ["stop"], timeout=300)
    if proc.returncode != 0:
        raise HenvError(f"could not stop '{name}':\n{_combined(proc)[-3000:]}")
    _patch_meta(name, state="stopped", last_stop_reason=reason)
    if reason == "idle":
        return f"auto-stopped '{name}' after idle time"
    return (f"stopped {_kind_label(meta)} '{name}' — container, disk and installed software are "
            f"kept; start resumes, destroy deletes")


def restart_env(meta: dict, settings) -> str:
    stop_env(meta, reason="user")
    fresh = load_meta(meta["name"])
    return start_env(fresh, settings)


def pin_env(meta: dict, pinned: bool) -> str:
    _patch_meta(meta["name"], pinned=pinned)
    if pinned:
        return f"pinned '{meta['name']}' — exempt from auto-stop"
    return f"unpinned '{meta['name']}' — auto-stop applies again"


def _parse_timeout(args: dict, default: float) -> float:
    from .tools import SHELL_TIMEOUT_CAP, tool_timeout

    return tool_timeout(args.get("timeout"), default, SHELL_TIMEOUT_CAP)


def _bool_arg(value, field_name: str, default: bool = False) -> bool:
    """A boolean tool argument, read strictly.

    Models often send `"false"` (a string) for a boolean — and `bool("false")` is True, so a
    `destroy ... purge="false"` would delete the disk the caller asked to keep. Only a real bool is
    accepted; the common true/false spellings a model might emit are mapped explicitly, and anything
    else is refused rather than guessed at."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off"):
        return False
    raise HenvError(f"{field_name} must be true or false, got {value!r}")


def exec_env(meta: dict, args: dict, ctx, settings) -> str:
    name = meta["name"]
    cmd = str(args.get("cmd") or args.get("command") or "").strip()
    if not cmd:
        raise HenvError("exec needs `cmd` (the command to run inside the environment)")
    state = container_state(meta)
    if state == "missing":
        raise HenvError(f"environment '{name}' has no container — create a new one or destroy it")
    if state != "running":
        raise HenvError(f"environment '{name}' is {state or 'stopped'} — start it first: henv action=start name={name}")
    timeout = _parse_timeout(args, 300)
    stdin = args.get("stdin")
    if stdin is not None:
        stdin = str(stdin)
    busy_until = time.time() + timeout + 30
    _patch_meta(name, last_used=time.time(), busy_until=busy_until)
    try:
        if meta.get("kind") == "windows":
            if not (meta.get("ports") or {}).get("ssh"):
                if refresh_ports(meta):
                    save_meta(meta)
            proc = guest_ssh(meta, cmd, timeout=timeout, stdin=stdin, stop=getattr(ctx, "stop_event", None))
        else:
            argv = ["exec"] + (["-i"] if stdin is not None else []) + [meta["container_name"], "sh", "-c", cmd]
            proc = _docker_exec(meta, argv, timeout=timeout, input=stdin, stop=getattr(ctx, "stop_event", None))
    finally:
        try:
            _patch_meta(name, busy_until=0)
        except HenvError:
            pass
    out = _combined(proc)
    from .tools import head_tail

    summary = head_tail(out) if out else "(no output)"
    if proc.returncode != 0:
        extra = ""
        if meta.get("kind") == "windows" and proc.returncode == 255:
            extra = (f"\n(SSH to Windows failed — if this is first boot, the VM may still be installing: "
                     f"run henv action=status name={name})")
        raise HenvError(f"$ {cmd}\n{summary}\n(exit code {proc.returncode}){extra}")
    return f"$ {cmd}\n{summary}"


def _copy_windows_rel(dst: str, src: Path) -> str:
    raw = (dst or "").strip()
    low = raw.lower()
    for prefix in ("z:\\", "z:/", "\\\\host.lan\\data\\", "//host.lan/data/", "\\\\host.lan\\data", "//host.lan/data"):
        if low == prefix.rstrip("\\/") or low.startswith(prefix):
            raw = raw[len(prefix):] if low.startswith(prefix) else ""
            break
    else:
        raw = ""
    parts = [p for p in re.split(r"[\\/]+", raw) if p and p != "."]
    if not parts or any(p == ".." for p in parts) or ":" in parts[0]:
        parts = [src.name]
    return "/".join(parts)


def copy_env(meta: dict, args: dict, ctx, settings) -> str:
    name = meta["name"]
    src_raw = str(args.get("src") or "").strip()
    if not src_raw:
        raise HenvError("copy needs `src` (a local file or folder)")
    src = Path(os.path.expanduser(src_raw))
    if not src.is_absolute():
        src = Path(getattr(ctx, "cwd", ".")) / src
    src = src.resolve()
    if not src.exists():
        raise HenvError(f"copy source does not exist: {src}")
    dst = str(args.get("dst") or "").strip()
    state = container_state(meta)
    if state == "missing":
        raise HenvError(f"environment '{name}' has no container — create a new one or destroy it")
    timeout = _parse_timeout(args, 120)
    busy_until = time.time() + timeout + 30
    _patch_meta(name, last_used=time.time(), busy_until=busy_until)
    try:
        if meta.get("kind") == "windows":
            rel = _copy_windows_rel(dst, src) if src.is_file() else src.name
            share = str(meta["share"]).rstrip("/")
            if _is_remote(meta):
                host = meta["remote_host"]
                if src.is_file():
                    parent = posixpath.dirname(posixpath.join(share, rel))
                    if parent:
                        _ssh_mkdir(host, parent)
                    target = posixpath.join(share, rel)
                else:
                    target = share.rstrip("/") + "/"
                argv = ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
                if src.is_dir():
                    argv.append("-r")
                argv += [str(src), f"{host}:{target}"]
                proc = _run(argv, timeout=timeout, stop=getattr(ctx, "stop_event", None))
                if proc.returncode != 0:
                    raise HenvError(f"scp to {host} failed: {_combined(proc)[-1000:]}")
                guest_rel = rel
            else:
                share_dir = Path(share)
                share_dir.mkdir(parents=True, exist_ok=True)
                if src.is_dir():
                    target = share_dir / rel
                    if target.exists() and target.is_dir():
                        shutil.rmtree(target)
                    shutil.copytree(src, target)
                else:
                    target = share_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, target)
                guest_rel = rel.replace("/", "\\")
            return (f"copied {src} into the Windows shared folder ({share})\n"
                    f"in the guest: Z:\\{guest_rel}  (or \\\\host.lan\\Data\\{guest_rel})")
        if not dst:
            raise HenvError("copy into a Linux environment needs `dst` (e.g. /work/app.py)")
        if not dst.startswith("/"):
            dst = "/work/" + dst.lstrip("/")
        argv = ["cp", str(src), f"{meta['container_name']}:{dst}"]
        proc = _docker_exec(meta, argv, timeout=timeout, stop=getattr(ctx, "stop_event", None))
        if proc.returncode != 0:
            raise HenvError(f"copy failed:\n{_combined(proc)[-2000:]}")
        size = src.stat().st_size if src.is_file() else _dir_size(src)
        return f"copied {src} -> {meta['container_name']}:{dst} ({_human_size(size)})"
    finally:
        try:
            _patch_meta(name, busy_until=0)
        except HenvError:
            pass


def logs_env(meta: dict, args: dict) -> str:
    try:
        tail = max(1, min(1000, int(args.get("tail") or 100)))
    except (TypeError, ValueError):
        tail = 100
    proc = _docker_exec(meta, ["logs", "--tail", str(tail), meta["container_name"]], timeout=30)
    from .tools import head_tail

    out = _combined(proc)
    if proc.returncode != 0:
        raise HenvError(f"could not read logs: {out[-1000:]}")
    return f"$ logs --tail {tail}\n{head_tail(out) if out else '(no output)'}"


def destroy_env(meta: dict, purge: bool = True) -> str:
    name = meta["name"]
    state = container_state(meta)
    if state != "missing":
        proc = _compose_exec(meta, ["down", "--remove-orphans"], timeout=300)
        if proc.returncode != 0:
            runtime, err = _runtime_info()
            if runtime:
                fallback = _run(
                    [runtime.binary, "rm", "-f", meta["container_name"]],
                    env=_runtime_env(meta.get("remote_host", "")), timeout=120,
                )
                text = (_combined(fallback) + " " + _combined(proc)).lower()
                if fallback.returncode != 0 and "no such" not in text and "not found" not in text:
                    raise HenvError(f"could not remove container for '{name}':\n{_combined(proc)[-2000:]}")
            else:
                raise HenvError(f"could not remove container for '{name}': {err}")
    if _is_remote(meta):
        remote_dir = meta.get("remote_dir") or ""
        if purge and remote_dir:
            _ssh_rm(meta["remote_host"], remote_dir)
    env_dir = _env_dir(name)
    if purge:
        if env_dir.exists():
            if env_dir.parent.resolve() != root().resolve() or env_dir.name != name:
                raise HenvError(f"refusing to delete unexpected path {env_dir}")
            shutil.rmtree(env_dir)
        _drop_registry(name)
        kept = ""
    else:
        try:
            _meta_file(name).unlink(missing_ok=True)
        except OSError:
            pass
        _drop_registry(name)
        locations = [str(env_dir)]
        if _is_remote(meta) and meta.get("remote_dir"):
            locations.append(f"{meta['remote_dir']} on {meta['remote_host']}")
        kept = " (data kept for manual recovery: " + ", ".join(locations) + ")"
    return (f"destroyed '{name}'" + (" — container, disk and data deleted permanently" if purge
                                     else " — container removed, data kept") + kept)


def prune_envs(days: float, settings) -> str:
    try:
        days = float(days)
    except (TypeError, ValueError):
        raise HenvError(f"days must be a number, got {days!r}") from None
    if days < 0:
        raise HenvError("days must be >= 0")
    cutoff = time.time() - days * 86400
    reg = load_registry()
    removed, skipped, errors = [], [], []
    for name in sorted(reg.get("envs") or {}):
        try:
            meta = load_meta(name)
        except HenvError:
            continue
        if meta.get("pinned"):
            skipped.append(f"{name} (pinned)")
            continue
        if container_state(meta) == "running":
            skipped.append(f"{name} (running)")
            continue
        if float(meta.get("last_used") or meta.get("created_at") or 0) > cutoff:
            continue
        try:
            destroy_env(meta, purge=True)
            removed.append(name)
        except HenvError as exc:
            errors.append(f"{name}: {exc}")
    parts = []
    if removed:
        parts.append("pruned: " + ", ".join(removed))
    if skipped:
        parts.append("skipped: " + ", ".join(skipped))
    if errors:
        parts.append("errors: " + "; ".join(errors))
    return "\n".join(parts) if parts else f"nothing to prune (no stopped environments older than {days:g} days)"


def tunnel_env(meta: dict) -> str:
    name = meta["name"]
    if not _is_remote(meta):
        return ("tunnel is only needed for environments on henv_remote_host — local ports on "
                "127.0.0.1 are already reachable")
    if meta.get("kind") != "windows":
        raise HenvError("tunnel is implemented for Windows ports (console/RDP/SSH) on a remote host")
    ports = meta.get("ports") or {}
    if not ports:
        if refresh_ports(meta):
            save_meta(meta)
        ports = meta.get("ports") or {}
    if not ports:
        raise HenvError(f"environment '{name}' has no published ports yet — check henv action=status")
    old = meta.get("tunnel") or {}
    pid = old.get("pid")
    if pid:
        try:
            os.kill(int(pid), 0)
            return (f"tunnel already running (pid {pid}): "
                    + ", ".join(f"{k} http://127.0.0.1:{p}/" if k == "console" else f"{k} 127.0.0.1:{p}"
                                for k, p in (old.get("ports") or {}).items()))
        except (OSError, ValueError):
            pass
    for p in ports.values():
        if _local_port_busy(int(p)):
            raise HenvError(
                f"local port {p} is already in use — stop whatever is using it or forward manually: "
                f"ssh -N -L 127.0.0.1:{p}:127.0.0.1:{p} {meta['remote_host']}"
            )
    argv = ["ssh", "-N", "-o", "ExitOnError=yes", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30"]
    for p in ports.values():
        argv += ["-L", f"127.0.0.1:{p}:127.0.0.1:{p}"]
    argv.append(meta["remote_host"])
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"))
    except OSError as exc:
        raise HenvError(f"could not start ssh tunnel: {exc}") from exc
    _patch_meta(name, tunnel={"pid": proc.pid, "ports": dict(ports), "host": meta["remote_host"]})
    lines = [f"tunnel started (pid {proc.pid}) from 127.0.0.1 to {meta['remote_host']}:"]
    for key, p in ports.items():
        if key == "console":
            lines.append(f"  console: http://127.0.0.1:{p}/  (web VNC console)")
        elif key == "rdp":
            lines.append(f"  rdp: 127.0.0.1:{p}")
        elif key == "ssh":
            lines.append(f"  ssh: 127.0.0.1:{p}")
        else:
            lines.append(f"  {key}: 127.0.0.1:{p}")
    return "\n".join(lines)


def _local_port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


# ---------------------------------------------------------------- auto-stop


def _port_has_connection(meta: dict, port: int) -> bool:
    if _is_remote(meta):
        host = meta.get("remote_host", "")
        if not host:
            return False
        proc = _ssh_run(host, "ss -Htn state established 2>/dev/null || true", timeout=15)
        lines = (proc.stdout or "").splitlines()
        for line in lines:
            cols = line.split()
            if len(cols) >= 4 and (cols[2].endswith(f":{port}") or cols[3].endswith(f":{port}")):
                return True
        return False
    ss = shutil.which("ss")
    if ss:
        proc = _run([ss, "-Htn", "state", "established"], timeout=10)
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                cols = line.split()
                if len(cols) >= 4 and cols[2].endswith(f":{port}"):
                    return True
            return False
    lsof = shutil.which("lsof")
    if lsof:
        proc = _run([lsof, "-nP", f"-iTCP:{port}", "-sTCP:ESTABLISHED", "-t"], timeout=10)
        return proc.returncode == 0 and bool((proc.stdout or "").strip())
    return False


def _meta_ports(meta: dict) -> list[int]:
    ports: list[int] = []
    if meta.get("kind") == "windows":
        for p in (meta.get("ports") or {}).values():
            try:
                ports.append(int(p))
            except (TypeError, ValueError):
                pass
    else:
        for p in meta.get("ports") or []:
            bits = str(p).split(":")
            if len(bits) >= 2:
                try:
                    ports.append(int(bits[-2]))
                except ValueError:
                    pass
    return ports


def _has_connections(meta: dict) -> bool:
    return any(_port_has_connection(meta, p) for p in _meta_ports(meta))


def autostop(now=None, settings=None, exempt: str = "") -> list[str]:
    """Stop running envs idle longer than henv_idle_minutes; skips pinned, busy and connected ones.

    `exempt` names one environment to leave alone: a tool call that targets a specific env (exec,
    copy, status…) runs autostop first, and must not stop the very environment it is about to use."""
    if not registry_file().exists():
        return []
    if settings is None:
        try:
            from .config import load_config

            settings = load_config().settings
        except Exception:  # noqa: BLE001
            return []
    idle = int(getattr(settings, "henv_idle_minutes", 30) or 0)
    if idle <= 0:
        return []
    if hasattr(now, "timestamp"):
        now_ts = now.timestamp()
    else:
        now_ts = float(now) if now is not None else time.time()
    reg = load_registry()
    stopped = []
    for name in sorted(reg.get("envs") or {}):
        try:
            if exempt and name == exempt:
                continue
            meta = load_meta(name)
            if meta.get("pinned"):
                continue
            if float(meta.get("busy_until") or 0) > now_ts:
                continue
            last = float(meta.get("last_used") or meta.get("created_at") or 0)
            if now_ts - last < idle * 60:
                continue
            if container_state(meta) != "running":
                continue
            if _has_connections(meta):
                continue
            stop_env(meta, reason="idle")
            stopped.append(name)
        except Exception:  # noqa: BLE001 - auto-stop must never break a tool call or tick
            continue
    return stopped


def startup_autostop() -> None:
    """Run autostop once in a daemon thread at hexiel startup (best effort, never blocks the UI)."""
    import threading

    def work():
        try:
            autostop()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=work, daemon=True, name="hexiel-henv-autostop").start()


# ---------------------------------------------------------------- tool dispatch + costing


def costly(args: dict, ctx) -> str:
    """Non-empty for actions that must always ask first: create, destroy (and prune)."""
    action = str(args.get("action") or "list").strip().lower()
    name = str(args.get("name") or "").strip() or "(unnamed)"
    if action == "create":
        kind = str(args.get("kind") or "linux").strip().lower()
        if kind in ("windows", "win"):
            version = str(args.get("version") or "11")
            ram = args.get("ram") or "8G"
            cpus = args.get("cpus") or 4
            disk = args.get("disk") or "64G"
            return (f"create a Windows {version} VM '{name}' (dockur/windows: {ram} RAM, {cpus} CPU(s), "
                    f"{disk} disk; downloads Windows on first boot, 10–30 min, runs a real KVM VM)")
        image = str(args.get("image") or DEFAULT_LINUX_IMAGE)
        return (f"create a persistent Linux container '{name}' from {image} "
                "(shares the project at /work, keeps its home and installed packages)")
    if action == "destroy":
        purge = args.get("purge", True)
        if purge is False or (not isinstance(purge, bool) and str(purge).strip().lower() in ("false", "0", "no", "n", "off")):
            return f"remove environment '{name}' and its container, keeping its data directory"
        return f"destroy environment '{name}' and permanently delete its container, disk and data"
    if action == "prune":
        days = args.get("days", 30)
        return f"prune stopped environments older than {days} days, permanently deleting their disks and data"
    return ""


def _get_meta(args: dict) -> dict:
    name = str(args.get("name") or "").strip()
    if not name:
        raise HenvError("`name` is required for this action (use henv action=list to see environments)")
    return load_meta(name)


def dispatch(args: dict, ctx):
    """Tool entry point: returns a ToolResult for any henv action."""
    from .tools import ToolCancelled, text_result

    action = str(args.get("action") or "list").strip().lower()
    if action not in ACTIONS:
        return text_result(f"error: action must be one of {', '.join(ACTIONS)}", True)
    if action != "autostop":
        try:
            # The environment this call targets must not be auto-stopped out from under it: `exec`
            # would otherwise stop an idle env and then fail "is stopped — start it first".
            autostop(exempt=str(args.get("name") or "").strip().lower())
        except Exception:  # noqa: BLE001
            pass
    try:
        if action == "autostop":
            from .config import load_config

            stopped = autostop(settings=load_config().settings)
            return text_result(
                "auto-stopped: " + ", ".join(stopped) if stopped else "nothing to auto-stop"
            )
        from .config import load_config

        settings = load_config().settings
        if action == "list":
            return text_result(list_envs(settings))
        if action == "create":
            return text_result(create_env(args, ctx, settings))
        if action == "prune":
            return text_result(prune_envs(args.get("days", 30), settings))
        meta = _get_meta(args)
        if action == "status":
            return text_result(status_env(meta, settings))
        if action == "start":
            return text_result(start_env(meta, settings))
        if action == "stop":
            return text_result(stop_env(meta, reason="user"))
        if action == "restart":
            return text_result(restart_env(meta, settings))
        if action == "pin":
            return text_result(pin_env(meta, True))
        if action == "unpin":
            return text_result(pin_env(meta, False))
        if action == "exec":
            return text_result(exec_env(meta, args, ctx, settings))
        if action == "copy":
            return text_result(copy_env(meta, args, ctx, settings))
        if action == "logs":
            return text_result(logs_env(meta, args))
        if action == "destroy":
            purge = _bool_arg(args.get("purge"), "purge", default=True)
            return text_result(destroy_env(meta, purge=purge))
        if action == "tunnel":
            return text_result(tunnel_env(meta))
    except ToolCancelled as exc:
        out = getattr(exc, "stdout", "") or ""
        tail = f"\npartial output:\n{out.strip()[-1000:]}" if out.strip() else ""
        return text_result("error: cancelled by the user — the command was killed before it finished" + tail, True)
    except HenvError as exc:
        return text_result(f"error: {exc}", True)
    return text_result("error: unknown henv action", True)
