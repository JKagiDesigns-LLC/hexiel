"""The container tool runs commands directly (no shell): shell syntax is refused with a way forward,
and `stdin` feeds text to an exec'd command."""

import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel.tools import ToolContext, _container
from hexiel.tooling import ContainerRuntime, Toolchain


@pytest.fixture
def ctx(tmp_path):
    fake = tmp_path / "fakedocker"
    fake.write_text('#!/bin/sh\necho "args: $*"\n[ "$2" = "-i" ] && echo "stdin: $(cat)"\nexit 0\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    chain = Toolchain()
    chain.container = ContainerRuntime(binary=str(fake))
    return ToolContext(cwd=str(tmp_path), chain=chain)


def test_plain_command_runs(ctx):
    out = _container({"action": "exec", "container": "c1", "cmd": "cat /etc/hostname"}, ctx)
    assert not out.is_error and "args: exec c1 cat /etc/hostname" in out.text


@pytest.mark.parametrize("cmd", ["cat <<'EOF' | docker exec -i c tee /tmp/x", "a && b", "ls > out", "a | b"])
def test_shell_syntax_is_refused_with_guidance(ctx, cmd):
    out = _container({"action": "exec", "container": "c1", "cmd": cmd}, ctx)
    assert out.is_error and "needs a shell" in out.text and "stdin" in out.text and "`bash` tool" in out.text
    assert "args:" not in out.text                    # nothing was executed


def test_quoted_script_for_sh_c_is_allowed(ctx):
    out = _container({"action": "exec", "container": "c1", "cmd": "sh -c 'ls | wc -l && echo done'"}, ctx)
    assert not out.is_error and "args: exec c1 sh -c ls | wc -l && echo done" in out.text


def test_stdin_is_passed_to_the_command(ctx):
    out = _container({"action": "exec", "container": "c1", "cmd": "git apply -", "stdin": "--- a/x\n+++ b/x\n"}, ctx)
    assert not out.is_error and "args: exec -i c1 git apply -" in out.text and "stdin: --- a/x" in out.text


# ---- compose, podman and the extra actions

def _fake(tmp_path, name):
    f = tmp_path / name
    f.write_text(f'#!/bin/sh\necho "{name}: $*"\n')
    f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return str(f)


@pytest.fixture
def both(tmp_path):
    docker, podman = _fake(tmp_path, "docker"), _fake(tmp_path, "podman")
    chain = Toolchain()
    chain.container = ContainerRuntime(binary=docker, compose_command=[docker, "compose"])
    chain.other_containers = [ContainerRuntime(binary=podman, compose_command=[_fake(tmp_path, "podman-compose")])]
    (tmp_path / "compose.yml").write_text("services: {}\n")
    return ToolContext(cwd=str(tmp_path), chain=chain)


def test_compose_file_goes_before_the_subcommand(both, tmp_path):
    out = _container({"action": "compose", "compose_action": "up", "path": "compose.yml",
                      "project": "p1", "services": ["api", "db"], "build": True}, both)
    assert not out.is_error
    assert f"docker: compose -f {tmp_path}/compose.yml -p p1 up -d --build api db" in out.text


@pytest.mark.parametrize("sub, want", [("down", "compose down"), ("ps", "compose ps"),
                                       ("logs", "compose logs --no-color --tail 100"), ("pull", "compose pull"),
                                       ("restart", "compose restart"), ("config", "compose config")])
def test_compose_actions(both, sub, want):
    out = _container({"action": "compose", "compose_action": sub}, both)
    assert not out.is_error and f"docker: {want}" in out.text


def test_compose_path_applies_to_every_subcommand(both, tmp_path):
    out = _container({"action": "compose", "compose_action": "logs", "path": "compose.yml", "services": "api"}, both)
    assert f"compose -f {tmp_path}/compose.yml logs --no-color --tail 100 api" in out.text


def test_compose_exec_needs_one_service_and_runs_without_tty(both):
    bad = _container({"action": "compose", "compose_action": "exec", "cmd": "ls"}, both)
    assert bad.is_error and "exactly one service" in bad.text
    out = _container({"action": "compose", "compose_action": "exec", "services": ["db"], "cmd": "psql -c 'select 1'"}, both)
    assert not out.is_error and "docker: compose exec -T db psql -c select 1" in out.text


def test_unknown_compose_action_is_refused(both):
    out = _container({"action": "compose", "compose_action": "nuke"}, both)
    assert out.is_error and "up|down" in out.text


def test_podman_can_be_chosen_beside_docker(both):
    out = _container({"action": "list", "runtime": "podman"}, both)
    assert not out.is_error and "podman: ps -a" in out.text
    out = _container({"action": "compose", "compose_action": "up", "runtime": "podman"}, both)
    assert "podman-compose: up -d" in out.text


def test_missing_or_bad_runtime_is_explained(both, monkeypatch):
    from hexiel import tooling
    monkeypatch.setattr(tooling, "_which", lambda name: None)
    both.chain.other_containers = []
    assert "not installed" in _container({"action": "list", "runtime": "podman"}, both).text
    assert "docker or podman" in _container({"action": "list", "runtime": "lxc"}, both).text


@pytest.mark.parametrize("action", ["start", "restart", "inspect"])
def test_container_lifecycle_actions(both, action):
    out = _container({"action": action, "container": "web"}, both)
    assert not out.is_error and f"docker: {action} web" in out.text


def test_pull(both):
    assert "docker: pull nginx:1.27" in _container({"action": "pull", "image": "nginx:1.27"}, both).text


def test_detect_runtime_falls_back_to_standalone_compose(tmp_path, monkeypatch):
    from hexiel import tooling
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("podman", 'if [ "$1" = compose ]; then exit 1; fi\necho podman 5.0'),
                       ("podman-compose", "echo podman-compose 1.2")):
        f = bindir / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    rt = tooling.detect_runtime("podman")
    assert rt is not None and rt.compose_command == ["podman-compose"]
