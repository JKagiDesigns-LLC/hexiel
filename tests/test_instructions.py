"""Instruction import: discovery, verbatim splitting, index/relevance, ignore-vs-commit, Claude memory sync."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import instructions as ins
from hexiel import prompt as prompt_mod

BIG = ("# Project\n\nIntro line about the project, long enough to matter.\n\n"
       "## Build commands\n\n" + "Run `make build` to compile everything.\n" * 3 +
       "\n## Database migrations\n\n" + "Always run alembic upgrade head before the tests.\n" * 30 +
       "\n## Style\n\n```\n## not a heading, inside a fence\n```\n" + "Use four-space indents.\n" * 40)


@pytest.fixture
def proj(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    p = tmp_path / "proj"
    p.mkdir()
    subprocess.run(["git", "init", "-q", str(p)], check=True)
    return p


def test_split_round_trips_and_respects_fences():
    parts = ins.split_sections(BIG)
    assert "".join(b for _, b in parts) == BIG
    assert [t for t, _ in parts] == ["overview", "Build commands", "Database migrations", "Style"]
    assert "".join(b for _, b in ins.chunk(BIG)) == BIG


def test_discover_finds_other_agents_files_and_skips_generated(proj):
    (proj / "CLAUDE.md").write_text(BIG)
    (proj / ".cursorrules").write_text("be terse\n")
    (proj / "AGENTS.md").write_text(ins.INDEX_MARK + "\n# index\n")
    labels = sorted(s.label for s in ins.discover(str(proj)))
    assert labels == ["claude", "cursorrules"]


def test_discover_covers_every_harness(proj):
    """#26: .codex + codex rules, copilot, .agent.md, .cursor rules — layered together."""
    (proj / "AGENTS.md").write_text("# agents rules\n" + BIG)
    codex = proj / ".codex"
    codex.mkdir()
    (codex / "AGENTS.md").write_text("codex nested rules\n")
    codex_rules = proj / ".codex" / "rules"
    codex_rules.mkdir()
    (codex_rules / "git-safety.mdc").write_text("never force push\n")
    (proj / "COPILOT.md").write_text("copilot base rules\n")
    (proj / ".agent.md").write_text("agent harness rules\n")
    cursor = proj / ".cursor" / "rules"
    cursor.mkdir(parents=True)
    (cursor / "style.mdc").write_text("style rules\n")
    labels = sorted(s.label for s in ins.discover(str(proj)))
    assert labels == ["agent", "agents", "codex", "codex-git-safety", "copilot", "cursor-style"]
    by_label = {s.label: s for s in ins.discover(str(proj))}
    assert by_label["agents"].scope == "project"
    assert by_label["codex"].tool == "codex" and by_label["codex-git-safety"].tool == "codex-git-safety"


def test_discover_last_wins_on_same_labels_per_scope(proj):
    """One harness, two copies: the nested canonical one beats the stray root one."""
    (proj / "CLAUDE.md").write_text("root version\n")
    nested = proj / ".claude"
    nested.mkdir()
    (nested / "CLAUDE.md").write_text("nested version (wins)\n")
    srcs = ins.discover(str(proj))
    assert len(srcs) == 1
    assert srcs[0].label == "claude" and srcs[0].path == nested / "CLAUDE.md"
    assert srcs[0].text == "nested version (wins)\n"
    # global scope is scored separately: a global claude memory keeps its own import
    (proj / ".claude" / "CLAUDE.md").unlink()
    (proj / "CLAUDE.md").unlink()
    home_claude = Path(ins.home_config_dir())
    home_claude.mkdir(parents=True, exist_ok=True)
    try:
        (home_claude / "HEXIEL.md").write_text("global rules\n")
        srcs2 = ins.discover(str(proj))
        assert [s.scope for s in srcs2] == ["global"]
        assert srcs2[0].label == "hexiel"
    finally:
        (home_claude / "HEXIEL.md").unlink()


