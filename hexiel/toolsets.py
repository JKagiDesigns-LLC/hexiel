"""Optional tool groups, loaded only when useful — every tool definition is sent
with every request, so groups a session doesn't need stay out of the prompt.

A group loads automatically when the project looks like it needs it (e.g. data
files present), when listed in settings.toolsets, or on demand: the always-
present, tiny `load_tools` tool lets the model pull a group in mid-session."""

import re
from pathlib import Path

GROUPS = {
    "data": "spreadsheets & data: CSV/Excel/Parquet analysis with SQL, local SQLite databases, "
    "Postgres/MySQL by DSN (the `sql` tool), Excel read/write, charts, "
    "Jupyter notebook (.ipynb) cell editing plus running and converting one, "
    "JSON/YAML/TOML/XML/CSV convert + validate + diff",
    "schedule": "scheduled/recurring jobs (cron-like, runs even when hexiel is closed)",
    "docs": "question-answering over PDFs / Word / Markdown documents with page citations",
    "knowledge": "the user's synced reference documentation library (versioned docs for the "
    "technologies they use): knowledge_search",
    "web": "calling HTTP APIs (JSON bodies, auth from the secrets store), OpenAPI spec exploration, "
    "HTML tables to CSV, RSS/Atom feeds",
    "research": "deep web research: many searches + pages read in parallel, cited evidence pack",
    "desktop": "this machine's screen: screenshot capture, system clipboard read/write, "
    "OCR text extraction from images",
    "office": "Word / PowerPoint / Excel / PDF documents: read, create, fill templates, replace text, "
    "compare, mail merge, tables to CSV, PDF and slide images, pandoc conversions",
    "files": "bulk file work: rename with preview and undo, organise by type or EXIF date, "
    "duplicates, large/old files, folder sizes, checksums, zip/tar/7z",
    "media": "images and video: AI design of any picture (logo, icon, illustration, photo, banner: best of 4), "
    "image edit/resize/convert, charts, cards, AI video, trim/join/caption, videos with voice-over, "
    "understanding a video with no vision model (shot list, transcript, sound)",
    "serve": "a local web server for a folder, a built site or a generated report: start/stop/list, "
    "LAN or this machine only, single-page-app fallback",
    "system": "what this machine is doing: processes, listening ports, disk/memory/CPU, and stopping "
    "a process (with approval)",
    "protect": "lock a file with a password (AES-256-GCM), or destroy one (overwrite then delete)",
    "receipts": "receipts and invoices from pictures: OCR, then vendor/date/tax/total into a CSV or XLSX",
    "printables": "a CSV into print-ready pages: Code 128 barcodes, QR codes, labels, name badges, "
    "certificates (A4 at 300dpi)",
    "maths": "exact maths, unit conversion and statistics: symbolic algebra/calculus with sympy, "
    "units with pint, and stdlib/numpy statistics",
    "containers": "Docker, Docker Compose and Podman (run, exec, logs, build, compose up/down) "
    "and persistent environments (henv): Linux containers and Windows 11 VMs, kept across stop/start",
}
DATA_EXTS = {
    ".csv",
    ".tsv",
    ".xlsx",
    ".xlsm",
    ".xls",
    ".parquet",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".ipynb",
}
SKIP = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".hexiel",
}


def _group_tools(group: str) -> list:
    if group == "data":
        from .datatools import data_tools

        return data_tools()
    if group == "schedule":
        return [_schedule_tool()]
    if group == "docs":
        from .docqa import doc_tools

        return doc_tools()
    if group == "knowledge":
        from .knowledge import knowledge_tools

        return knowledge_tools()
    if group == "research":
        from .research import research_tools

        return research_tools()
    if group == "web":
        from .httptool import http_tool

        return [http_tool()]
    if group == "desktop":
        from .desktop import desktop_tools

        return desktop_tools()
    if group == "office":
        from .office import tool_def as ofdoc_tool

        return [ofdoc_tool()]
    if group == "files":
        from .files import tool_def as files_tool

        return [files_tool()]
    if group == "media":
        from .imagetools import tool_def as image_tool
        from .videolook import tool_def as look_tool
        from .videotools import tool_def as video_tool

        return [image_tool(), video_tool(), look_tool()]
    if group == "serve":
        from .serve import tool_def as serve_tool

        return [serve_tool()]
    if group == "system":
        from .sysinfo import tool_def as system_tool

        return [system_tool()]
    if group == "protect":
        from .protect import tool_def as protect_tool

        return [protect_tool()]
    if group == "receipts":
        from .receipts import tool_def as receipts_tool

        return [receipts_tool()]
    if group == "printables":
        from .printables import tool_def as printables_tool

        return [printables_tool()]
    if group == "maths":
        from .maths import tool_def as maths_tool

        return [maths_tool()]
    if group == "containers":
        from .tools import container_tool, henv_tool

        return [container_tool(), henv_tool()]
    return []


