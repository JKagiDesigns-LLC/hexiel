"""View and edit the system prompt — for this session, this directory, or globally.

`/prompt` (terminal and browser) shows the prompt the model currently works from
and lets the user edit it. Saved edits live in one of three places, in this
precedence:

1. this session  — kept in the saved chat, so resuming it keeps the edit
2. this directory — `<project>/.hexiel/system-prompt.md` (share it with the repo)
3. globally       — `~/.config/hexiel/system-prompt.md` (every session, anywhere)

No file edited → hexiel builds the default prompt (prompt.build_system_prompt).
"""

from __future__ import annotations

from pathlib import Path

FILENAME = "system-prompt.md"

SCOPE_LABEL = {"session": "this session", "directory": "this directory", "global": "global"}


def global_path() -> Path:
    from .config import home_config_dir
    return home_config_dir() / FILENAME


def dir_path(cwd: str) -> Path:
    return Path(cwd) / ".hexiel" / FILENAME


# ---------------------------------------------------------------- reading

def _read_file(path: Path) -> str | None:
    try:
        return path.read_text() if path.is_file() else None
    except OSError:
        return None


def source_of(session) -> str | None:
    """Where the current prompt comes from: "session", "directory", "global"
    or None for the default build."""
    if getattr(session, "prompt_override", None):
        return session.prompt_override
    for scope, path in (("directory", dir_path(session.cwd)), ("global", global_path())):
        if path.is_file():
            return scope
    return None


def _built_default() -> str:
    """A full default prompt, built here with no skills or toolchain (used only to
    find the base rules every default carries)."""
    from . import prompt as prompt_mod
    return prompt_mod.build_system_prompt("", "", "")


def base_rules(session) -> str:
    """The base rules an override must not lose: the session's own default when it has
    one, else a fresh build (so a session built with some other prompt still gets them).
    Only a hexiel default carries rules; a session with any other prompt keeps its own."""
    from .prompt import top_rule_block
    if getattr(session, "base_prompt", None):
        return top_rule_block(session.base_prompt)
    return top_rule_block(_built_default())


def default_prompt(session) -> str:
    """What build_system_prompt would produce right now (used on/for reset)."""
    text = getattr(session, "base_prompt", None)
    if text:
        return text
    from .skills import discover as discover_skills, prompt_section
    from .tooling import detect_toolchain, toolchain_section
    from . import prompt as prompt_mod
    return prompt_mod.build_system_prompt(session.cwd, prompt_section(discover_skills(session.cwd)),
                                          toolchain_section(detect_toolchain(session.cwd), session.cwd))


def get(session) -> dict:
    """What the /prompt modal shows: the current text and where it comes from."""
    default = default_prompt(session)
    return {"source": source_of(session) or "default",
            "text": carry_language_rule(session.system_prompt, base_rules(session)),
            "default": default}


# ---------------------------------------------------------------- changing

def save(session, text: str, scope: str, carry_base_rules: bool = False) -> str:
    """Store the edited prompt in `scope` ("session" | "directory" | "global")
    and make it live right away (the model sees it on its next step).
    carry_base_rules=True prepends the top rules block shown in the editor, so an edit
    that starts from the default keeps the reply-language rule and the like."""
    path = {"directory": lambda: dir_path(session.cwd), "global": lambda: global_path()}.get(scope)
    if scope != "session" and path is None:
        raise ValueError("scope must be 'session', 'directory' or 'global'")
    if not str(text).strip():
        raise ValueError("the system prompt can't be empty — use Reset to go back to the default")
    rules = base_rules(session)
    if carry_base_rules and rules and not str(text).startswith(rules):
        text = rules + "\n\n" + str(text).strip()
    if path is not None:
        try:
            path().parent.mkdir(parents=True, exist_ok=True)
            path().write_text(str(text).strip() + "\n")
        except OSError as exc:
            raise ValueError(f"could not write {path()}: {exc}")
    session.system_prompt = str(text).strip()
    session.prompt_override = scope
    session.save()      # kept with the saved chat (save() only stores it when prompt_override is set)
    where = {"session": "for this session only", "directory": f"in {dir_path(session.cwd)}",
             "global": f"in {global_path()}"}[scope]
    return f"system prompt saved {where} — the model sees it from its next step"


def reset(session) -> str:
    """Drop every override (session, directory, global) and rebuild the default prompt."""
    removed: list[str] = []
    if getattr(session, "prompt_override", None) == "session":
        removed.append("this session's edited copy")
    files = (("directory", dir_path(session.cwd)), ("global", global_path()))
    for scope, path in files:
        try:
            if path.is_file():
                path.unlink()
                removed.append(str(path))
        except OSError:
            pass
    session.prompt_override = None
    session.system_prompt = default_prompt(session)
    session.save()
    if removed:
        return "back to the default prompt (removed: " + "; ".join(removed) + ")"
    return "already on the default prompt"


def startup(session, resumed: dict | None) -> None:
    """Called once by build_session: restore a session-scoped edit from the saved
    chat, else apply whatever this directory / the global override file says.
    Also remembers the default prompt so Reset needs no rebuild."""
    session.prompt_override = None
    session.base_prompt = session.system_prompt
    text, source = None, "session"
    if resumed:
        saved = resumed.get("system_prompt") or ""
        if isinstance(saved, str) and saved.strip():
            text, source = saved, "session"
            if getattr(session.settings, "redact_secrets", "full") != "off":
                from . import redact
                text = redact.scrub(text)      # tape over a secret typed before redaction existed
    if text is None:
        for scope, path in (("directory", dir_path(session.cwd)), ("global", global_path())):
            found = _read_file(path)
            if found and found.strip():
                text, source = found.strip(), scope
                break
    if text and source != "default":
        session.system_prompt = carry_language_rule(text, base_rules(session))
        session.prompt_override = source


LANGUAGE_MARK = "answer in english"        # matched on whitespace-flattened, lower-cased text


def _flatten(text: str) -> str:
    return " ".join(text.split()).lower()


def carry_language_rule(text: str, rules: str) -> str:
    """An override saved before the default grew a base rule keeps working: the base
    rules (the "you are hexiel…" paragraph, where the reply-language rule lives) are
    put in front of the override. Nothing is attached when the override already states
    it, or when the rules lack it."""
    if not rules or LANGUAGE_MARK not in _flatten(rules) or LANGUAGE_MARK in _flatten(text):
        return text
    return rules + "\n\n" + text


# ---------------------------------------------------------------- session payload (session.py calls back)

def save_extra(session) -> dict:
    """Extra keys for Session.save() when this chat runs an edited prompt."""
    if getattr(session, "prompt_override", None):
        return {"prompt_override": session.prompt_override,
                "system_prompt": session.system_prompt}
    return {}