def test_import_ignore_mode_leaves_originals_and_writes_verified_topics(proj):
    (proj / "CLAUDE.md").write_text(BIG)
    srcs = ins.discover(str(proj))
    res = ins.import_sources(str(proj), srcs, "ignore", say=lambda *_: None)
    assert (proj / "CLAUDE.md").read_text() == BIG
    assert res["replaced"] == [] and res["topics"] >= 2
    assert ".hexiel" in (proj / ".gitignore").read_text()
    index = (proj / ".hexiel/instructions/INDEX.md").read_text()
    assert "Database migrations" in index or "claude-database-migrations" in index
    assert ins.pending(str(proj)) == []                      # not offered again


def test_import_commit_mode_stubs_originals_and_makes_agents_md_the_index(proj):
    (proj / "CLAUDE.md").write_text(BIG)
    (proj / ".cursorrules").write_text("be terse and kind to small models\n" * 5)
    ins.import_sources(str(proj), ins.discover(str(proj)), "commit", say=lambda *_: None)
    assert ins.STUB_MARK in (proj / "CLAUDE.md").read_text()
    assert ins.STUB_MARK in (proj / ".cursorrules").read_text()
    assert ins.INDEX_MARK in (proj / "AGENTS.md").read_text()
    assert (proj / ".hexiel/imported/CLAUDE.md").read_text() == BIG       # backup
    assert ins.restore(str(proj)) and (proj / "CLAUDE.md").read_text() == BIG
    gi = (proj / ".gitignore").read_text()
    assert ".hexiel/imported" in gi and ".hexiel\n" not in gi


def test_prompt_uses_the_index_not_the_whole_file(proj):
    (proj / "CLAUDE.md").write_text(BIG)
    before = prompt_mod._project_docs(str(proj))
    ins.import_sources(str(proj), ins.discover(str(proj)), "ignore", say=lambda *_: None)
    after = prompt_mod._project_docs(str(proj))
    assert "alembic upgrade head" in before and "alembic upgrade head" not in after
    assert len(after) < len(before)


def test_relevant_attaches_matching_topic_once_within_budget(proj):
    (proj / "CLAUDE.md").write_text(BIG)
    ins.import_sources(str(proj), ins.discover(str(proj)), "ignore", say=lambda *_: None)
    sent: set[str] = set()
    got = ins.relevant(str(proj), "fix the database migrations", 32768, sent)
    assert "alembic upgrade head" in got and len(got) <= 2600 + 200
    assert ins.relevant(str(proj), "fix the database migrations", 32768, sent) == ""
    assert ins.relevant(str(proj), "tell a joke", 32768) == ""


def test_offer_declined_is_remembered_until_the_file_changes(proj):
    (proj / "CLAUDE.md").write_text(BIG)
    said = []
    assert ins.offer_import(str(proj), ask=lambda q: "n", say=said.append) is False
    assert ins.offer_import(str(proj), ask=lambda q: pytest.fail("asked twice"), say=said.append) is False
    (proj / "CLAUDE.md").write_text(BIG + "\n## New\nmore\n")
    answers = iter(["y", "i"])
    assert ins.offer_import(str(proj), ask=lambda q: next(answers), say=said.append) is True
    assert (proj / ".hexiel/instructions/INDEX.md").exists()


def test_claude_memories_are_copied_both_ways_with_bridge_notes(proj):
    cm = ins.claude_memory_dir(str(proj))
    cm.mkdir(parents=True)
    (cm / "user-role.md").write_text("---\nname: user-role\ndescription: who the user is\n"
                                     "metadata:\n  type: user\n---\n\nSenior dev.\n")
    (cm / "MEMORY.md").write_text("- [User role](user-role.md) — who the user is\n")
    ins.run_import(str(proj), [], "ignore", say=lambda *_: None)
    hx = proj / ".hexiel/memory"
    assert (hx / "user-role.md").read_text() == (cm / "user-role.md").read_text()
    assert "claude-memory-sync" in (hx / "MEMORY.md").read_text()
    assert "hexiel-memory-sync" in (cm / "MEMORY.md").read_text()
    assert str(hx) in (cm / "hexiel-memory-sync.md").read_text()
    (hx / "new-fact.md").write_text("---\nname: new-fact\ndescription: a hexiel fact\n---\n\nx\n")
    c = ins.sync_memories(str(proj))
    assert c["to_claude"] == 1 and (cm / "new-fact.md").exists()
    from hexiel.memory import Memory
    assert Memory.from_file(hx / "user-role.md", "project").type == "user"