def _schedule_tool():
    from . import jobs
    from .tools import ToolDef, text_result

    def run(args, ctx):
        action = args.get("action", "list")
        if action == "list":
            items = jobs.load()
            return text_result(
                "\n".join(jobs.describe(j) for j in items) or "no scheduled jobs"
            )
        if action == "remove":
            return text_result(
                "removed" if jobs.remove(str(args.get("id", ""))) else "no such job",
                False,
            )
        try:
            job = jobs.add(
                args.get("name", ""),
                args.get("schedule", ""),
                args.get("prompt", ""),
                ctx.cwd,
                args.get("model", ""),
                args.get("access", "readonly"),
            )
        except ValueError as exc:
            return text_result(f"error: {exc}", True)
        note = "" if jobs.installed() else f"\nscheduler: {jobs.install()}"
        return text_result(
            f"scheduled job {job['id']} '{job['name']}' [{job['schedule']}] in {ctx.cwd} "
            f"({job['access']} access); results go to the hexiel inbox (/inbox){note}"
        )

    return ToolDef(
        "schedule",
        "Create, list or remove recurring jobs that run hexiel headless on a schedule, "
        "even when hexiel is closed (results arrive in the inbox with a desktop notification). "
        "schedule is a 5-field cron expression in local time (e.g. '0 8 * * 1' = Mondays 08:00, "
        "'*/30 9-17 * * 1-5' = every 30 min in work hours). prompt must be self-contained. "
        "access: readonly (default) or full (may edit files / run commands).",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["add", "list", "remove"]},
                "name": {"type": "string"},
                "schedule": {"type": "string"},
                "prompt": {"type": "string"},
                "access": {"type": "string", "enum": ["readonly", "full"]},
                "model": {"type": "string"},
                "id": {"type": "string"},
            },
            "required": ["action"],
        },
        run=run,
    )


DOC_EXTS = {".pdf", ".docx"}
OFFICE_EXTS = {".docx", ".pptx", ".xlsx", ".doc", ".odt", ".rtf"}
CONTAINER_FILES = {
    "dockerfile",
    "containerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
    "podman-compose.yml",
    "podman-compose.yaml",
}


def _has_container_files(root: Path) -> bool:
    """A Dockerfile/Containerfile/compose file at the top or one level down (e.g. docker/, deploy/)."""
    try:
        for child in root.iterdir():
            if child.name in SKIP:
                continue
            name = child.name.lower()
            if child.is_file() and (
                name in CONTAINER_FILES
                or name.startswith("dockerfile.")
                or name.endswith(".dockerfile")
            ):
                return True
            if child.is_dir() and any(
                p.name.lower() in CONTAINER_FILES for p in list(child.iterdir())[:200]
            ):
                return True
    except OSError:
        pass
    return False


def _looks_like(group: str, cwd: str) -> bool:
    if group == "knowledge":
        from .knowledge import has_content

        return has_content()
    if group == "desktop":
        from .desktop import _has_desktop

        return _has_desktop()
    if group == "containers":
        return _has_container_files(Path(cwd))
    if group == "docs":
        exts = DOC_EXTS
    elif group == "office":
        exts = OFFICE_EXTS
    elif group == "data":
        exts = DATA_EXTS
    else:
        return False
    root = Path(cwd)
    try:
        for child in root.iterdir():
            if child.name in SKIP:
                continue
            if child.is_file() and child.suffix.lower() in exts:
                return True
            if child.is_dir():
                if any(
                    p.suffix.lower() in exts
                    for p in list(child.iterdir())[:200]
                    if p.is_file()
                ):
                    return True
    except OSError:
        pass
    return False


# "make me a logo", "design an icon for…", "generate a hero image": a request to make a picture (cheap, no model)
_MAKE = r"\b(make|create|design|draw|generate|render|paint|produce|come up with|give me|(?:need|want) an?)\b"
_PICTURE = (
    r"\b(logo|icon|favicon|illustration|picture|image|photo|banner|poster|flyer|thumbnail|wallpaper|artwork|"
    r"mock-?up|mascot|sticker|hero image|cover art|drawing)s?\b"
)
_NOT_PICTURE = r"\b(docker|container|base|disk|vm|os|iso|registry|podman)\s+images?\b"


