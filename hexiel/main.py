"""hexiel CLI entry point: TUI, REPL, or one-shot (-p) modes."""

import argparse
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from . import __version__
from . import memory as memory_mod
from . import openwebui_compat
from . import prompt as prompt_mod
from . import prompt_edit
from . import settings_edit
from . import skills as skills_mod
from . import todo as todo_mod
from .config import load_config
from .session import Session
from .tooling import detect_toolchain, toolchain_section
from .tools import ToolContext, build_tools


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="hexiel",
        description="Terminal coding agent with memory, skills, native toolchain "
                    "integration, and auto-compacting context.")
    ap.add_argument("path", nargs="?", default=".", help="working directory (default: here)")
    ap.add_argument("-m", "--model", help="model profile name from config.toml")
    ap.add_argument("-p", "--print", dest="print_mode", metavar="PROMPT",
                    help="run one prompt headlessly, then exit")
    ap.add_argument("-y", "--yes", action="store_true",
                    help="auto-approve all tool calls (headless/scripted runs)")
    ap.add_argument("-c", "--continue", dest="continue_", action="store_true",
                    help="resume the most recent session")
    ap.add_argument("--repl", action="store_true", help="plain readline loop (no TUI)")
    ap.add_argument("--worktree", action="store_true",
                    help="run in a fresh git worktree of the directory (parallel runs never collide; "
                         "untracked .env-style files are copied in; merge or remove the worktree after)")
    ap.add_argument("--ci", nargs="?", const="", metavar="NOTES",
                    help="CI runner mode: review the pipeline's MR or commit (GitLab env), read-only, "
                         "findings posted back to the MR/commit when a token is set; optional notes "
                         "are appended to the prompt (e.g. --ci 'focus on the payment module')")
    ap.add_argument("--serve", action="store_true",
                    help="run the browser web UI instead of the TUI")
    ap.add_argument("--remote", action="store_true",
                    help="with --serve: also connect to Hexiel Remote (paid; `hexiel remote login` first)")
    ap.add_argument("--host", default="127.0.0.1", help="web UI bind host (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8777, help="web UI port (default: 8777)")
    ap.add_argument("--acp", action="store_true",
                    help="speak the Agent Client Protocol on stdio (Zed, JetBrains and other ACP editors)")
    ap.add_argument("--presets", action="store_true",
                    help="list ready-made model profiles for the major providers")
    ap.add_argument("--doctor", action="store_true",
                    help="run environment preflight checks and exit (grouped report with advice)")
    ap.add_argument("--fix", action="store_true", help="with --doctor: apply the safe generic fixes")
    ap.add_argument("--json", action="store_true", help="with --doctor: print the report as JSON")
    ap.add_argument("--install-lsp", metavar="SERVER", nargs="?", const="",
                    help="install a language server for the lsp tool (pyright, typescript, gopls, rust-analyzer, ...) "
                         "after asking; with no name, lists what this project needs")
    ap.add_argument("--review", metavar="BASE", nargs="?", const="HEAD",
                    help="print a review pack for the uncommitted changes (or everything since BASE) and exit")
    ap.add_argument("--audit", nargs="*", metavar="SESSION",
                    help="show where tokens went in your saved sessions (or the given session files) and what masking "
                         "old tool results would save, then exit")
    ap.add_argument("--setup", action="store_true", help="first-run guided wizard")
    ap.add_argument("--get-vision", action="store_true",
                    help="download the local vision model (Florence-2, ~265 MB) so image cards say what a picture shows")
    ap.add_argument("--get-faces", action="store_true",
                    help="download the face detector (~230 KB) so image cards count the people in a picture")
    ap.add_argument("--trust-project", action="store_true",
                    help="trust this project's plugins/ folder (its Python files then load at startup) and exit")
    ap.add_argument("-V", "--version", action="version", version=f"hexiel {__version__}")
    return ap.parse_args()


def build_session(cwd: str, model_name: str | None, resumed: dict | None = None,
                  reuse: Session | None = None, readonly_only: bool = False) -> Session:
    config = load_config(model_name)
    model_config = config.models.get(resumed["model"], config.model()) if resumed else config.model()
    settings = config.settings

    chain = detect_toolchain(cwd)
    skills = skills_mod.discover(cwd)
    tools = build_tools(chain)
    plugins = openwebui_compat.discover_plugins(cwd)
    tool_defs = openwebui_compat.plugin_tool_defs(plugins, cwd)
    from . import mcp_client
    mcp_servers = getattr(reuse, "mcp_servers", None) or mcp_client.start_servers(
        mcp_client.load_configs(cwd, config.mcp))   # reuse=an in-process session (/fork): never double-start
    mcp_defs = mcp_client.tool_defs(mcp_servers)
    mcp_deferred: list = []
    if mcp_client.should_defer(mcp_defs, settings):     # many MCP tools: find them on demand, not in every prompt
        mcp_deferred, mcp_defs = mcp_defs, []
    tool_defs = tool_defs + mcp_defs
    if tool_defs:
        known = {t.name for t in tools}
        tools = tools + [t for t in tool_defs if t.name not in known]
    from . import custom_tools                    # tools hexiel made for itself (.hexiel/tools/*.py)
    known = {t.name for t in tools}
    tools = tools + [t for t in custom_tools.discover(cwd) if t.name not in known]
    if readonly_only:                             # CI runner mode: investigate and report, never change files
        tools = [t for t in tools if t.readonly]
    custom_tools._fingerprints[cwd] = custom_tools.fingerprint(cwd)   # boot load counts as synced
    tool_ctx = ToolContext(cwd=cwd, chain=chain,
                           search_backend=settings.search_backend,
                           searxng_url=settings.searxng_url, skills=skills,
                           test_commands=tuple(settings.test_commands), tools=tools)

    system = prompt_mod.build_system_prompt(
        cwd, skills_mod.prompt_section(skills), toolchain_section(chain, cwd),
        task_state=(todo_mod.summary_line(cwd) if resumed else ""))
    session = Session(model_config, settings, cwd, tools, system)
    session.plugins = plugins                       # Filter plugins rewrite each message before the model sees it
    prompt_edit.startup(session, resumed)          # an edited /prompt (session copy, dir or global file) takes over
    session.mcp_servers = mcp_servers
    from . import permissions
    session.rules = permissions.load(cwd, config.permissions)
    from .tools import ToolDef
    from . import toolsets
    toolsets.install(session, config.settings)
    if mcp_deferred:
        mcp_client.install_search(session, mcp_deferred)
    from . import orchestrate
    session.tools.append(ToolDef(
        "task", "Hand a job to a subagent with its own context; only its compact answer comes back. "
        "Several task calls in one reply run in parallel. Roles: "
        + "; ".join(f"{r.name} ({r.blurb})" for r in orchestrate.ROLES.values())
        + ". Without a role: mode research (read-only) or write (implements and commits in its own git worktree).",
        {"type": "object", "properties": {
            "description": {"type": "string", "description": "3-6 word label"},
            "prompt": {"type": "string", "description": "the whole job: goal, known paths/facts, constraints, "
                                                        "what to return (it cannot see this chat)"},
            "role": {"type": "string", "enum": orchestrate.role_names()},
            "mode": {"type": "string", "enum": ["research", "write"]},
            "worktree": {"type": "boolean",
                         "description": "own git worktree (edit/write: default true; false = edit this tree)"}},
        "required": ["prompt"]},
        readonly=True, run=lambda args, ctx: session.run_subagent(args)))
    session.tools.append(ToolDef(
        "plan_exit", "Only in plan mode (or when the user asked to review first): submit your finished plan for the "
        "user's approval. Approval switches to build mode so you can carry it out; if they decline, revise the plan "
        "from their feedback and call it again.",
        {"type": "object", "properties": {"plan": {"type": "string", "description": "the complete step-by-step plan"}},
         "required": ["plan"]},
        readonly=True, run=lambda args, ctx: session.plan_exit(args)))
    if settings.consult_mode != "off" and (settings.planner_profile or settings.fallback_profile):
        from . import consult
        session.tools.append(consult.tool_def(session))       # the working model can ask the strong model for advice
    from . import timers, teams
    session.tools.append(timers.tool_def(session))            # countdowns the user sees for long waits
    session.tools.append(teams.tool_def(session))             # parallel teammates that message each other
    from . import marketplace
    if marketplace.sources():
        session.tools.append(marketplace.tool_def())          # browse the catalogues the user added
    from . import dcompact
    session.tools.append(ToolDef(
        "context_recall",
        "Retrieve exact text from earlier context that was deterministically compacted out of the prompt. "
        "Call with id='…' to fetch one archived item exactly, or query='…' to search archived items by keywords.",
        {"type": "object", "properties": {
            "id": {"type": "string", "description": "archived item id from the deterministic-compaction manifest"},
            "query": {"type": "string", "description": "keywords to search archived context"},
            "limit": {"type": "integer", "description": "how many matches to return (default 5)"},
            "max_chars": {"type": "integer", "description": "characters per returned item (default 4000)"},
        }},
        readonly=True, run=lambda args, ctx: dcompact.recall(
            session, query=str(args.get("query") or ""), blob_id=str(args.get("id") or ""),
            limit=int(args.get("limit") or 5), max_chars=int(args.get("max_chars") or 4000))))
    session.bind_tool_ctx(tool_ctx)
    # gitlab propose steps share the standard approval gate; "no" declines the step
    tool_ctx.on_step = (lambda kind, desc: session.on_approve(f"gitlab:{kind}",
                                                              {"step": desc}) != "no")
    if resumed:
        session.id = resumed["id"]
        session.messages = resumed.get("messages", [])
        session._context_manifest = resumed.get("context_manifest", [])
        if resumed.get("context_snapshot"):
            session._context_snapshot_id = resumed["context_snapshot"]
        # A resumed chat is sent to the model whole: real values (a secret it once read) come back
        # so it can keep using them. The views mask them on display, and share masks the export.
        session.timers = [t for t in resumed.get("timers", []) if isinstance(t, dict) and "ends" in t]
        settings_edit.restore_auto_mode(session, resumed)
    if readonly_only:                             # late appends (toolsets, consult) are filtered too
        session.tools = [t for t in session.tools if t.readonly]
    from . import availability
    availability.start(session)                   # which cloud accounts answer: checked once, in the background
    return session


def terminal_approval(tool_name: str, args: dict) -> str:
    shown = str(args)[:600]
    while True:
        sys.stderr.write(f"\nhexiel: allow {tool_name}? {shown}\n[y]es / [a]lways / [n]o: ")
        sys.stderr.flush()
        try:
            answer = input().strip().lower()[:1]
        except EOFError:
            return "no"
        if answer in ("y", "a", "n"):
            return {"y": "yes", "a": "always", "n": "no"}[answer]


def terminal_secret(prompt: str) -> str | None:
    """askpass.py in the plain terminal: a masked getpass when a person is at the keyboard, else no
    answer (the command fails at once instead of hanging a script or CI job)."""
    import getpass
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return None
    try:
        return getpass.getpass(f"\nhexiel: a command needs a password (the AI never sees it) — {prompt} ") or None
    except (EOFError, KeyboardInterrupt):
        return None


def headless_loop(session: Session, prompts: list[str]) -> bool:
    """Run the prompts; True when every turn finished without a provider error."""
    thinking = {"chars": 0}
    failed = {"error": False}

    def on_event(event, *payload, **_kw) -> None:
        if event == "thinking":
            # progress on stderr so reasoning models don't look hung; stdout stays the answer
            before = thinking["chars"] // 2000
            thinking["chars"] += len(payload[0])
            if thinking["chars"] // 2000 > before or before == 0 and thinking["chars"] == len(payload[0]):
                sys.stderr.write(f"\r(thinking… ~{thinking['chars'] // 4} tokens)")
                sys.stderr.flush()
            return
        if event == "rate_limited":
            sys.stderr.write(f"\n[rate limited — resuming automatically in {int(payload[0])}s]\n")
            sys.stderr.flush()
            return
        if event == "model_unreachable":
            sys.stderr.write(f"\n[model server not responding — retrying in {int(payload[0])}s: {payload[1]}]\n")
            sys.stderr.flush()
            return
        if event == "note":
            sys.stderr.write(f"\n{payload[0]}\n")
            sys.stderr.flush()
            return
        if event == "fallback":
            sys.stderr.write(f"\n[{payload[0]} limited — continuing on fallback {payload[1]}]\n")
            return
        if thinking["chars"] and event in ("text", "tool_call", "turn_end"):
            sys.stderr.write("\n")
            thinking["chars"] = 0
        if event == "text":
            sys.stdout.write(payload[0])
            sys.stdout.flush()
        elif event == "turn_end" and payload and isinstance(payload[0], dict) and payload[0].get("error"):
            sys.stderr.write(f"\nhexiel: {payload[0]['error']}\n")
            failed["error"] = True
        elif event == "compact_end" and payload and payload[0]:
            stats = payload[0]
            sys.stderr.write(f"\n[compacted {stats.get('before', 0) // 1000}k → "
                             f"{stats.get('after', 0) // 1000}k tokens]\n")
    session.on_event = on_event
    session.on_approve = terminal_approval
    session.ask_secret = terminal_secret
    for text in prompts:
        if text:
            sys.stderr.write(f"❯ {text}\n")
            try:
                session.run_turn(text)
            except Exception as exc:  # noqa: BLE001 - the incident is recorded; one sentence, not a traceback
                from .explain import crash
                sys.stderr.write(f"\nhexiel: {crash(exc)}\n")
                failed["error"] = True
    sys.stdout.write("\n")
    if session.usage_by_model:       # one line a script (or the benchmark) can read: tokens per model
        sys.stderr.write("HEXIEL_USAGE " + json.dumps(session.usage_by_model) + "\n")
    if os.environ.get("HEXIEL_CI_REPORT"):  # --ci: post the findings where the pipeline wants them
        from . import ci_mode
        ctx = ci_mode.ci_context()
        answer = next((m.get("content", "") for m in reversed(session.messages)
                       if m.get("role") == "assistant" and m.get("content")), "")
        if answer:
            sys.stderr.write(f"[ci] {ci_mode.report(ctx, answer)}\n")
    return not failed["error"]


def _repl_completer(session):
    """readline completer for --repl: slash commands, skills and file paths (Tab)."""
    from .complete import completions
    cwd = session.cwd

    def guide(text: str) -> list[str]:
        from . import commands as commands_mod
        if text.startswith("/"):
            names = [n for n, _, _ in commands_mod.BUILTIN if n.startswith(text[1:].lower())]
            names += list(commands_mod.discover(cwd))
            return sorted(set(names))
        if not text:
            return []
        paths = []
        for key in (text, f"./{text}") if not text.startswith(("./", "/", "~")) else (text,):
            for comp in (completions(key, cwd) or []):
                paths.append(comp["name"])
        return sorted(set(paths))

    def build(text: str, state: int) -> str | None:
        rows = guide(text)
        return (f"/{rows[state]}" if text.startswith("/") else rows[state]) \
            if state < len(rows) else None
    return build


def repl_loop(session: Session) -> None:
    session.on_event = repl_event
    session.on_approve = terminal_approval
    session.ask_secret = terminal_secret
    print("hexiel REPL — empty line to exit, /clear resets context, /compact forces compaction")
    try:                                       # best-effort Tab completion (slash cmds + paths)
        import readline
        readline.set_completer(_repl_completer(session))
        readline.set_completer_delims(" \t\n'\"")
        readline.parse_and_bind("tab: complete")
    except ImportError:
        pass
    while True:
        try:
            text = input("❯ ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if not text:
            return
        if text.startswith("/"):
            if text == "/clear":
                session.messages = []
                session.last_usage = {}
                print("(context cleared)")
                continue
            if text == "/compact":
                from .llm import make_provider
                provider = make_provider(session.model_config, session.settings)
                session.compact(provider, manual=True)
                continue
            print(f"unknown command {text} (REPL supports /clear /compact)")
            continue
        session.run_turn(text)
        print("\n")


def repl_event(event, *payload) -> None:
    if event == "text":
        sys.stdout.write(payload[0])
        sys.stdout.flush()
    elif event == "tool_call":
        call = payload[0]
        args = call.get("arguments", {})
        first = next((str(v) for v in args.values() if v), "")
        print(f"\n  {call['name']}({first[:60]})")
    elif event == "compact_end":
        stats = payload[0] if payload else {}
        if stats:
            print(f"  [compacted {stats.get('before', 0) // 1000}k -> "
                  f"{stats.get('after', 0) // 1000}k tokens]")


def jobs_cli(argv: list[str]) -> int:
    """hexiel jobs list | run <id> | remove <id> | tick | install"""
    from . import jobs
    cmd = argv[0] if argv else "list"
    if cmd == "tick":
        jobs.tick()
        return 0
    if cmd == "install":
        print(jobs.install())
        return 0
    if cmd == "run" and len(argv) > 1:
        job = next((j for j in jobs.load() if argv[1] in (j["id"], j["name"])), None)
        if not job:
            print("no such job")
            return 1
        ok, answer = jobs.run_job(job)
        print(answer)
        print(f"\n(delivered to {jobs.deliver(job, ok, answer)})")
        return 0 if ok else 1
    if cmd == "remove" and len(argv) > 1:
        print("removed" if jobs.remove(argv[1]) else "no such job")
        return 0
    items = jobs.load()
    print("\n".join(jobs.describe(j) for j in items) or "no scheduled jobs — ask hexiel to schedule one")
    print(f"\nscheduler {'installed' if jobs.installed() else 'not installed (hexiel jobs install)'}"
          f" · inbox: {jobs.inbox_dir()}")
    return 0


def main() -> None:
    """Run hexiel, then leave without waiting on a busy worker thread — on every way out (normal return,
    SystemExit, Ctrl+C), not just the TUI's: Python's exit handler joins the tool pool and a busy
    thread made closing hang, then a second Ctrl+C printed 'Exception ignored on threading shutdown'."""
    code = 0
    try:
        _main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
    except KeyboardInterrupt:
        code = 130
    leave_without_waiting(code)


def _main() -> None:
    from .remote import ensure_streams
    ensure_streams()                  # no console (Windows scheduled task): log to a file instead of crashing
    from .remote import load_service_env
    load_service_env()                # keys recorded by `hexiel remote install` (a service doesn't see your shell profile)
    from .auth import keys_into_env
    keys_into_env()                   # keys stored by setup / `hexiel auth set` — the shell's own values win
    if len(sys.argv) > 1 and sys.argv[1] in ("knowledge", "rag"):
        from .knowledge import cli as knowledge_cli
        raise SystemExit(knowledge_cli(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "auth":
        from .auth import cli as auth_cli
        raise SystemExit(auth_cli(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        from .doctor import wizard
        wizard(str(Path(sys.argv[2]).resolve()) if len(sys.argv) > 2 else os.getcwd())
        return
    if len(sys.argv) > 1 and sys.argv[1] == "doctor":
        from .doctor import doctor_main
        raise SystemExit(doctor_main(os.getcwd(), fix="--fix" in sys.argv, as_json_out="--json" in sys.argv))
    if len(sys.argv) > 1 and sys.argv[1] == "jobs":
        raise SystemExit(jobs_cli(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] in ("instructions", "import-agents"):
        from .instructions import cli as instructions_cli
        raise SystemExit(instructions_cli(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "marketplace":
        from .marketplace import cli as market_cli
        raise SystemExit(market_cli(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "remote":
        from .remote import remote_cli
        raise SystemExit(remote_cli(sys.argv[2:]))
    args = parse_args()
    cwd = str(Path(args.path).resolve())
    if getattr(args, "worktree", False):
        try:
            from . import worktree as wt_mod
            if not wt_mod.is_repo(cwd):
                raise SystemExit(f"hexiel: --worktree needs a git repository: {cwd}")
            w = wt_mod.create(cwd, "")
            cwd = str(w.path)
            print(f"▸ isolated in worktree {w.path} (branch {w.branch or '(detached)'}) — "
                  f"merge with `git merge {w.branch}` after review", file=sys.stderr)
        except SystemExit:
            raise
        except (subprocess.CalledProcessError, OSError) as exc:   # git (or the fs) said why
            detail = getattr(exc, "stderr", "") or str(exc)
            raise SystemExit(f"hexiel: could not create a worktree: {str(detail).strip()[:200]}")
    if args.serve and args.remote:
        from .remote import is_service_invocation, remote_cli
        if is_service_invocation(cwd, args.port):      # a service installed before 0.4.7: run automations only
            raise SystemExit(remote_cli(["run"]))
    os.chdir(cwd)

    if args.presets:
        from .presets import listing
        print(listing())
        return
    if args.trust_project:
        from .openwebui_compat import trust_project
        print(f"hexiel: trusted {trust_project(cwd)} — its plugins/ folder will load from now on")
        return
    if args.acp:
        from .acp import main as acp_main
        raise SystemExit(acp_main(args.model))
    if args.get_vision:
        from . import looker
        why = looker.runtime_missing()
        if why:
            print(why)
            raise SystemExit(1)
        last = {"n": ""}

        def progress(name, done, total):
            if name != last["n"]:
                last["n"] = name
                print(f"downloading {name} …", flush=True)
        looker.download(progress)
        print(f"local vision model ready in {looker.model_dir()}")
        return
    if args.get_faces:
        from . import faces
        why = faces.runtime_missing()
        if why:
            print(why)
            raise SystemExit(1)
        if faces.installed():
            print(f"face detector already downloaded: {faces.model_path()}")
            return
        print("downloading the face detector (~230 KB) …", flush=True)
        faces.download()
        print(f"face detector ready in {faces.model_path()}")
        return
    if args.audit is not None:
        from . import audit
        print(audit.main(args.audit))
        return
    if args.review is not None:
        from . import review
        print(review.build(cwd, args.review))
        return
    if args.install_lsp is not None:
        from . import lsp
        if not args.install_lsp:
            for name, ok, how in lsp.doctor_lines(cwd) or []:
                print(f"{'✓' if ok else '✗'} {name}" + ("" if ok else f"  —  hexiel --install-lsp {name}   ({how})"))
            if not lsp.doctor_lines(cwd):
                print("no source files here that a built-in language server handles")
            return
        def ask(desc: str) -> bool:
            if not sys.stdin.isatty():
                return False
            return input(f"hexiel: {desc}\nrun it? [y/N] ").strip().lower() in ("y", "yes")
        text, err = lsp.run_install({"server": args.install_lsp}, cwd, ask)
        print(("hexiel: " if not err else "hexiel: ") + text)
        raise SystemExit(1 if err else 0)
    if args.doctor:
        from .doctor import doctor_main
        raise SystemExit(doctor_main(cwd, fix=args.fix, as_json_out=args.json))
    if args.setup:
        from .doctor import wizard
        wizard(cwd)
        return

    if args.print_mode is None and not args.serve and sys.stdin.isatty() and sys.stdout.isatty():
        from .config import CONFIG_FILE
        if not CONFIG_FILE.exists() and not os.environ.get("HEXIEL_NO_SETUP"):
            from .doctor import wizard          # the very first start: find keys and agents, pick a model that answers
            try:
                wizard(cwd)
            except (EOFError, KeyboardInterrupt, OSError):
                pass
        from .instructions import offer_import
        try:
            offer_import(cwd)                 # one-time, prompted; declining is remembered
        except (EOFError, KeyboardInterrupt, OSError):
            pass
    resumed = Session.resume_latest(cwd) if args.continue_ else None
    ci_ = None
    if args.ci is not None:                       # --ci: headless review run (None = flag absent)
        from . import ci_mode
        ci_ = ci_mode.ci_context()
        os.environ["HEXIEL_CI_REPORT"] = "1"      # headless_loop reports the findings back after the turn
    try:
        session = build_session(cwd, args.model, resumed, readonly_only=bool(ci_ is not None and not args.yes))
    except ValueError as exc:                 # e.g. `hexiel -m typo`: say so instead of a traceback
        raise SystemExit(f"hexiel: {exc}")
    from . import henv as henv_mod
    henv_mod.startup_autostop()                  # stop idle henv environments in the background
    memory_mod.ensure_dirs(cwd)
    from . import reporter
    if reporter.mode() != "off":
        reporter.in_background(reporter.flush_outbox)      # reports queued while offline
    from . import remote
    remote.resume_if_orphaned()                           # a killed /remote-control chat (before 0.4.7) left it paused
    from . import telemetry as telemetry_mod
    telemetry_mod.ping_in_background()                                  # anonymous install/upgrade ping for the website counter
    from . import llm as llm_mod
    if session.model_config.keep_alive:                   # local models: pre-warm so the first real
        threading.Thread(                                 # message doesn't pay the 30–120s reload
            target=llm_mod.warm_up, args=(session.model_config,), daemon=True).start()
    if args.yes:
        session.auto_approve = True
        session.guard_commits = False          # -y is "everything"; use auto_approve = "except-commits" for the careful mode

    if args.print_mode is not None:
        session.__dict__["_oneshot"] = True         # a script's single question: a dead model server is an answer, not a wait
        prompts = [args.print_mode]
    elif ci_ is not None:                         # --ci implies a headless run: build the prompt
        from . import ci_mode
        prompts = [ci_mode.prompt_for(ci_, cwd, args.ci or "")]
    else:
        prompts = None

    if args.print_mode is not None or ci_ is not None:
        if not headless_loop(session, prompts):
            raise SystemExit(1)       # a failed model call must fail the script / CI job, not exit 0
    elif args.serve:
        try:
            from .webui import serve as webui_serve
        except ImportError as exc:
            raise SystemExit(f"web UI needs aiohttp:  pip install 'hexiel[serve]'  ({exc})")
        if args.remote:
            import asyncio
            from .remote import serve_with_remote
            try:
                asyncio.run(serve_with_remote(session, args.host, args.port))
            except KeyboardInterrupt:
                pass
        else:
            webui_serve(session, host=args.host, port=args.port)
    elif args.repl:
        repl_loop(session)
    else:
        from .tui import HexielTUI, prepare_terminal_graphics
        prepare_terminal_graphics()   # probe TGP/kitty support before stdin is owned + quiet acks
        result = HexielTUI(session, skills_mod.discover(cwd),
                           skills_mod.command_names(skills_mod.discover(cwd))).run()
        if result == "restart":      # /update installed a new version
            from .updater import restart
            restart()
        leave_without_waiting()


def leave_without_waiting(code: int = 0, grace: float = 1.0) -> None:
    """Quit, cancelling whatever is still running but never being held up by it. Python waits for non-daemon
    threads (the tool pool that runs a turn's tool calls) before it exits, so closing hexiel mid-task hung on
    whatever command or fetch was still running. So: ask every session to stop (this kills running commands),
    give the workers a moment to wind down, say plainly which ones would not stop, run the registered cleanups
    (MCP servers, remote control) and go. Nothing here may raise or block the exit — not even a second Ctrl+C."""
    import threading
    import time

    def busy():
        # Python's own exit handler (concurrent.futures.thread._python_exit) joins EVERY pool worker, daemon or
        # not — and a pool made from a daemon thread (the TUI's workers) has daemon workers that a plain
        # "non-daemon" filter misses, which is how closing still hung and then printed the traceback.
        pooled = set()
        try:
            from concurrent.futures import thread as _cft
            pooled = set(getattr(_cft, "_threads_queues", {}))
        except Exception:  # noqa: BLE001
            pass
        return [t for t in threading.enumerate()
                if t is not threading.main_thread() and t.is_alive() and (not t.daemon or t in pooled)]

    if not busy():
        if code:
            sys.exit(code)
        return                         # nothing to wait for: the normal exit is fine
    try:
        from .session import LIVE_SESSIONS
        for live in list(LIVE_SESSIONS):
            try:
                live.stop()
            except Exception:  # noqa: BLE001 - one stuck session must not keep the others running
                pass
    except Exception:  # noqa: BLE001
        pass
    deadline = time.monotonic() + grace
    try:
        while busy() and time.monotonic() < deadline:
            time.sleep(0.05)
    except KeyboardInterrupt:          # impatient second Ctrl+C: stop waiting, still leave cleanly
        pass
    left = busy()
    if left:
        names = ", ".join(sorted({t.name for t in left}))[:120]
        try:
            print(f"hexiel: {len(left)} background task(s) did not stop in time ({names}); "
                  "closing anyway — they end with the process.", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
    import atexit
    import os
    try:
        atexit._run_exitfuncs()
    except BaseException:  # noqa: BLE001 - leaving must not fail on a cleanup
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    os._exit(code)


if __name__ == "__main__":
    main()