def test_chunk_keeps_files_small_by_splitting_subheadings_and_paragraphs():
    huge = ("# Guide\n\nintro\n\n## Java\n\n"
            + "".join(f"### Topic {i}\n\n" + f"Rule {i} applies to code. " * 40 + "\n" for i in range(8))
            + "## Notes\n\n" + ("A long paragraph without headings. " * 300))
    parts = ins.chunk(huge)
    assert "".join(b for _, b in parts) == huge
    assert len(parts) >= 4
    assert max(len(b) for _, b in parts) <= ins.MAX_CHUNK
    paragraph = "word " * 2000
    chunks = ins.chunk(paragraph)
    assert "".join(b for _, b in chunks) == paragraph
    assert all(len(b) <= ins.MAX_CHUNK for _, b in chunks)


def test_import_references_knowledge_docs_in_index_and_agents(proj, tmp_path, monkeypatch):
    from hexiel import knowledge
    root = tmp_path / "knowledge"
    monkeypatch.setenv("HEXIEL_KNOWLEDGE", str(root))
    (root / "java-21").mkdir(parents=True)
    (root / "java-21" / "records.md").write_text("# Java 21\n\n## Records\nA record is a transparent carrier.\n")
    knowledge.sync(say=lambda *_: None, embed=False)
    (proj / "CLAUDE.md").write_text(BIG)
    ins.import_sources(str(proj), ins.discover(str(proj)), "commit", say=lambda *_: None)
    for path in (proj / ".hexiel/instructions/INDEX.md", proj / "AGENTS.md"):
        text = path.read_text()
        assert "## Reference documentation" in text
        assert "java-21" in text and str(root / "java-21") in text
        assert "knowledge_search" in text


def test_refresh_existing_updates_agents_md_when_reference_docs_are_added(proj, tmp_path, monkeypatch):
    from hexiel import knowledge
    root = tmp_path / "knowledge"
    monkeypatch.setenv("HEXIEL_KNOWLEDGE", str(root))
    (proj / "CLAUDE.md").write_text(BIG)
    ins.import_sources(str(proj), ins.discover(str(proj)), "commit", say=lambda *_: None)
    assert "java-21" not in (proj / "AGENTS.md").read_text()
    (root / "java-21").mkdir(parents=True)
    (root / "java-21" / "records.md").write_text("# Java 21\n\n## Records\nA record is a transparent carrier.\n")
    knowledge.sync(say=lambda *_: None, embed=False)
    ins.refresh_existing(str(proj))
    assert "java-21" in (proj / "AGENTS.md").read_text()
    assert "java-21" in (proj / ".hexiel/instructions/INDEX.md").read_text()
    assert ins.INDEX_MARK in (proj / "AGENTS.md").read_text()


def test_reopen_auto_updates_changed_and_new_agent_files_without_prompt(proj):
    (proj / "CLAUDE.md").write_text(BIG)
    answers = iter(["y", "c"])
    assert ins.offer_import(str(proj), ask=lambda q: next(answers), say=lambda *_: None) is True
    new_rules = "# Rules\n\n## Release\n\nAlways tag releases with signed commits.\n"
    (proj / "CLAUDE.md").write_text(new_rules)
    (proj / ".cursorrules").write_text("be kind to reviewers\n")
    assert ins.offer_import(str(proj), ask=lambda q: pytest.fail("should not prompt"), say=lambda *_: None) is True
    files = list((proj / ".hexiel/instructions").glob("*.md"))
    text = "\n".join(p.read_text() for p in files)
    assert "signed commits" in text and "be kind to reviewers" in text
    assert "Database migrations" not in text                     # stale topics replaced
    assert (proj / ".hexiel/imported/CLAUDE.md").read_text() == new_rules
    assert ins.STUB_MARK in (proj / "CLAUDE.md").read_text()
    assert ins.STUB_MARK in (proj / ".cursorrules").read_text()
    assert "Release" in (proj / "AGENTS.md").read_text()


