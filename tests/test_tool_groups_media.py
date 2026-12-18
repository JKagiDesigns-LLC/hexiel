"""image, video and container tools are optional groups: out of every request until a task needs them."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import toolsets as TS
from hexiel import tools
from hexiel.tooling import Toolchain


def _tokens(defs) -> int:
    return sum(len(json.dumps(d.parameters)) + len(d.description) + len(d.name) for d in defs) // 4


def test_media_and_container_tools_are_not_sent_by_default():
    names = {t.name for t in tools.build_tools(Toolchain())}
    assert not names & {"image", "video", "container", "henv"}
    assert {t.name for t in TS._group_tools("media")} == {"image", "video", "look"}
    assert {t.name for t in TS._group_tools("containers")} == {"container", "henv"}
    assert _tokens(TS._group_tools("media")) + _tokens(TS._group_tools("containers")) > 1500   # what each request saves


def test_containers_load_by_themselves_in_a_docker_project(tmp_path):
    assert not TS._looks_like("containers", str(tmp_path))
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "compose.yaml").write_text("services: {}\n")
    assert TS._looks_like("containers", str(tmp_path))
    other = tmp_path / "other"
    other.mkdir()
    (other / "Dockerfile.dev").write_text("FROM alpine\n")
    assert TS._looks_like("containers", str(other))
    assert not TS._looks_like("media", str(tmp_path))      # media only on request


def test_schedule_group_autoloads_for_scheduling_requests(tmp_path):
    session = SimpleNamespace(tools=[], cwd=str(tmp_path), loaded_toolsets=set(),
                              settings=SimpleNamespace(toolsets="auto"))
    assert TS.wants_schedule("every weekday at 8am, summarise sales.csv")
    assert "schedule" in TS.autoload(session, "every weekday at 8am, summarise sales.csv")
    assert any(t.name == "schedule" for t in session.tools)
    assert TS.autoload(session, "schedule another report every day") == ""


def test_load_tools_adds_media_once(tmp_path):
    session = SimpleNamespace(tools=[], cwd=str(tmp_path))
    TS.install(session, SimpleNamespace(toolsets="auto"))
    loader = next(t for t in session.tools if t.name == "load_tools")
    assert "media" in loader.description and "containers" in loader.description
    out = loader.run({"group": "media"}, None)
    assert "image" in out.text and "video" in out.text
    assert {"image", "video"} <= {t.name for t in session.tools}
    assert "already loaded" in loader.run({"group": "media"}, None).text
