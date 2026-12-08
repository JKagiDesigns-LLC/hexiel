"""commitview: the files, stat and diff an approval prompt shows before a git commit or push."""
import subprocess

import pytest

from hexiel import commitview


def git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    (tmp_path / "a.txt").write_text("one\n")
    (tmp_path / "b.txt").write_text("two\n")
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "init")
    return tmp_path


def test_staged_commit_preview_lists_files_stat_and_diff(repo):
    (repo / "a.txt").write_text("one\nchanged\n")
    (repo / "b.txt").write_text("brand new\n")
    (repo / "scratch.txt").write_text("not added\n")
    git(repo, "add", "a.txt", "b.txt")

    info = commitview.summary("bash", {"command": "git commit -m 'x'"}, str(repo))
    assert info["what"] == "git commit" and info["repo"] == str(repo)
    text = commitview.headline(info)
    assert "M  a.txt" in text and "M  b.txt" in text and "?? scratch.txt" in text
    assert "3 changed file(s)" in text
    assert "2 files changed" in info["stat"]
    assert "+changed" in info["diff"] and "not added" not in info["diff"]
    assert "untracked files (??)" in info["note"]
    assert "git diff --cached" in commitview.diff_panel(info)


def test_commit_with_nothing_staged_says_so(repo):
    (repo / "a.txt").write_text("one\ntwo\n")
    info = commitview.summary("bash", {"command": "git commit -m x"}, str(repo))
    assert info["diff"] == ""
    assert "nothing is staged" in info["note"]
    assert "git diff --cached is empty" in info["diff_label"]


def test_commit_with_all_flag_previews_the_unstaged_diff(repo):
    (repo / "a.txt").write_text("one\ntwo\n")
    info = commitview.summary("bash", {"command": "git commit -am x"}, str(repo))
    assert "git diff HEAD" in info["diff_label"]
    assert "+two" in info["diff"]
    assert "nothing is staged" not in info["note"]


def test_add_then_commit_previews_the_working_tree(repo):
    (repo / "a.txt").write_text("one\nstaged-by-command\n")
    info = commitview.summary("bash", {"command": "git add a.txt && git commit -m x"}, str(repo))
    assert "git diff HEAD" in info["diff_label"]
    assert "+staged-by-command" in info["diff"]
    assert "nothing is staged" not in info["note"]


def test_clean_tree_says_there_is_nothing_to_commit(repo):
    info = commitview.summary("bash", {"command": "git commit -m x"}, str(repo))
    assert info["files"] == [] and "working tree is clean" in info["note"]


def test_not_a_commit_call_has_no_preview(repo):
    assert commitview.summary("bash", {"command": "git status"}, str(repo)) is None
    assert commitview.summary("read", {"path": "a.txt"}, str(repo)) is None


def test_outside_a_repository_has_no_preview(tmp_path):
    assert commitview.summary("bash", {"command": "git commit -m x"}, str(tmp_path)) is None


def test_ship_commit_step_gets_the_same_preview(repo):
    (repo / "a.txt").write_text("one\nship\n")
    git(repo, "add", "a.txt")
    info = commitview.summary("gitlab:commit", {"step": "commit 1 changed file(s): a.txt"}, str(repo))
    assert info and info["what"] == "git commit" and "+ship" in info["diff"]


def test_git_dash_c_reads_that_repository(repo, tmp_path):
    sub = repo / "sub"
    sub.mkdir()
    (sub / "x.txt").write_text("x\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "sub")
    (sub / "x.txt").write_text("y\n")
    git(repo, "add", "-A")

    info = commitview.summary("bash", {"command": f"git -C {sub} commit -m x"}, str(tmp_path))
    assert info and "+y" in info["diff"] and "x.txt" in info["diff"]


def test_push_preview_lists_the_commits_ahead(repo, tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "-u", "origin", "main")
    (repo / "a.txt").write_text("one\ntwo\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "second change")

    info = commitview.summary("bash", {"command": "git push"}, str(repo))
    assert info["what"] == "git push" and info["upstream"] == "origin/main"
    assert any("second change" in c for c in info["commits"])
    text = commitview.headline(info)
    assert "1 commit(s) ahead of origin/main" in text and "second change" in text
    assert "+two" in info["diff"]


def test_a_huge_diff_is_truncated(repo):
    (repo / "a.txt").write_text("".join(f"line {i}\n" for i in range(600)))
    git(repo, "add", "a.txt")
    info = commitview.summary("bash", {"command": "git commit -m x"}, str(repo))
    assert len(info["diff"].splitlines()) < commitview.MAX_DIFF_LINES + 5
    assert "[diff truncated" in info["diff"]
