"""What a git commit or push would record, for the approval prompt.

The person approving `git commit` should see what the repository is about to record — the changed
files, the stat line, and the staged diff on demand — instead of only the command text. Read-only:
this module never touches the index or the working tree; it runs `git status`, `git diff` and
`git log` in the session's repository.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

MAX_DIFF_LINES = 400
MAX_DIFF_CHARS = 40_000
MAX_FILES = 60
MAX_STAT_LINES = 12

# `git -C <dir>` (a quoted path in JSON or Python code, or a bare shell word)
_C_RE = re.compile(
    r"\bgit\b[^;|&\n]{0,120}?\s-C\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s\"',\]\)]+))")
# a commit flag that stages tracked changes on its own
_ALL_RE = re.compile(r"(?:^|[\s\"',\[(])(?:-a|--all|-am|-av|-va)(?:[\s\"',\])}]|$)")
# a `git add` earlier in the same command: the staged set exists only after the command runs
_ADD_RE = re.compile(r"\bgit\b[^;|&\n]{0,120}?\badd\b(?![\w-])")


def _text(args) -> str:
    try:
        return json.dumps(args, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(args)


def _git(repo: str, *args: str, timeout: float = 10) -> tuple[str, bool]:
    try:
        done = subprocess.run(["git", "-C", repo, *args], check=False, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return "", False
    return done.stdout or "", done.returncode == 0


def _repo_dir(cwd: str, args) -> str:
    """The directory the call would run git in: a `-C <dir>` in the command, else the session cwd."""
    base = Path(cwd)
    for m in _C_RE.finditer(_text(args)):
        raw = next((g for g in m.groups() if g), "")
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = base / path
        if path.is_dir():
            return str(path)
    return str(base)


def _root(path: str) -> str:
    """The repository's top level, or '' when the directory is not inside a git work tree."""
    out, ok = _git(path, "rev-parse", "--show-toplevel")
    return out.strip() if ok and out.strip() else ""


def _action(tool_name: str, args) -> str:
    """The version-control action this call would take: 'git commit', 'git push', ... or ''."""
    if tool_name in ("gitlab:commit", "gitlab:push"):
        return "git " + tool_name.split(":", 1)[1]
    if not isinstance(args, dict):
        return ""
    from .permissions import commit_action
    return commit_action(tool_name, args)


def _clip(text: str, lines: int = MAX_DIFF_LINES) -> tuple[str, bool]:
    """The first `lines` lines (and MAX_DIFF_CHARS characters) of a diff, and whether it was cut."""
    if not text:
        return "", False
    total = len(text.splitlines())
    kept = "\n".join(text.splitlines()[:lines])
    cut = total > lines or len(kept) > MAX_DIFF_CHARS
    if len(kept) > MAX_DIFF_CHARS:
        kept = kept[:MAX_DIFF_CHARS].rsplit("\n", 1)[0]
    if text.endswith("\n") and kept:
        kept += "\n"
    return kept, cut


def _stat(repo: str, *rev: str) -> str:
    out, _ = _git(repo, "diff", "--stat", "--no-color", *rev)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if len(lines) > MAX_STAT_LINES:
        lines = lines[:MAX_STAT_LINES - 1] + ["…"]
    return "\n".join(lines)


def _commit(repo: str, args, action: str) -> dict:
    status_out, _ = _git(repo, "status", "--porcelain", "--untracked-files=normal")
    files = [ln for ln in status_out.splitlines() if ln.strip()]
    text = _text(args)
    all_flag = bool(_ALL_RE.search(text))
    adds = bool(_ADD_RE.search(text))
    stages = all_flag or adds

    staged, _staged_ok = _git(repo, "diff", "--cached", "--no-color")
    label = "staged changes (git diff --cached)"
    if not staged.strip() and all_flag:
        staged, _ = _git(repo, "diff", "HEAD", "--no-color")
        label = "unstaged changes that -a would commit (git diff HEAD)"
    elif not staged.strip() and adds:
        staged, _ = _git(repo, "diff", "HEAD", "--no-color")
        label = ("tracked changes this command stages first (git diff HEAD; "
                 "files it adds appear after the add runs)")
    elif not staged.strip():
        label = "nothing is staged (git diff --cached is empty)"

    stat = _stat(repo, "--cached")
    if not stat and stages:
        stat = _stat(repo, "HEAD")

    note = ""
    if not files:
        note = "the working tree is clean — git commit has nothing to record (it fails unless --allow-empty)"
    elif not staged.strip() and not stages:
        note = ("nothing is staged — git commit will fail unless the changed files are added first "
                "(or the command uses -a)")
    elif any(ln.startswith("??") for ln in files) and not stages:
        note = "untracked files (??) are not committed unless they are added first"
    if "--amend" in text:
        note = ((note + "; ") if note else "") + \
            "amends the previous commit — the diff shown is only the staged changes"

    diff, cut = _clip(staged)
    if cut:
        diff += f"\n[diff truncated — run git diff --cached in {repo} for the rest]\n"

    return {"what": action, "repo": repo, "files": files[:MAX_FILES], "file_count": len(files),
            "stat": stat, "diff": diff, "diff_label": label, "note": note, "commits": []}