def wants_media(text: str) -> bool:
    """True when a message asks for a picture to be made: the media tools load before the model answers."""
    import re

    low = (text or "").lower()[:2000]
    if not re.search(_PICTURE, low) or re.search(_NOT_PICTURE, low):
        return False
    return bool(
        re.search(_MAKE + r"[^.?!\n]{0,60}" + _PICTURE, low)
        or re.match(r"\s*(an?\s+)?" + _PICTURE, low)
    )


_SCHEDULE_RE = re.compile(
    r"\b(?:schedul(?:e|ed|ing)|recurring|repeating|periodic(?:ally)?|cron|automation|automate|"
    r"every\s+(?:day|weekday|weekend|week|month|hour|morning|evening|night|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|\d+\s*(?:minutes?|hours?|days?))|"
    r"daily|weekly|monthly|yearly|remind\s+me|set\s+(?:up\s+)?a\s+(?:reminder|timer|job|task))\b",
    re.I,
)


def wants_schedule(text: str) -> bool:
    """True when a message asks for a recurring/scheduled job (the schedule tool group should load)."""
    return bool(_SCHEDULE_RE.search((text or "")[:2000]))


_HENV_RE = re.compile(
    r"\.(?:exe|msi)\b|\b(?:powershell|windows[- ]only|windows\s+(?:server|vm|app|software|program|"
    r"application|desktop|build)|visual\s+studio|virtual\s+machine|wine32|run\s+on\s+windows|"
    r"test\s+on\s+windows|old\s+ubuntu|glibc\s+2\.\d+)\b",
    re.I,
)


def wants_henv(text: str) -> bool:
    """True when a message clearly needs a Windows/other-OS environment (the containers group, incl.
    henv, loads before the model answers). Narrow on purpose: .exe/.msi, PowerShell, Windows-only."""
    return bool(_HENV_RE.search((text or "")[:3000]))


def autoload(session, text: str) -> str:
    """Load media for a picture request, schedule for a recurring-job request and containers for a
    Windows/other-OS environment request (toolsets = "auto" only). Returns what was added, or ''."""
    if getattr(session.settings, "toolsets", "auto") != "auto":
        return ""
    loaded = getattr(session, "loaded_toolsets", None)
    if loaded is None:
        loaded = set()
        session.loaded_toolsets = loaded
    added = []
    if "media" not in loaded and wants_media(text):
        added.append(load(session, "media"))
    if "schedule" not in loaded and wants_schedule(text):
        added.append(load(session, "schedule"))
    if "containers" not in loaded and wants_henv(text):
        added.append(load(session, "containers"))
    return "; ".join(a for a in added if a)


def load(session, group: str) -> str:
    names = {t.name for t in session.tools}
    added = [t for t in _group_tools(group) if t.name not in names]
    session.tools.extend(added)
    session.loaded_toolsets.add(group)
    return ", ".join(t.name for t in added)


def install(session, settings) -> None:
    """Load the groups this session needs and add the tiny `load_tools` tool."""
    from .tools import ToolDef, text_result

    session.loaded_toolsets = set()
    wanted = getattr(settings, "toolsets", "auto")
    for group in GROUPS:
        if (
            wanted == "all"
            or (isinstance(wanted, list) and group in wanted)
            or (wanted == "auto" and _looks_like(group, session.cwd))
        ):
            load(session, group)

    def run(args, ctx):
        group = str(args.get("group", "")).strip().lower()
        if group not in GROUPS:
            return text_result("unknown group — available: " + ", ".join(GROUPS), True)
        from . import orchestrate

        orchestrate.note_group_loaded(
            session, group
        )  # the lead asked for it: offer it to the lead too
        if group in session.loaded_toolsets:
            return text_result(f"'{group}' tools are already loaded")
        return text_result(
            f"loaded {group} tools: {load(session, group)} — use them from now on"
        )

    session.tools.append(
        ToolDef(
            "load_tools",
            "Load an extra tool group when the task needs it: "
            + "; ".join(f"{k} ({v})" for k, v in GROUPS.items()),
            {
                "type": "object",
                "properties": {"group": {"type": "string", "enum": list(GROUPS)}},
                "required": ["group"],
            },
            readonly=True,
            always_ok=True,
            run=run,
        )
    )