def test_rules_appended_to_generated_stub_are_added_without_losing_existing_topics(proj):
    (proj / "CLAUDE.md").write_text(BIG)
    answers = iter(["y", "c"])
    ins.offer_import(str(proj), ask=lambda q: next(answers), say=lambda *_: None)
    stub = (proj / "CLAUDE.md").read_text()
    (proj / "CLAUDE.md").write_text(stub + "\n## Extra\n\nAlways run the widget check.\n")
    assert ins.offer_import(str(proj), ask=lambda q: pytest.fail("should not prompt"), say=lambda *_: None) is True
    combined = "\n".join(p.read_text() for p in (proj / ".hexiel/instructions").glob("*.md"))
    assert "Always run the widget check" in combined
    assert "alembic upgrade head" in combined                     # original rules still active
    assert "Always run the widget check" in (proj / ".hexiel/imported/CLAUDE.md").read_text()


def test_refresh_rewrites_old_oversized_topics_and_updates_agents_md(proj):
    d = proj / ".hexiel/instructions"
    d.mkdir(parents=True)
    body = ("# Guide\n\n## Java\n\n"
            + "".join(f"### Topic {i}\n\n" + f"Rule {i} applies to code. " * 120 + "\n" for i in range(4)))
    assert len(body) > ins.MAX_CHUNK
    (d / "claude-java.md").write_text(
        "---\nname: claude-java\ndescription: old\nsource: CLAUDE.md\nsource_hash: abc\ntitle: Java\n---\n\n" + body)
    (d / "INDEX.md").write_text(ins.INDEX_MARK + "\n# old index\n")
    (proj / "AGENTS.md").write_text(ins.INDEX_MARK + "\n# old index\n")
    ins.save_state(str(proj), {"imported": {str(proj / "CLAUDE.md"): "abc"}, "vcs": "commit"})
    ins.refresh_existing(str(proj))
    assert not (d / "claude-java.md").exists()
    topics = [p for p in d.glob("*.md") if p.name != ins.INDEX_NAME]
    assert len(topics) >= 2
    bodies = [ins.read_topic(p)[1] for p in topics]
    assert sum(len(b) for b in bodies) == len(body)              # every byte preserved
    combined = "".join(bodies)
    assert all(f"Rule {i} applies" in combined for i in range(4))
    assert all(len(b) <= ins.MAX_CHUNK for b in bodies)
    assert (proj / "AGENTS.md").read_text() == (d / "INDEX.md").read_text()
    assert "claude-java" in (proj / "AGENTS.md").read_text()
    assert ins.load_state(str(proj))["format"] == ins.CURRENT_FORMAT


def test_hand_edits_to_generated_agents_index_become_topics_before_rewrite(proj):
    (proj / "CLAUDE.md").write_text(BIG)
    answers = iter(["y", "c"])
    ins.offer_import(str(proj), ask=lambda q: next(answers), say=lambda *_: None)
    agents = proj / "AGENTS.md"
    agents.write_text(agents.read_text() + "\n## Team rule\n\nAlways update the changelog.\n")
    ins.refresh_existing(str(proj))
    combined = "\n".join(p.read_text() for p in (proj / ".hexiel/instructions").glob("*.md"))
    assert "Always update the changelog" in combined
    assert "Team rule" in agents.read_text()
    backups = list((proj / ".hexiel/imported").glob("AGENTS.md.edited-*"))
    assert backups and "Always update the changelog" in backups[0].read_text()
    ins.restore(str(proj))
    assert not list(proj.glob("AGENTS.md.edited-*"))


