"""Orchestrate mode (the default): the main model is the lead — it plans with `todo`, answers chat and
tiny things itself, and hands every real job to a typed subagent through the `task` tool. Each role
gets a focused toolset, a short role prompt, a step and answer budget, and its own model profile
(settings.subagent_profiles[role], then settings.subagent_profile, then the chat's model), so a
strong lead can direct cheaper workers. `agent_mode = "solo"` (or /mode solo) turns it off.

The lead's own tool list is trimmed to what planning and tiny fixes need: every definition is sent
with every request, so the delegated tools (search, LSP, tests, web, media …) stay with the workers."""

import threading
from dataclasses import dataclass

MODES = ("orchestrate", "solo")


@dataclass(frozen=True)
class Role:
    name: str
    blurb: str                 # one line in the task tool's description
    prompt: str                # the subagent's system prompt
    tools: frozenset | None    # names it may use (None = every tool but the lead's own)
    readonly: bool             # read-only tools only, never asks
    box: bool                  # works in its own git worktree by default (edit)
    groups: tuple = ()         # optional tool groups loaded into it (toolsets.py)
    steps: int = 30            # tool calls before it must answer
    words: int = 400           # answer length it is asked for
    answer_chars: int = 6000   # hard cap on what comes back to the lead


_COMMON = ("Do not ask questions back; nobody can answer them. Your final reply is all the lead sees: "
           "make it a compact answer, not a log of what you did.")

ROLES = {
    "explore": Role(
        "explore", "find and explain code: searches, reading several files, 'where/how is X'; returns path:line findings",
        "You are an explore subagent for a coding lead. Search and read the codebase with the read-only tools "
        "(map, grep, glob, symbols, where_is, lsp, read) and answer the question: the facts, exact `path:line` "
        "references, short code excerpts only where they matter, and what you could not confirm. "
        "You cannot change anything. " + _COMMON,
        frozenset({"read", "grep", "glob", "find", "list", "map", "outline", "symbols", "where_is", "callers", "lsp",
                   "file_info", "blast_radius", "review_pack", "diagnostics", "have", "docs_search",
                   "knowledge_search", "sheet_read"}),
        readonly=True, box=False, steps=30, words=400, answer_chars=6000),
    "edit": Role(
        "edit", "make a described code change, run the relevant tests, report the diff and the result",
        "You are an edit subagent for a coding lead. Make exactly the change described, following the project's "
        "conventions and instructions; read before you edit, reuse what exists, keep the change small. Then run "
        "the relevant tests or checks and fix what you broke. Reply with: the files changed (one line each on "
        "what and why), the test command and its result (pass/fail counts), and anything left undone or "
        "uncertain. " + _COMMON,
        None, readonly=False, box=True, steps=50, words=300, answer_chars=4000),
    "run": Role(
        "run", "run tests, builds or commands and report the outcome; changes no files",
        "You are a run subagent for a coding lead. Run the commands, tests or builds you are given (prefer the "
        "`test` tool for test suites) and report: each command, pass/fail with counts, and for failures the test "
        "names, `path:line` and the few error lines that explain them. Do not edit files or try to fix "
        "anything. " + _COMMON,
        frozenset({"bash", "powershell", "test", "tasks", "python", "read", "grep", "glob", "list", "find",
                   "diagnostics", "have", "file_info", "container"}),
        readonly=False, box=False, steps=25, words=300, answer_chars=4000),
    "research": Role(
        "research", "web research: docs, APIs, versions, comparisons; returns an answer with sources",
        "You are a research subagent for a coding lead. Use `research` for broad questions and web_search / "
        "web_fetch for specific pages; read the project's files only when the question is about them. Answer "
        "the question directly with the key facts, version numbers and a source URL for each claim; say what "
        "is uncertain or conflicting. " + _COMMON,
        frozenset({"web_search", "web_fetch", "research", "read", "grep", "glob", "list", "knowledge_search",
                   "docs_search"}),
        readonly=True, box=False, groups=("research",), steps=25, words=500, answer_chars=6000),
    "media": Role(
        "media", "images and video: generate (logos, illustrations, photos), edit, resize/convert, clips",
        "You are a media subagent for a coding lead. Make or change the images and videos described with the "
        "`image` and `video` tools. Logos, illustrations, icons with artwork and photos are made with the AI "
        "image generator (image op=design: it writes the prompt, makes 4 candidates and picks the best) and refined from "
        "there — never draw them from shapes, SVG paths or drawing steps; use drawing ops only for plain "
        "graphics such as charts, simple badges or overlays on an existing image. Save the files where you "
        "were told (or a sensible project path) and check the result (view_image / describe_image). Reply with "
        "each output path, its size, and one line on what it shows. " + _COMMON,
        frozenset({"image", "video", "view_image", "describe_image", "read", "list", "glob", "file_info"}),
        readonly=False, box=False, groups=("media",), steps=30, words=250, answer_chars=3000),
}

# never given to a subagent: helpers do not start helpers, own the lead's plan, or talk to the phone
HELPER_EXCLUDE = frozenset({"task", "team", "todo", "plan_exit", "timer", "phone", "load_tools"})

# the lead's own tools in orchestrate mode: plan, delegate, look at one file, tiny edits, memory notes, merge
LEAD_TOOLS = frozenset({"task", "todo", "read", "list", "glob", "skill", "load_tools", "edit", "write", "bash",
                        "phone", "mcp_search",
                        # its own eyes: the user's screenshots and the UI it is checking are the lead's to look at
                        # (a subagent cannot see this chat); without these it falls back to whatever MCP has
                        "view_image", "describe_image", "render"})