def _push(repo: str) -> dict:
    upstream, ok = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    upstream = upstream.strip()
    if not ok or not upstream:
        return {"what": "git push", "repo": repo, "files": [], "file_count": 0, "stat": "",
                "diff": "", "diff_label": "the branch has no upstream yet", "upstream": "",
                "note": ("no upstream is configured — the push publishes this branch and sets one "
                         "if it uses -u"),
                "commits": []}

    log, _ = _git(repo, "log", "--oneline", "--no-decorate", f"{upstream}..HEAD")
    commits = [ln for ln in log.splitlines() if ln.strip()]
    names, _ = _git(repo, "diff", "--name-status", "--no-color", f"{upstream}...HEAD")
    files = [ln.replace("\t", " ", 1) for ln in names.splitlines() if ln.strip()]

    note = ""
    if not commits:
        note = f"nothing to push — {upstream} already has all of this branch's commits"

    diff, cut = _clip(_git(repo, "diff", "--no-color", f"{upstream}...HEAD")[0])
    if cut:
        diff += f"\n[diff truncated — run git diff {upstream}...HEAD in {repo} for the rest]\n"

    return {"what": "git push", "repo": repo, "files": files[:MAX_FILES], "file_count": len(files),
            "stat": _stat(repo, f"{upstream}...HEAD"), "diff": diff,
            "diff_label": f"changes since {upstream} (git diff {upstream}...HEAD)",
            "note": note, "upstream": upstream, "commits": commits[:MAX_FILES]}


def summary(tool_name: str, args, cwd: str) -> dict | None:
    """A commit/push preview for this tool call, or None when it is not one (or not in a git repo)."""
    action = _action(tool_name, args)
    if not action.startswith("git "):
        return None
    repo = _root(_repo_dir(cwd, args))
    if not repo:
        return None
    verb = action.split()[-1]
    if verb in ("commit", "ci"):
        return _commit(repo, args, action)
    if verb == "push":
        return _push(repo)
    return None


def headline(info: dict, max_files: int = MAX_FILES) -> str:
    """A compact plain-text summary: what, the files (or commits), the stat line, and any warning."""
    lines = [f"{info['what']} in {info['repo']}"]
    commits = info.get("commits") or []
    files = info.get("files") or []
    if commits:
        where = f" ahead of {info['upstream']}" if info.get("upstream") else ""
        lines.append(f"{len(commits)} commit(s){where}:")
        shown = commits[:max_files]
        lines += ["  " + c for c in shown]
        if len(commits) > len(shown):
            lines.append(f"  … and {len(commits) - len(shown)} more")
    elif files:
        lines.append(f"{info.get('file_count', len(files))} changed file(s):")
        shown = files[:max_files]
        lines += ["  " + f for f in shown]
        if info.get("file_count", len(files)) > len(shown):
            lines.append(f"  … and {info['file_count'] - len(shown)} more")
    else:
        lines.append("no changed files")
    if info.get("stat"):
        lines.append("")
        lines.append(info["stat"].rstrip())
    if info.get("note"):
        lines.append("")
        lines.append(info["note"])
    return "\n".join(lines)


def diff_panel(info: dict) -> str:
    """The text the 'diff' toggle shows: a label, then the (already bounded) diff."""
    label = info.get("diff_label") or "diff"
    body = info.get("diff") or ""
    if not body.strip():
        return f"{label}\n\n(nothing to show)"
    return f"{label}\n\n{body.rstrip()}"