def test_offer_import_creates_default_compartmentalized_instructions(proj, tmp_path, monkeypatch):
    knowledge_root = tmp_path / "knowledge"
    (knowledge_root / "java-21").mkdir(parents=True)
    monkeypatch.setenv("HEXIEL_KNOWLEDGE", str(knowledge_root))
    assert ins.offer_import(str(proj), ask=lambda q: pytest.fail("should not prompt"), say=lambda *_: None) is True
    agents = proj / "AGENTS.md"
    assert agents.exists() and ins.INDEX_MARK in agents.read_text()
    d = proj / ".hexiel/instructions"
    topics = [p for p in d.glob("*.md") if p.name != ins.INDEX_NAME]
    assert len(topics) >= 4
    combined = "\n".join(p.read_text() for p in topics)
    for phrase in ("NASA Power of 10", "JSDoc", "docstrings", "unit tests",
                   "knowledge_search", "Understand before editing"):
        assert phrase in combined
    assert all(len(ins.read_topic(p)[1]) <= ins.MAX_CHUNK for p in topics)
    index = agents.read_text()
    assert ".hexiel/instructions/" in index
    assert "java-21" in index
    # a second open keeps the existing defaults untouched and does not duplicate topics
    assert ins.offer_import(str(proj), ask=lambda q: pytest.fail("should not prompt"), say=lambda *_: None) is False
    assert len([p for p in d.glob("*.md") if p.name != ins.INDEX_NAME]) == len(topics)


def test_discover_reads_codex_override_fallback_names_and_global_files(proj, tmp_path, monkeypatch):
    codex = tmp_path / "codexhome"
    codex.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex))
    (codex / "config.toml").write_text('project_doc_fallback_filenames = ["TEAM_GUIDE.md"]\n')
    (codex / "AGENTS.md").write_text("global codex rules\n")
    (codex / "AGENTS.override.md").write_text("global codex override\n")
    (proj / "AGENTS.override.md").write_text("project override rules\n")
    (proj / "AGENTS.md").write_text("project agents rules\n")
    (proj / "TEAM_GUIDE.md").write_text("team guide rules\n")
    by_label = {s.label: s for s in ins.discover(str(proj))}
    assert "project override rules" in by_label["agents-override"].text
    assert "project agents rules" in by_label["agents"].text
    assert "team guide rules" in by_label["team-guide"].text
    assert "global codex override" in by_label["codex-override"].text
    assert "global codex rules" in by_label["codex"].text


def test_codex_memories_are_imported_into_hexiel_memory(tmp_path, monkeypatch):
    codex = tmp_path / "codexhome"
    mem = codex / "memories_v2"
    (mem / "rollout_summaries").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex))
    (mem / "memory_summary.md").write_text("Codex summary: user prefers Java 21.\n")
    (mem / "MEMORY.md").write_text("# Memories\n- fact one\n")
    (mem / "rollout_summaries" / "chat1.md").write_text("Chat one summary.\n")
    assert ins.sync_codex_memories() == 3
    from hexiel.config import memory_dir
    target = memory_dir()
    summary = target / "codex-memory-summary.md"
    assert summary.exists() and "prefers Java 21" in summary.read_text()
    assert (target / "codex-memory.md").exists()
    assert "Chat one summary" in (target / "codex-rollout-summaries.md").read_text()
    index = (target / "MEMORY.md").read_text()
    assert "codex-memory-summary.md" in index and "codex-rollout-summaries.md" in index
    assert ins.sync_codex_memories() == 0
    src = mem / "memory_summary.md"
    src.write_text("Updated summary.\n")
    import os
    os.utime(src, (summary.stat().st_mtime + 5, summary.stat().st_mtime + 5))
    assert ins.sync_codex_memories() == 1
    assert "Updated summary" in summary.read_text()


def test_doctor_reports_whether_hexiel_is_on_path(monkeypatch, capsys, tmp_path):
    from hexiel import doctor
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/x/bin/hexiel" if name == "hexiel" else None)
    assert doctor.run_checks(str(tmp_path))["path"] is True
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    assert doctor.run_checks(str(tmp_path))["path"] is False
    assert "pipx ensurepath" in capsys.readouterr().out