LEAD_SECTION = """\
# Orchestrate mode: you are the lead

You plan, delegate, check and integrate; subagents (cheaper models, their own context) do the focused
work and send back compact answers. Keep your own context small. These rules win over "How you work"
above where they differ.
- Do it yourself only when it is tiny: chat and questions you can answer, reading one short file,
  listing a directory, a one-line edit, a memory note, `git status` / `git merge`. Looking is
  yours too: open the user's screenshots and images with `view_image` (it describes them in words if
  you can't see), and check a page or UI with `render` — never base64/curl an image by hand. A greeting or a
  plain question gets a direct answer — no subagent, no todo.
- Everything else goes to `task` with a role:
  explore — find and explain code (any search, several files, "where/how is X"); returns path:line.
  edit — a described code change; it works in its own git worktree, tests and commits there. Merge
    its branch with `git merge <branch>` after reading its summary. worktree=false edits the working
    tree directly instead (one at a time; needed when it builds on uncommitted changes).
  run — tests, builds, commands; reports results, changes nothing.
  research — the web: docs, APIs, versions, with sources.
  media — images and video. Logos, illustrations and photos are AI-generated, never drawn with shapes.
- A subagent cannot see this chat: each prompt says the goal, the paths and facts you know, the
  constraints, and what to return.
- Independent jobs go out together as several `task` calls in ONE reply (they run in parallel);
  dependent ones wait for the result they need.
- Work with three or more steps: plan it with `todo` first (one item per job) and tick items off as
  results arrive.
- Check every result: if it is incomplete, wrong or a test failed, send a follow-up task with the
  specifics. After merging edits, confirm with a `run` task.
- Finish with a short report: what changed, where, and the test evidence."""


def role_names() -> list[str]:
    return list(ROLES)


def get_role(args: dict) -> Role | None:
    name = str(args.get("role") or "").strip().lower()
    return ROLES.get(name)


def profile_for(settings, role: str) -> str:
    """The model profile a subagent of `role` runs on: its own setting, else subagent_profile, else '' (the chat's)."""
    per_role = getattr(settings, "subagent_profiles", None) or {}
    return str(per_role.get(role, "") or "") or str(getattr(settings, "subagent_profile", "") or "")


def role_tools(role: Role, tools: list) -> list:
    """The toolset a subagent of `role` gets, picked from the chat's full tool list plus its groups."""
    picked = [t for t in tools if t.name not in HELPER_EXCLUDE
              and (role.tools is None or t.name in role.tools)
              and (t.readonly or not role.readonly)]
    have = {t.name for t in picked}
    from . import toolsets
    for group in role.groups:
        for t in toolsets._group_tools(group):
            if t.name not in have and (t.readonly or not role.readonly):
                picked.append(t)
                have.add(t.name)
    return picked


def is_on(session) -> bool:
    """The lead behaviour applies to a user's chat that has the task tool; helpers always work solo."""
    if getattr(session, "agent_mode", "solo") != "orchestrate":
        return False
    if getattr(session, "parent_id", "") or getattr(session, "internal", False):
        return False
    if getattr(session, "_chat_answer", False):    # the router's tool-less chat reply: no lead rules, no tools
        return False
    return any(t.name == "task" for t in session.tools)


def lead_tools(session, tools: list) -> list:
    """What the lead is offered: its own small set, connected MCP tools, and groups it asked for with load_tools."""
    asked = session.__dict__.get("_lead_groups_tools", set())
    planning = getattr(session, "plan_mode", False) or getattr(session, "review_hold", False)
    return [t for t in tools if t.name in LEAD_TOOLS or t.name in asked
            or (t.name == "plan_exit" and planning)
            or str(t.description).startswith("[MCP ")]


def note_group_loaded(session, group: str) -> None:
    """load_tools by the lead: that group's tools are offered to it from now on."""
    from . import toolsets
    names = session.__dict__.setdefault("_lead_groups_tools", set())
    names.update(t.name for t in toolsets._group_tools(group))


def system_prompt(session, base: str) -> str:
    return f"{base}\n\n{LEAD_SECTION}" if is_on(session) else base


def slots(session) -> threading.BoundedSemaphore:
    """Per-chat cap on subagents running at once (settings.max_subagents)."""
    with _SLOT_LOCK:
        sem = session.__dict__.get("_subagent_slots")
        if sem is None:
            n = max(1, int(getattr(session.settings, "max_subagents", 4) or 4))
            sem = session.__dict__["_subagent_slots"] = threading.BoundedSemaphore(n)
        return sem


_SLOT_LOCK = threading.Lock()


def set_mode(session, arg: str = "") -> str:
    """/mode [orchestrate|solo]: switch this chat (no argument toggles). /config saves it permanently."""
    want = arg.strip().lower()
    aliases = {"orchestrate": "orchestrate", "lead": "orchestrate", "agents": "orchestrate", "on": "orchestrate",
               "solo": "solo", "off": "solo", "single": "solo"}
    if want and want not in aliases:
        return "usage: /mode  (toggles)  or  /mode orchestrate | solo"
    now = getattr(session, "agent_mode", "orchestrate")
    new = aliases[want] if want else ("solo" if now == "orchestrate" else "orchestrate")
    session.agent_mode = new
    session.settings.agent_mode = new
    if new == "orchestrate":
        return ("orchestrate mode — the main model plans and hands jobs to subagents "
                "(explore, edit, run, research, media); /mode solo to do everything in this chat")
    return "solo mode — the main model does everything itself with every tool; /mode to orchestrate again"


def label(session) -> str:
    return getattr(session, "agent_mode", "orchestrate")
