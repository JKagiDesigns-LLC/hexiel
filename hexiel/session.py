"""Session state: the agentic loop, token accounting, and auto-compaction."""

import json
import os
import queue
import re
import threading
import time
import uuid
import datetime

import httpx
from collections.abc import Callable
from pathlib import Path

from . import consult
from . import leaks
from . import explain as explain_mod
from . import llm
from . import prompt_edit
from . import todo as todo_mod
from .config import ModelConfig, Settings, home_data_dir
from .tools import ToolResult, CACHEABLE_TOOLS

COMPACT_PROMPT = """\
Your conversation is being auto-compacted to stay within the context window.
Summarize EVERYTHING above — all exchanges, all tool results — into a detailed,
information-dense markdown summary that lets you continue as if uninterrupted.
Use exactly these sections:

## Primary Task
What the user asked for, in their words, plus any refinements they made along the way.

## Recent Work
Every file read/written/edited (with paths), commands run, and tool results of note.

## Key Decisions & User Feedback
Choices made and why; explicit user preferences and corrections to preserve exactly.

## Errors & Fixes
Problems encountered and how each was resolved.

## Current State
The precise state when the conversation was cut: what is done, what is in flight,
current branch/diff/build status.

## Next Steps
What remains, so work can resume straight away.

## Durable Facts
Bullets of stable facts worth remembering in FUTURE sessions — build/test/run
commands, project conventions and layout, environment details, the user's stated
preferences. Not task progress. Omit the section if there are none.

Be dense, not exhaustive: exact paths, flags, names and numbers, but no narration, and leave out
anything that can simply be read again from the files. This is the replacement for everything that
gets dropped, but it must stay under about 900 words — a long summary is slow to write and slow to read.

ACCURACY RULES — the summary replaces your memory, so a wrong line in it becomes a "fact":
- Record only what the transcript actually shows. Never infer an outcome. A command, test run or
  process that was started but whose result you did not see is "started, outcome not seen" /
  "still running" — never "completed" or "passed".
- Copy numbers exactly as they were printed. Do not compute totals, percentages or counts that
  nobody printed, and do not turn a guess about a cause into a finding: label guesses
  "hypothesis (unverified)".
- If the transcript starts with an earlier <auto-compaction> summary, carry its still-valid facts
  forward unchanged and mark anything it said that later messages contradicted as superseded. Do not
  restate its conclusions as new discoveries.
- Under Key Decisions & User Feedback copy the user's corrections and standing instructions
  ("stop doing X", "we use Y, not Z") word for word. The user's later messages override anything else.
- Next Steps: only what the user asked for or what was explicitly in progress. Do not add new
  ideas, merges, deployments or clean-ups the user did not ask for.
"""

STEERING_NOTE = ("[The user sent this message while you were working. It takes priority over what you were "
                 "doing: read it now, acknowledge it, and change course if it says to.]\n\n")

ENV_MARK = "[environment — fresh facts for this turn only]"   # matches prompt.env_note's first line

COMPACT_MAX_TOKENS = 3000        # hard cap on a summary: on a local model every 1,000 tokens written costs minutes
COMPACT_UPDATE_SUFFIX = (
    "\n\nUPDATE MODE: an earlier checkpoint is already in the transcript. Consolidate it with the newer "
    "history into one updated summary; newer messages override stale facts, resolved items move out of "
    "Next Steps, and still-valid facts are carried forward without restating them as new discoveries.")
COMPACT_NUDGE = (
    "Your previous reply did not use the required summary template. Return only the summary with the exact "
    "section headings (## Primary Task, ## Recent Work, ## Key Decisions & User Feedback, ## Errors & Fixes, "
    "## Current State, ## Next Steps, and ## Durable Facts when applicable). Do not call tools.")
COMPACT_SECTIONS = ("## Primary Task", "## Recent Work", "## Key Decisions", "## Errors",
                    "## Current State", "## Next Steps")

ON_COMPACTION_NOTE = (
    "This session was auto-compacted: everything above this point is a summary of the "
    "earlier conversation. The user's instructions in it still apply, but the summary can be "
    "incomplete or wrong about the CURRENT state of processes, containers, files and test runs: "
    "before acting on a claim about system state, verify it with a quick read-only command. "
    "The user's messages after this point always override the summary. Continue the work in "
    "Next Steps unless the user says otherwise."
)


DEGENERATE_HELP = (
    "the model's output degenerated into a repeating pattern, so hexiel stopped it. This is "
    "usually a model-server problem (e.g. flash attention on some GPUs/iGPUs, or a context "
    "longer than the server's limit) — try /compact, restarting the model server, or /model")
DEGENERATE_CALLS_HELP = (
    "the model looped on the tool-call channel: one reply held the same tool call many times over, so "
    "hexiel stopped it before running the batch. This is a model-server problem, not something to retry "
    "as-is — hexiel moves to the next model; if it keeps happening, use /model or /compact")


def _degenerate(tail: str) -> bool:
    """A short unit repeated 40+ times at the end of the output (e.g. '#!#!#!…')."""
    import re as _re
    return bool(_re.search(r"(.{1,8}?)\1{39,}$", tail, _re.S)) and len(set(tail[-200:])) <= 8


def _degenerate_calls(calls: list) -> bool:
    """A reply whose tool-call channel looped: one identical call repeated many times in a single batch.

    A model that degenerates on tool calls does not stream text, so the `_degenerate` text guard never
    sees it; without this the whole batch runs (e.g. 150 copies of the same compile command), which looks
    like hexiel hanging. Legitimate fan-out is made of different jobs, so a repeated signature is the tell."""
    if len(calls) < 8:
        return False
    seen: dict = {}
    for call in calls:
        try:
            sig = (call.get("name"), json.dumps(call.get("arguments"), sort_keys=True, default=str))
        except (TypeError, ValueError):
            sig = (call.get("name"), str(call.get("arguments")))
        seen[sig] = seen.get(sig, 0) + 1
    return max(seen.values()) >= 5


# ---------------------------------------------------------------- tool calls written as plain text
# A model (gpt-oss on Ollama above all) sometimes writes its next tool call into the reply TEXT
# instead of the tool-call channel — the server passes the raw JSON through as content, and the
# turn would simply end with nothing run. Recognize the common shapes and turn the text back
# into a real call, so the work still happens.

import weakref
LIVE_SESSIONS: "weakref.WeakSet" = weakref.WeakSet()    # every session, subagents and plan steps included

_TEXT_CALL_SCAN = 4000              # never look for call JSON in more than this much reply text
_WRAPPER_KEYS = (("name", "arguments"), ("name", "args"), ("name", "parameters"),
                 ("tool", "arguments"), ("tool", "args"), ("tool", "parameters"),
                 ("function", "arguments"))


def _json_objects(text: str) -> list[tuple[dict, tuple[int, int]]]:
    """Every JSON object in the text, in order, with its (start, end) span. Deduplicated."""
    out, seen = [], set()
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text[:_TEXT_CALL_SCAN]):
        try:
            obj, end = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict) and obj:
            key = json.dumps(obj, sort_keys=True)[:400]
            if key not in seen:
                seen.add(key)
                out.append((obj, (m.start(), end)))
    return out


def _match_text_call(obj: dict, tools) -> tuple[str, dict] | None:
    """(tool_name, arguments) when this JSON object is plausibly a call to one of `tools`."""
    for name_key, args_key in _WRAPPER_KEYS:
        name, args = obj.get(name_key), obj.get(args_key)
        if isinstance(name, str) and args is not None:
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = None
            if isinstance(args, dict) and any(t.name == name for t in tools):
                return name, args
    fn = obj.get("function")                      # the OpenAI wire format echoed back whole
    if isinstance(fn, dict) and isinstance(fn.get("name"), str):
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = None
        if isinstance(args, dict) and any(t.name == fn["name"] for t in tools):
            return fn["name"], args
    # gpt-oss's built-in shell format: {"cmd": ["bash", "-lc", "ls -R"]}
    for key in ("cmd", "command"):
        val = obj.get(key)
        if isinstance(val, list) and val and all(isinstance(p, str) for p in val):
            if val[:2] == ["bash", "-lc"] and len(val) >= 3:
                return "bash", {"command": val[2]}
            import shlex
            return "bash", {"command": shlex.join(val)}
    # otherwise: keys that are exactly one tool's parameter names (required ones filled in);
    # several tools share keys ("command" is bash and powershell alike) — the registry's order
    # is the priority, so the first that fits wins
    for t in tools:
        schema = t.parameters or {}
        props = schema.get("properties") or {}
        if not props or set(obj) - set(props):
            continue
        if [k for k in schema.get("required", []) if k not in obj]:
            continue
        return t.name, dict(obj)
    return None


_XML_CALL = re.compile(r"<tool_call>\s*([A-Za-z_][\w.-]*)\s*((?:<arg_key>.*?</arg_key>\s*<arg_value>.*?</arg_value>\s*)*)</tool_call>\s*$", re.S)
_XML_ARG = re.compile(r"<arg_key>(.*?)</arg_key>\s*<arg_value>(.*?)</arg_value>", re.S)


def _xml_tool_call(text: str, tools) -> tuple[str, dict] | None:
    """GLM-style call written as text: <tool_call>bash<arg_key>command</arg_key><arg_value>ls</arg_value></tool_call>.
    Only when it ends the reply and names a real tool; numbers/booleans are coerced by the tool's schema."""
    m = _XML_CALL.search(text.strip())
    if not m:
        return None
    tool = next((t for t in tools if t.name == m.group(1)), None)
    if tool is None:
        return None
    props = (tool.parameters or {}).get("properties") or {}
    args: dict = {}
    for k, v in _XML_ARG.findall(m.group(2)):
        k, v = k.strip(), v.strip()
        kind = (props.get(k) or {}).get("type")
        try:
            if kind == "integer":
                v = int(v)
            elif kind == "number":
                v = float(v)
            elif kind == "boolean":
                v = v.lower() in ("true", "1", "yes")
            elif kind in ("array", "object"):
                v = json.loads(v)
        except ValueError:
            pass
        args[k] = v
    if [k for k in (tool.parameters or {}).get("required", []) if k not in args]:
        return None
    return tool.name, args


_P = r"[|\uff5c]\s*DSML\s*[|\uff5c]"          # DeepSeek writes ｜DSML｜ with full-width bars; some gateways use ASCII ones
_DSML_INVOKE = re.compile(rf"<\s*{_P}\s*invoke\s+name=\"([^\"]+)\"\s*>(.*?)(?:<\s*/\s*{_P}\s*invoke\s*>|$)", re.S)
_DSML_PARAM = re.compile(rf"<\s*{_P}\s*parameter\s+name=\"([^\"]+)\"([^>]*)>(.*?)<\s*/\s*{_P}\s*parameter\s*>", re.S)
_DSML_TAIL = re.compile(rf"(?:<\s*/?\s*{_P}\s*(?:invoke|function_calls)[^>]*>|\s)*")
_BRACKET_CALL = re.compile(r"\[tool call\]\s*([A-Za-z_][\w.-]*)\s*\(\s*(\{.*\})\s*\)\s*$", re.S)


def _dsml_tool_calls(text: str, tools) -> list[tuple[str, dict]]:
    """Every DeepSeek-style call written as text (a reply may hold several invokes):
    <｜DSML｜invoke name="write"><｜DSML｜parameter name="path" string="true">a.ts</｜DSML｜parameter>….
    Empty unless the calls are the point of the message — nothing but closing tags after the last one — and
    every one names a real tool with its required arguments (half a batch is never run)."""
    matches = list(_DSML_INVOKE.finditer(text))
    if not matches:
        return _dsml_orphan_params(text, tools)
    if not _DSML_TAIL.fullmatch(text[matches[-1].end():]):
        return []
    calls: list[tuple[str, dict]] = []
    for m in matches:
        tool = next((t for t in tools if t.name == m.group(1)), None)
        if tool is None:
            return []
        props = (tool.parameters or {}).get("properties") or {}
        args: dict = {}
        for k, attrs, v in _DSML_PARAM.findall(m.group(2)):
            kind = (props.get(k.strip()) or {}).get("type")
            if 'string="false"' in attrs or (kind in ("integer", "number", "boolean", "array", "object")
                                             and 'string="true"' not in attrs):
                try:
                    v = json.loads(v.strip())
                except ValueError:
                    pass
            args[k.strip()] = v
        if [k for k in (tool.parameters or {}).get("required", []) if k not in args]:
            return []
        calls.append((tool.name, args))
    return calls


_DSML_OPEN_PARAM = re.compile(rf"<\s*{_P}\s*parameter\s+name=\"([^\"]+)\"([^>]*)>")
_DSML_ANY_TAG = re.compile(rf"<\s*/?\s*{_P}[^>]*>")


def _dsml_orphan_params(text: str, tools) -> list[tuple[str, dict]]:
    """The provider swallowed the `<｜DSML｜invoke name="bash">` opener and left only the parameters (often
    with no closing tag either): `<｜DSML｜parameter name="command" string="true">ls`. The tool is the one whose
    parameter names fit — the registry's order breaks ties, as for bare JSON calls."""
    opens = list(_DSML_OPEN_PARAM.finditer(text))
    if not opens:
        return []
    args: dict = {}
    for i, m in enumerate(opens):
        end = opens[i + 1].start() if i + 1 < len(opens) else len(text)
        value = _DSML_ANY_TAG.sub("", text[m.end():end]) if i + 1 < len(opens) else _DSML_ANY_TAG.split(text[m.end():end])[0]
        args[m.group(1).strip()] = value.strip("\n") if "string=\"false\"" not in m.group(2) else value
    for t in tools:
        props = (t.parameters or {}).get("properties") or {}
        if props and not set(args) - set(props) and not [k for k in (t.parameters or {}).get("required", []) if k not in args]:
            for k, v in list(args.items()):
                if (props.get(k) or {}).get("type") in ("integer", "number", "boolean", "array", "object") \
                        and isinstance(v, str):
                    try:
                        args[k] = json.loads(v.strip())
                    except ValueError:
                        pass
            return [(t.name, args)]
    return []


def _dsml_tool_call(text: str, tools) -> tuple[str, dict] | None:
    calls = _dsml_tool_calls(text, tools)
    return calls[0] if calls else None


def _bracket_tool_call(text: str, tools) -> tuple[str, dict] | None:
    """`[tool call] bash({"command": "ls"})` — a model echoing the shape of a transcript line."""
    m = _BRACKET_CALL.search(text.strip())
    if not m or not any(t.name == m.group(1) for t in tools):
        return None
    try:
        args = json.loads(m.group(2))
    except ValueError:
        return None
    return (m.group(1), args) if isinstance(args, dict) else None


def _text_tool_call(text: str, tools) -> tuple[str, dict] | None:
    """A tool call the model wrote into its reply text, or None. Only when the call is the
    point of the message: a JSON answer that happens to reuse a tool's keys but sits inside
    a long prose reply is left alone."""
    if not text:
        return None
    dsml = _dsml_tool_call(text, tools)          # a write call carries a whole file: exempt from the size cap
    if dsml is not None:
        return dsml
    if len(text) > _TEXT_CALL_SCAN * 4:
        return None
    bracket = _bracket_tool_call(text, tools)
    if bracket is not None:
        return bracket
    xml = _xml_tool_call(text, tools)
    if xml is not None:
        return xml
    fences = [m.start() for m in re.finditer(r"```", text)]
    for obj, (start, end) in _json_objects(text):
        hit = _match_text_call(obj, tools)
        if hit is None:
            continue
        if sum(1 for f in fences if f < start) % 2:
            return None                           # inside a ``` block: an example being shown, never run
        if text[end:].strip(" \t\r\n.,;:!`"):
            return None                           # more reply after it: the JSON is part of an answer
        if len(text[:start].strip()) > 2000:
            return None                           # a data dump inside real prose: not a call
        return hit
    return None


SUBAGENT_SYSTEM = (
    "You are a focused research subagent working for a coding agent. Investigate the task with "
    "the read-only tools available (search, read, map, web), then reply with a concise, factual "
    "answer: findings, exact file paths and line numbers, and anything uncertain. Do not ask "
    "questions back; you cannot modify anything.")
SUBAGENT_LIMIT = "\n\n(Keep your final answer under ~400 words; include paths and line numbers.)"
SUBAGENT_WRITE = (
    "You are a self-contained coding subagent working inside your own git worktree: every file you "
    "write or edit lands there, so be ambitious but stay inside this task. Implement the change, "
    "run the relevant tests or commands to verify it (bash, test runner), commit the result on the "
    "current branch with a clear conventional message (one commit is enough; leave the tree clean), "
    "then reply with a concise summary: what changed and why, test evidence (commands + results), "
    "and anything uncertain or left undone. Do not ask questions back; nobody can answer them.")

def _subagent_mode(args: dict, role) -> str:
    """research (read-only), write (its own git worktree) or inplace (this tree, this chat's approvals)."""
    if role is not None:
        if role.readonly:
            return "research"
        off = args.get("worktree") is False or str(args.get("worktree", "")).strip().lower() in ("false", "no", "0")
        return "write" if role.box and not off else "inplace"
    mode = str(args.get("mode") or "research").strip().lower()
    if mode not in ("research", "write"):
        mode = ("write" if mode in ("worktree", "w", "1", "true", "yes") else "research")
    return mode


def _role_system(role, mode: str, cwd: str) -> str:
    """A role's system prompt, plus where it works; an editing role also follows the project's instructions."""
    text = role.prompt
    if mode == "write":
        text += ("\n\nYou work inside your own git worktree: every file you write lands there. When the change "
                 "works, commit it on the current branch with a clear conventional message (one commit, clean tree).")
    elif not role.readonly:
        text += "\n\nYou work directly in the user's working tree. Do not commit; leave the changes for the lead."
    if role.name == "edit":
        from .prompt import _project_docs
        docs = _project_docs(cwd)
        if docs:
            text += "\n\n# Project context\n\n" + docs[:8000]
    return text


STEP_GRACE = 3                # tool calls a subagent may still make after its budget note before it is stopped
STEP_BUDGET_NOTE = ("[system] Your tool-call budget for this task is used up. Do not call more tools: reply now "
                    "with your final answer from what you have found, and say what is left undone.")

FILE_TOOLS = {"write", "edit", "image", "video"}      # snapshotted before they run (/undo)


def strip_env_note(content: str) -> str:
    """The per-turn fresh-facts note is saved inside the user message it preceded; display
    (and turn-detection) want just what the person actually said. A legacy standalone note
    has no user words at all — it comes back empty."""
    if content.startswith(ENV_MARK):
        content = content.partition("\n\n")[2]
    for mark in AUTO_NOTE_MARKS:                  # notes hexiel attached after the person's words
        cut = content.find("\n\n" + mark)
        if cut >= 0:
            content = content[:cut]
    return content


AUTO_NOTE_MARKS = ("[knowledge — reference passages", "[project brief, gathered locally",
                   "[installed on this machine, for this request]")


def real_turn_starts(messages: list[dict]) -> list[int]:
    """Indexes where a user turn starts: real user messages, skipping the auto-compaction
    marker and mid-turn steering notes (neither opens a new turn)."""
    starts = []
    for i, m in enumerate(messages):
        if m.get("role") != "user":
            continue
        body = strip_env_note(str(m.get("content", ""))).strip()
        if not body or body.startswith(("<auto-compaction>", STEERING_NOTE)):
            continue
        starts.append(i)
    return starts


def turn_cut(messages: list[dict]) -> int:
    """Where 'branch from here' slices: the end of the newest completed turn — the first
    user-role message after it that isn't mid-turn steering (a compaction marker, a new
    turn's start, a stray legacy env note) belongs to what comes after, not before."""
    starts = real_turn_starts(messages)
    if not starts:
        return 0
    last = starts[-1]
    for i in range(last + 1, len(messages)):
        m = messages[i]
        if m.get("role") == "user" and not str(m.get("content", "")).startswith(STEERING_NOTE):
            return i
    return len(messages)


def fork_payload(session, upto: int | None = None) -> tuple[dict, int]:
    """The resume-style dict that boots a fork of `session` (/fork): everything through
    completed turn `upto` (1-based over real user turns; None or past-the-end keeps every
    completed turn — branch from here). Returns (data, turns_kept); the original session
    and its history file stay untouched."""
    msgs = session.messages
    starts = real_turn_starts(msgs)
    if not starts:
        return {}, 0
    if upto is None or upto >= len(starts):
        kept, cut = len(starts), turn_cut(msgs)
    else:
        kept = max(1, upto)
        cut = starts[kept] if kept < len(starts) else turn_cut(msgs)
    from . import prompt_edit
    data = {
        "id": uuid.uuid4().hex[:12],
        "created": time.time(),
        "cwd": session.cwd,
        "model": (getattr(session, "_escalated_from", None) or session.model_config).name,
        "messages": [dict(m) for m in msgs[:cut]],
    }
    if getattr(session, "auto_override", None):    # a /auto override rides the fork too
        data["auto_mode"] = session.auto_override
    data.update(prompt_edit.save_extra(session))   # an edited /prompt branches with the fork
    return data, kept


PLAN_MODE_ALLOWED = {"todo", "memory", "skill", "timer", "plan_exit"}   # bookkeeping still works in plan mode
PLAN_MODE_NOTE = ("[plan mode] Investigate with read-only tools and produce a step-by-step plan. "
                  "Do not try to change files or run commands. When the plan is ready, call plan_exit with the "
                  "complete plan: the user approves it there (switching to build mode) or sends feedback to revise it.")

REVIEW_HOLD_NOTE = ("[review hold] The user asked to review before you act. Investigate with read-only tools, write the "
                    "plan (recording it in the todo list is fine), then call plan_exit with the complete plan so they can "
                    "approve it. Do not start carrying it out and do not change anything until they approve.")
REVIEW_HOLD_BLOCK = ("The user asked to review the plan before anything is done, so no changes are made yet. Present the "
                     "plan and wait; they will say 'go ahead' when they approve it.")
_HOLD_RE = re.compile(
    r"wait\s+(?:for|until)\b[^.\n]{0,40}\b(?:my|me|i|your?\s+(?:input|ok|approval))\b"
    r"|\buntil\s+i\b"
    r"|\b(?:don'?t|do\s+not|no\s+need\s+to|not\s+yet)\s+(?:start|begin|proceed|implement|execute|make\s+any\s+changes|"
    r"change\s+anything|do\s+anything|act)\b"
    r"|\b(?:let\s+me|i\s+want\s+to|i'?d\s+like\s+to|i\s+will|i'?ll)\s+(?:review|approve|look\s+(?:at|over)|check|go\s+over|read)\b"
    r"[^.\n]{0,40}\b(?:first|plan|before)\b"
    r"|\b(?:just|only)\s+(?:make|give|write|draft|show|create|come\s+up\s+with)\s+(?:me\s+)?(?:a\s+|the\s+)?plan\b"
    r"|\bplan\s+only\b"
    r"|\b(?:ask|check|confirm|run\s+it\s+by)\s+(?:with\s+)?me\s*(?:first|before)?\b(?=[^.\n]{0,20}(?:first|before|$))"
    r"|\bfor\s+(?:my|me\s+to)\s+(?:review|approval|approve)\b"
    r"|\b(?:get|wait\s+for)\s+my\s+(?:ok|okay|approval|go[- ]?ahead|sign[- ]?off|confirmation)\b", re.I)
_APPROVE_RE = re.compile(
    r"\b(?:go\s+ahead|go\s+for\s+it|approved?|lgtm|looks\s+good|proceed|do\s+it|"
    r"(?:implement|execute|carry\s+out)\s+(?:it|the\s+plan|that)|start\s+(?:now|implementing|working|building))\b", re.I)


def review_hold_after(text: str, held: bool) -> bool:
    """Is the user asking hexiel to stop at the plan and wait for them? Set by phrases like 'make a plan and wait for
    my input'; it stays on through short revisions of the plan and ends when they approve ('go ahead')."""
    text = text or ""
    if _HOLD_RE.search(text):
        return True
    if _APPROVE_RE.search(text[:300]):
        return False
    return held and len(text) < 300


KEEP_GOING_NUDGE = ("(You stopped, but your todo list still has open steps: {steps}. Nobody is waiting to approve "
                    "each step — carry on with the next one now and keep going until every step is done. Stop only if "
                    "you are genuinely blocked on something only the user can decide, and then say exactly what you need.)")
KEEP_GOING_MAX_IDLE = 2   # replies in a row that end without a tool call despite the nudge: the model really is blocked

STALL_NUDGE = ("(Your last reply only announced an action ({said!r}) and contained no tool call, so nothing ran. "
               "Narrating does not execute anything: make the actual tool call now, through the tool-calling "
               "interface, with no preamble. If you are blocked on a decision only the user can make, say exactly "
               "what you need instead.)")
STALL_MAX = 2     # announce-only replies in a row that are nudged per turn before the turn is let go
_INTENT_RE = re.compile(r"^\s*(?:(?:ok(?:ay)?|now|so|next|alright)[,.:]?\s+)?(?:let me|let's|i'll|i will|i'm going to|"
                        r"emitting|running|calling|issuing|checking|proceeding)\b", re.I)


_NEEDS_USER_RE = re.compile(
    r"say the word|your (?:go-?ahead|word|call|approval|ok(?:ay)?|decision|permission|confirmation)\b|"
    r"(?:need|needs|awaiting|waiting for|wait for|pending) (?:your|an? explicit|the user)|"
    r"without (?:you|your)\b|before i (?:run|push|delete|deploy|proceed)|which (?:one )?(?:would you|do you)|"
    r"you (?:choose|decide|pick)|tell me (?:which|whether|how|what)", re.I)


def _needs_user(text: str) -> bool:
    """The reply asks for a go-ahead or a decision only the user can give. A keep-going nudge here would answer the
    question on the user's behalf (it is sent as a user message), so the turn ends and the question reaches them."""
    return bool(_NEEDS_USER_RE.search(text or ""))


def _announces_action(text: str) -> bool:
    """A short reply that ends on 'Let me check.' / 'Emitting.' — intent stated, tool call never made
    (some models drop the call when the reply is cut right after the announcement)."""
    t = (text or "").strip()
    if not t or len(t) > 600:
        return False
    last = re.split(r"\n\s*\n", t)[-1].strip()
    return bool(_INTENT_RE.match(last)) and len(last) < 200

EMPTY_NUDGE = ("(Your previous reply was empty. Continue the task: either call the next tool "
               "or reply to the user with your answer.)")

TRUNCATION_NUDGES = 2                  # auto-continuations when a reply is cut off at max_output_tokens
TRUNCATION_NUDGE = ("(Your previous reply was cut off at the model's output-token limit. "
                    "Continue from exactly where it stopped; if you were writing a large file, "
                    "keep going from that point instead of restarting it.)")

MALFORMED_CALL_RETRIES = 3             # re-asks per turn when the model's own tool call was unparseable
MALFORMED_CALL_NUDGE = ("(Your previous tool call was malformed and the server could not parse it, so it "
                        "did not run. Call the tool again with well-formed arguments. Keep the arguments "
                        "short: for a large file, write it in several smaller pieces instead of one long "
                        "command, and use the exact parameter names from the tool definition.)")

CACHE_TTL = 3600                       # provider-side prompt caches live about an hour
IDLE_COMPACT_MARGIN = 360              # compact this long BEFORE the TTL lapses
IDLE_COMPACT_MIN_TOKENS = 20_000       # smaller prompts are cheaper to re-read than to compact


def _is_empty_reply(msg: dict) -> bool:
    return (msg.get("role") == "assistant" and not (msg.get("content") or "").strip()
            and not msg.get("tool_calls"))


def repair_tool_pairs(messages: list[dict]) -> bool:
    """Give every tool call a result and drop results with no call, in place. A chat saved while a
    tool was running (hexiel killed, restarted or updated mid-command) otherwise fails every later
    request: providers reject a tool_use id that is not answered in the very next message.
    Returns True when anything changed."""
    changed = False
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.get("role") == "tool":                 # a result not directly after its call
            messages.pop(i)
            changed = True
            continue
        if msg.get("role") != "assistant" or not msg.get("tool_calls"):
            i += 1
            continue
        wanted = [c["id"] for c in msg["tool_calls"]]
        answered = set()
        j = i + 1
        while j < len(messages) and messages[j].get("role") in ("tool", "graphic"):
            m = messages[j]
            if m["role"] == "tool" and (m.get("tool_call_id") not in wanted
                                        or m.get("tool_call_id") in answered):
                messages.pop(j)
                changed = True
                continue
            if m["role"] == "tool":
                answered.add(m["tool_call_id"])
            j += 1
        missing = [{"role": "tool", "tool_call_id": cid, "is_error": True,
                    "content": "interrupted — hexiel stopped before this tool finished; "
                               "check its effects before retrying"}
                   for cid in wanted if cid not in answered]
        messages[j:j] = missing
        changed = changed or bool(missing)
        i = j + len(missing)
    return changed


MAX_UNATTENDED_RECOVERIES = 4   # failovers/backoffs per turn after a dropped or empty reply before asking the user
MAX_TIMEOUT_RETRIES = 2   # consecutive request timeouts before giving up (each already waited request_timeout)
FALLBACK_COOLDOWN = 1800.0    # a profile that hit its usage limit is skipped by fallbacks this long —
                              # retrying it with every request would raise the same error again; try again later.
                              # (A shorter provider-provided reset time is used instead.)
_limited_until: dict[str, float] = {}     # profile name -> monotonic time until it is skipped


def cool_down(name: str, retry_after: float | None = None) -> None:
    """Remember that this profile just ran into its usage limit, so the fallback chains skip it
    for a while instead of hammering it with every request."""
    wait = FALLBACK_COOLDOWN
    if retry_after:
        wait = min(max(float(retry_after), 60.0), FALLBACK_COOLDOWN)
    _limited_until[name] = time.monotonic() + wait


def cooling_down(name: str) -> bool:
    """True while a profile is deliberately skipped: after its own limit (this process), or because its cloud
    account was found unusable — a rejected key, no credits, a monthly limit, the budget stop — by any hexiel
    process in the last cloud_cooldown_minutes (availability.py)."""
    until = _limited_until.get(name, 0.0)
    if until and until <= time.monotonic():
        _limited_until.pop(name, None)
        until = 0.0
    if until:
        return True
    from . import availability
    return availability.unusable_name(name) is not None


def _left_out(tool, args, exc: KeyError) -> bool:
    """A KeyError naming one of the tool's own arguments that the call didn't include."""
    key = exc.args[0] if exc.args else None
    return (isinstance(args, dict) and isinstance(key, str) and key not in args
            and key in ((tool.parameters or {}).get("properties") or {}))


def _coerce_args(tool, args: dict) -> tuple[dict, str]:
    """Coerce a tool call's scalar arguments to the types its schema declares, returning (args, error).

    A model may send `"6"` for an integer, `"false"` for a boolean, or `"2.5"` for a number; the tool
    then does `int(args["k"])`/`bool(...)` and raises (filed as a hexiel incident) or, worse, reads the
    wrong value. Only integer/number/boolean fields are touched — a string field is legitimately a
    string — and a value that cannot be read as the declared type is reported as the model's mistake
    (a message to retry), never an incident. Same spellings as helpers.as_bool, kept local so a tool
    call needs no import of the tool layer."""
    props = (tool.parameters or {}).get("properties") or {}
    if not isinstance(args, dict):
        return args, ""
    out = dict(args)
    for key, value in args.items():
        kind = (props.get(key) or {}).get("type")
        if kind not in ("integer", "number", "boolean") or value is None:
            continue
        if kind == "integer" and not isinstance(value, bool):
            try:
                out[key] = int(str(value).strip())
            except (TypeError, ValueError):
                return args, f"{key} must be a whole number, got {value!r}"
        elif kind == "number" and not isinstance(value, bool):
            try:
                out[key] = float(str(value).strip())
            except (TypeError, ValueError):
                return args, f"{key} must be a number, got {value!r}"
        elif kind == "boolean" and not isinstance(value, bool):
            text = str(value).strip().lower()
            if text in ("1", "true", "yes", "y", "on"):
                out[key] = True
            elif text in ("0", "false", "no", "n", "off"):
                out[key] = False
            else:
                return args, f"{key} must be true or false, got {value!r}"
    return out, ""


WAKE_PROMPT = ("[system] {notes}\nRead the result and carry on with the task you were doing "
               "(fix failures, or report that it passed).")



def _read_delta(old: str, new: str):
    """A re-read of a file that changed since the model last read it (usually its own edits): the unified diff
    against that earlier read instead of the whole file again, when the diff is clearly smaller. None = send all."""
    import difflib
    old_lines, new_lines = old.splitlines(), new.splitlines()
    if not old_lines or not new_lines or old_lines[0] != new_lines[0]:      # first line is the path
        return None
    strip = lambda ls: [re.sub(r"^ *\d+  ", "", ln, count=1) for ln in ls[1:]]
    diff = list(difflib.unified_diff(strip(old_lines), strip(new_lines), "earlier read", "now", n=2, lineterm=""))
    body = "\n".join(diff)
    if not diff or len(body) > len(new) * 0.5:
        return None
    return ToolResult(text=f"{new_lines[0]}\nchanged since your earlier read of it (still above); only the "
                           f"changes are shown — line numbers are in the @@ headers. Read with a different offset "
                           f"for a fresh full copy.\n{body}")


def _spends(tool, args: dict, ctx) -> str:
    """What a call would spend money on (ToolDef.costly), or ''. A failing check asks rather than spends."""
    check = getattr(tool, "costly", None)
    if not check or tool.readonly:
        return ""
    try:
        return str(check(args, ctx) or "")
    except Exception:  # noqa: BLE001
        return f"{tool.name} may spend money"

class Session:
    def __init__(self, model_config: ModelConfig, settings: Settings, cwd: str,
                 tools: list, system_prompt: str, on_event: Callable = None,
                 on_approve: Callable = None):
        self.model_config = model_config
        self.settings = settings
        self.cwd = cwd
        self.tools = tools
        self.system_prompt = system_prompt
        self._on_event = on_event or (lambda *_a, **_k: None)
        def self_default(*_):                    # headless runs approve everything; plan_exit must not rely on it
            return "yes"
        self._default_approve = self_default
        self._on_approve = on_approve or self_default
        # (prompt) -> str | None: a masked password prompt in the UI for sudo/ssh/git (askpass.py). None = no UI
        # can ask, and the command fails fast instead of hanging. The answer never enters the chat.
        self.ask_secret = None
        self.web_base = ""                       # the local web UI's address, once one is serving this session
        self.busy_probe = None                   # set by a web view: is a turn running (for its Stop button)
        self.remote_notify = None                # set while Hexiel Remote is on: (kind, text) -> push to the phone
        self.mirrors: list = []                  # other views of this chat (Hexiel Remote): see add_mirror
        self.dismiss_approval = lambda: None     # the primary UI closes its approval prompt when a mirror answers first
        self.id = uuid.uuid4().hex[:12]
        self.findings = None                     # shared Findings board (created by the lead on first helper)
        self.parent_id = ""                      # set on subagent/team helpers: the chat that started them (they are not separate sessions)
        self.created = time.time()
        self.messages: list[dict] = []
        self.mcp_servers: list = []   # started MCP servers (see mcp_client)
        self.review_hold = False        # the user asked to review the plan first: no changes, no keep-going nudges
        self.plan_mode = False          # read-only planning: no writes/commands run
        self.loaded_toolsets: set = set()   # optional tool groups in use (toolsets.py)
        self.agent_mode = getattr(settings, "agent_mode", "orchestrate")   # lead + subagents, or solo (orchestrate.py)
        self.max_steps = 0                  # a subagent's tool-call budget per turn (0 = none)
        self.checkpoints: list[list] = []   # per turn: [(path, original bytes | None)] for /undo
        self.timers: list[dict] = []        # countdowns for long waits (timers.py), shown in every view
        from . import testrun as testrun_mod
        testrun_mod.listen(self._tests_changed)   # test-suite progress (testrun.py) reaches every view
        from . import hooks as hooks_mod
        self.hooks = hooks_mod.load(cwd)     # user commands on agent events (hooks.py)
        self.usage_totals = {"requests": 0, "prompt_tokens": 0, "cached_tokens": 0,
                             "completion_tokens": 0}
        self._provider_override = None  # set when auto-resume switches to the fallback profile
        from .permissions import Rules
        self.rules = Rules()            # allow/ask/deny rules (permissions.py)
        self.last_usage: dict = {}
        self.total_completion_tokens = 0
        self.auto_approve = settings.auto_approve
        self.guard_commits = settings.guard_commits       # auto-approve, but still ask before git/svn commits
        self.compacting = False
        self.usage_by_model: dict[str, dict] = {}     # model id -> {requests, prompt, cached, completion}: what each model cost
        self.internal = False      # True for hexiel's own helper sessions (delegated steps, briefings): their prompts are not the user's
        self.ephemeral = False     # throwaway context (/sidequest): never written to the sessions folder
        self.active_model = ""     # "model · role" while a /delegate role (planner/worker) is working; "" otherwise
        self.active_config = None  # that model's profile; meaningful only while active_model is set
        self._usage_msgs = 0       # len(messages) when the request behind last_usage was sent
        self._usage_model = ""     # model key that produced last_usage (token counts are per model)
        self._usage_sig = ""       # request shape (system + tools) that produced last_usage
        self._profile_overrides: dict[str, dict] = {}   # session-only per-profile overrides (context window, model, …)
        self._settings_overrides: dict[str, object] = {}   # session-only [settings] overrides
        self._context_manifest: list[dict] = []   # deterministic compaction archive index (lossless recall)
        try:
            from . import config as config_mod
            self._config_sig = self._config_signature(config_mod.CONFIG_FILE)
        except Exception:  # noqa: BLE001
            self._config_sig = None
        self._pending: list[str] = []          # messages the user typed while a turn was running
        self._pending_lock = threading.Lock()
        self._stop = threading.Event()
        LIVE_SESSIONS.add(self)    # main.leave_without_waiting() cancels whatever is still running on exit
        self._tool_ctx = None  # bind with bind_tool_ctx() before run_turn

    # ---------------------------------------------------------------- model / config

    @staticmethod
    def _model_key(mc) -> tuple:
        """Identity of the model behind a profile (not the profile name): token counts are per model."""
        return (getattr(mc, "provider", ""), getattr(mc, "model", ""), getattr(mc, "base_url", ""))

    def set_model_config(self, mc) -> None:
        """Switch the session's model profile, dropping token counts measured by a different model."""
        old = getattr(self, "model_config", None)
        if old is not None and self._model_key(old) != self._model_key(mc):
            self.last_usage = {}
            self._usage_msgs = 0
            self._usage_model = ""
        self.model_config = mc

    @staticmethod
    def _config_signature(path):
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _reload_config_if_changed(self) -> None:
        """Pick up per-profile edits made by another hexiel window at the next turn boundary.
        Only model profiles are refreshed (session-only settings stay this chat's); session-only
        overrides for a profile win over the file."""
        try:
            from . import config as config_mod
            sig = self._config_signature(config_mod.CONFIG_FILE)
            if sig is None or sig == getattr(self, "_config_sig", None):
                return
            self._config_sig = sig
            cfg = config_mod.load_config()
            name = self.model_config.name
            mc = cfg.models.get(name)
            if mc is None:
                return
            overrides = getattr(self, "_profile_overrides", {}).get(name)
            if overrides:
                import dataclasses
                mc = dataclasses.replace(mc, **overrides)
            if mc != self.model_config:
                self.set_model_config(mc)
                self.on_event("note", f"↻ reloaded profile {name} from config "
                                      f"(context window {self.effective_window():,}, "
                                      f"fallbacks: {', '.join(mc.fallbacks) or 'none'})")
            # refresh [settings] changed by another window, keeping session-only overrides
            import dataclasses as _dc
            overrides = getattr(self, "_settings_overrides", {})
            settings_changed = False
            for f in _dc.fields(self.settings):
                if f.name in ("auto_approve", "guard_commits") or f.name in overrides:
                    continue
                val = getattr(cfg.settings, f.name, None)
                if val is not None and getattr(self.settings, f.name, None) != val:
                    setattr(self.settings, f.name, val)
                    settings_changed = True
            if settings_changed:
                self.on_event("note", "↻ reloaded settings from config")
        except (Exception, SystemExit):  # noqa: BLE001 - a broken config must never stop a running chat
            pass

    def effective_window(self, mc=None) -> int:
        """The context window actually available to a model: profile context_window, capped by
        Ollama's num_ctx when pinned."""
        mc = mc or self.model_config
        window = max(int(getattr(mc, "context_window", 0) or 0), 1)
        num_ctx = int(getattr(mc, "num_ctx", 0) or 0)
        if num_ctx > 0:
            window = min(window, num_ctx)
        input_cap = int(getattr(mc, "input_window", 0) or 0)
        if input_cap > 0:
            window = min(window, input_cap)
        # provider working-context caps (OpenCode keeps a cost-effective ceiling below huge catalog windows)
        provider = str(getattr(mc, "provider", "")).lower()
        model = str(getattr(mc, "model", "")).lower()
        if provider == "anthropic" and "claude" in model:
            window = min(window, 432_000)
        elif provider == "openai":
            import re as _re
            m = _re.match(r"gpt-(\d+)(?:\.(\d+))?", model)
            if m:
                major, minor = int(m.group(1)), int(m.group(2) or 0)
                if major > 6 or (major == 6 and minor >= 1):
                    window = min(window, 500_000)
        return window

    def output_reserve(self, mc=None) -> int:
        """Room kept for the reply so prompt + max output cannot exceed the model's window."""
        mc = mc or self.model_config
        window = self.effective_window(mc)
        want = max(int(getattr(mc, "max_output_tokens", 0) or 0), 0)
        return min(want, max(256, window // 8), max(0, window // 2))

    def prompt_window(self, mc=None) -> int:
        """How many tokens the prompt (system + tools + history) may occupy."""
        mc = mc or self.model_config
        return max(1, self.effective_window(mc) - self.output_reserve(mc))

    def request_max_output_tokens(self, mc=None) -> int:
        """The reply limit fitted to the room this prompt actually leaves, with a 15% safety
        margin for dense code (OpenCode's outputLimit idea). Never below 256 tokens."""
        mc = mc or self.model_config
        want = max(int(getattr(mc, "max_output_tokens", 0) or 0), 256)
        window = self.effective_window(mc)
        current = max(self.estimate_tokens(), self.tokens_now())
        room = window - current - int(current * 0.15)
        floor = min(1024, max(256, window // 4))
        return max(min(want, max(floor, room)), 256)

    # ---------------------------------------------------------------- run turn

    def stop(self) -> None:
        self._stop.set()

    def record_usage(self, model: str, usage: dict | None) -> None:
        if not usage:
            return
        u = self.usage_by_model.setdefault(model, {"requests": 0, "prompt": 0, "cached": 0, "completion": 0})
        u["requests"] += 1
        u["prompt"] += usage.get("prompt_tokens", 0)
        u["cached"] += usage.get("cached_tokens", 0)
        u["completion"] += usage.get("completion_tokens", 0)
        # the daily cloud budget (router.py): routing calls, chat answers and overflow turns all count
        from . import router as router_mod
        if self.__dict__.get("_router_charge", None) is None:
            self._router_charge = router_mod.charge_targets(self)
        if model in self._router_charge:
            router_mod.charge_daily(sum(usage.get(k, 0) for k in ("prompt_tokens", "completion_tokens")))
        if not self.internal:              # a cycle limit nearly or fully spent is said once, in the chat that hit it
            from . import spend
            for line in spend.alerts(self.settings):
                self.on_event("note", line)

    def merge_usage(self, other: "Session") -> None:
        """Fold a helper session's per-model usage into this one (delegated steps, briefings, subagents)."""
        for model, u in other.usage_by_model.items():
            mine = self.usage_by_model.setdefault(model, {"requests": 0, "prompt": 0, "cached": 0, "completion": 0})
            for key, value in u.items():
                mine[key] += value

    def accounts_in_use(self) -> set:
        """The bills the model working right now is paid from (spend.py): the chat's own model, and the one a step,
        a summary or advice is running on at this moment. Empty while only models on your own machines run."""
        from . import spend
        configs = [self.model_config] + ([self.active_config] if self.active_model and self.active_config else [])
        return {a for a in (spend.account_for(mc) for mc in configs) if a}

    def set_active_model(self, mc, role: str = "") -> None:
        """Tell the UIs which model is doing the work right now (the status line shows it)."""
        self.active_model = f"{mc.model} · {role}" if role else ""
        self.active_config = mc
        self.on_event("model_active")

    # -- messages typed while a turn is running ("steering")

    def queue_message(self, text: str) -> None:
        """The user typed something while hexiel was busy. It is read by the model before its next step
        (or answered as a follow-up turn if the turn ends first) — never dropped."""
        text = text.strip()
        if text:
            with self._pending_lock:
                self._pending.append(text)

    def has_pending(self) -> bool:
        with self._pending_lock:
            return bool(self._pending)

    def take_pending(self) -> list[str]:
        with self._pending_lock:
            items, self._pending = self._pending, []
        return items

    def _deliver_pending(self) -> None:
        items = self.take_pending()
        if not items:
            return
        for text in items:
            # real text to the model (see _turn_body); the views mask it when they render
            self.messages.append({"role": "user", "content": STEERING_NOTE + text})
            consult.note_user_message(self, text)
        self.on_event("note", "↳ hexiel read your new message" if len(items) == 1
                      else f"↳ hexiel read your {len(items)} new messages")
        self.save()

    # The primary UI (terminal or web) owns on_event / on_approve and swaps them freely. Mirrors — a browser
    # driving this same chat through Hexiel Remote — see every event too, and may answer an approval.
    @property
    def on_event(self):
        primary, mirrors = self._on_event, self.mirrors
        if not mirrors:
            return primary

        def fan_out(event, *payload, **kw):
            primary(event, *payload, **kw)
            for mirror in list(mirrors):
                try:
                    mirror.on_event(event, *payload, **kw)
                except Exception:  # noqa: BLE001 - a broken mirror must not break the chat
                    pass
        return fan_out

    @on_event.setter
    def on_event(self, fn) -> None:
        self._on_event = fn

    APPROVAL_REMINDER = 15.0                     # seconds an approval waits before the phone is told

    @property
    def on_approve(self):
        primary, mirrors = self._on_approve, self.mirrors
        # Every mirror is asked, watched or not: it keeps the prompt for a phone that opens the chat (or wakes up)
        # after the step began. Asking only mirrors with a viewer at that instant left such a phone at "waiting…".
        ask = primary if not mirrors else (lambda *args: self._ask_everywhere(primary, list(mirrors), args))
        notify = self.remote_notify
        if ask is None or notify is None:
            return ask
        return lambda *args: self._ask_with_reminder(ask, notify, args)

    def _ask_with_reminder(self, ask, notify, args: tuple) -> str:
        """With remote control on, an approval nobody answers for a while is pushed to the phone."""
        tool = str(args[0]) if args else "a step"
        params = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
        detail = next((str(params[k]) for k in ("command", "path", "url", "step", "text") if k in params), "")
        summary = f"{tool}: {' '.join(detail.split())}"[:200] if detail else tool
        timer = threading.Timer(self.APPROVAL_REMINDER, notify, ("approval", summary))
        timer.daemon = True
        timer.start()
        try:
            return ask(*args)
        finally:
            timer.cancel()

    @on_approve.setter
    def on_approve(self, fn) -> None:
        self._on_approve = fn

    def add_mirror(self, mirror) -> None:
        if mirror not in self.mirrors:
            self.mirrors.append(mirror)

    def remove_mirror(self, mirror) -> None:
        if mirror in self.mirrors:
            self.mirrors.remove(mirror)

    def _ask_everywhere(self, primary, mirrors: list, args: tuple) -> str:
        """Ask the primary UI and every mirror at once; the first answer wins and the other prompts are closed."""
        answers: "queue.Queue[tuple[object, str]]" = queue.Queue()

        def ask(who, fn):
            try:
                answers.put((who, fn(*args)))
            except Exception:  # noqa: BLE001
                answers.put((who, "no"))
        askers = [(primary, primary)] + [(m, m.ask_approval) for m in mirrors]
        for who, fn in askers:
            threading.Thread(target=ask, args=(who, fn), daemon=True).start()
        winner, verdict = answers.get()
        for who, _ in askers:
            if who is winner:
                continue
            if who is primary:
                self.dismiss_approval()
            else:
                who.cancel_approvals()
        return verdict

    def run_turn(self, user_text: str) -> None:
        self._stop.clear()
        try:
            self._turn_body(user_text)
        except Exception as exc:  # noqa: BLE001 - record incident, keep the UI alive
            import traceback
            from . import heal as heal_mod
            trail = traceback.format_exc()
            heal_mod.record_incident(self.cwd, kind="turn-crash",
                                     detail=f"{type(exc).__name__}: {exc}",
                                     traceback_text=trail,
                                     context={"user_text": user_text[:500]})
            self.on_event("incident", "turn", trail[-400:])
            raise

    def _weather_card(self, user_text: str) -> None:
        """Common asks get a graphic: a weather question shows a live forecast card AND hides
        the fresh numbers in this turn's context so the model narrates real values. Marks
        self._weather_prev_system when it did (restored in the finally by _restore_weather_note)."""
        self._weather_prev_system = None
        try:
            from .graphics import card_facts, maybe_weather
            card = maybe_weather(self, user_text)
        except Exception:      # noqa: BLE001 - graphics are a bonus, never a blocker
            card = None
        if not card:
            return
        self.on_event("graphic", card)
        self.messages.append({"role": "graphic", "graphics": card})    # UI-only; providers skip it
        self._weather_prev_system = self.system_prompt
        self.system_prompt = (self._weather_prev_system + "\n\n[weather data for this request]\n"
                              + card_facts(card)
                              + "\nUse these measured figures when you answer; they are fresher "
                                "than anything you already know.")

    def _knowledge_note(self, entry: dict, user_text: str) -> None:
        """Reference passages from the knowledge library that match this message ride along with it, for
        the topics this project uses (knowledge.auto_context: keyword search, no model call, a hard time
        budget — the message is never held up). They stay in the history like hook context does, so the
        cached prompt prefix is untouched."""
        if str(getattr(self.settings, "knowledge_auto", "auto")).lower() == "off":
            return
        try:
            from . import knowledge
            note = knowledge.auto_context(self.cwd, user_text,
                                          max_chars=int(getattr(self.settings, "knowledge_auto_chars", 1500)))
        except Exception:      # noqa: BLE001 - the library is a bonus, never a blocker
            note = ""
        if note:
            entry["content"] += "\n\n" + note
            self.save()

    def _context_note(self, entry: dict, user_text: str) -> None:
        """Local facts that save the model its opening probes: the project brief on the session's first message
        (brief.py) and, on any message, what is installed for what was asked (inventory.relevant). Both are built
        without a model call and ride in the message, so the cached prompt prefix stays untouched."""
        if str(getattr(self.settings, "auto_context", "auto")).lower() == "off":
            return
        notes = []
        try:
            if len(real_turn_starts(self.messages)) <= 1 and not self.__dict__.get("_brief_sent"):
                from . import brief
                self.__dict__["_brief_sent"] = True
                notes.append(brief.build(self.cwd, getattr(self.tool_ctx, "chain", None)))
            from . import inventory
            notes.append(inventory.relevant(user_text))
        except Exception:      # noqa: BLE001 - context is a bonus, never a blocker
            pass
        notes = [n for n in notes if n]
        if notes:
            entry["content"] += "\n\n" + "\n\n".join(notes)
            self.save()

    def _restore_weather_note(self) -> None:
        prev = getattr(self, "_weather_prev_system", None)
        if prev is not None:
            self.system_prompt = prev            # the weather note rode that one turn only
            self._weather_prev_system = None

    def clear_old_tool_results(self, keep: int = 3) -> int:
        """Replace the tool results of all but the last `keep` tool rounds with one short line
        (the /context command). Returns how many were cleared."""
        rounds = [i for i, m in enumerate(self.messages)
                  if m["role"] == "assistant" and m.get("tool_calls")]
        if len(rounds) <= keep:
            return 0
        names = {c.get("id"): c.get("name", "tool")
                 for m in self.messages for c in m.get("tool_calls") or [] if isinstance(m, dict)}
        cut = rounds[-keep]
        cleared = 0
        for i, m in enumerate(self.messages):
            if i < cut and m["role"] == "tool" and isinstance(m.get("content"), str) \
                    and not m["content"].startswith("[cleared"):
                m["content"] = f"[cleared: {names.get(m.get('tool_call_id'), m.get('name') or 'tool')}]"
                m["images"] = []
                cleared += 1
        if cleared:
            self.save()
        return cleared

    def context_breakdown(self) -> dict:
        """What occupies the context window right now: rough token estimates per layer."""
        from .llm import est_tokens
        def est(text) -> int:
            return est_tokens(text if isinstance(text, str) else json.dumps(text))
        out = {"system": est(self.request_system()), "tools": 0, "messages": {}}
        try:
            out["tools"] = sum(est(d) for d in self._tool_defs())      # the definitions actually sent
        except Exception:            # noqa: BLE001 - metering is a bonus, never a blocker
            out["tools"] = 0
        for m in self.messages:
            role = m.get("role", "?")
            n = 0
            if isinstance(m.get("content"), str):
                n += est(m["content"])
            elif m.get("tool_calls"):
                n += est(m.get("tool_calls"))
            for img in m.get("images", []):
                n += img.get("approx_tokens", 0)
            n += len(m.get("attachments", [])) * 800
            out["messages"][role] = out["messages"].get(role, 0) + n
        return out

    def _turn_body(self, user_text: str) -> None:
        from .tools import attach_images
        from . import custom_tools                 # tools hexiel wrote for itself: sync with disk
        self._reload_config_if_changed()           # another window may have updated a profile's context window
        try:
            if custom_tools.refresh(self):
                self.on_event("note", "🔄 made tools refreshed from .hexiel/tools")
        except Exception:                          # noqa: BLE001 - a half-made tool must not stop a turn
            pass
        delegate_mode = None                       # /delegate forces it, /solo opts out of the automatic check
        cloud_turn = False                         # /cloud: the strong model answers this request itself
        if user_text == "/cloud" or user_text.startswith("/cloud "):
            user_text, cloud_turn = user_text[len("/cloud"):].strip(), True
        for prefix, mode in (("/delegate", "force"), ("/solo", "skip")):
            if user_text == prefix or user_text.startswith(prefix + " "):
                user_text, delegate_mode = user_text[len(prefix):].strip(), mode
                break
        if getattr(self, "plugins", None) and not getattr(self, "internal", False) and user_text.strip():
            from .openwebui_compat import apply_inlet          # OpenWebUI Filter.inlet: runs on what the person typed
            user_text, filter_notes = apply_inlet(self.plugins, user_text)
            for note in filter_notes:
                self.on_event("note", f"⚠ {note}")
        # The model reads what was typed, real values included (a password it must pass to sudo).
        # `user_shown` is therefore the raw text; masking happens only where the person sees it, in
        # the views (tui/webui render_history) and in an exported transcript (share).
        user_shown = user_text
        self._turn_request = user_shown           # what consulting the strong model is told the user asked for
        if not self.internal and hasattr(self, "loaded_toolsets"):
            from . import toolsets                 # "make me a logo": the image tools are there before the model answers
            if loaded_now := toolsets.autoload(self, user_text):
                self.on_event("note", f"🧰 loaded tools for this request: {loaded_now}")
        consult.reset_turn(self)
        if not self.internal and any(m.get("role") == "assistant" for m in self.messages):
            consult.note_user_message(self, user_shown)        # a correction right after hexiel's last answer counts
        if cloud_turn and user_text:
            if not (consult.strong_available(self) and consult.escalate(self, "you asked for the cloud model", steps=10 ** 6)):
                self.on_event("note", "no stronger model is available — set a Planner model in /config; carrying on locally")
        if delegate_mode == "force" and not user_text:
            self.on_event("note", "usage: /delegate <request>")
            self.on_event("turn_end")
            return
        images, notes = attach_images(user_text, self.cwd)
        shown_content = user_shown
        if user_text and not self.internal and not self.parent_id:
            was = self.review_hold
            self.review_hold = review_hold_after(user_text, was)
            if self.review_hold and not was:
                self.on_event("note", "⏸ holding for your review — hexiel will make the plan and wait; "
                                      "say 'go ahead' when you approve it")
        if self.plan_mode:
            shown_content += "\n" + PLAN_MODE_NOTE
        elif self.review_hold:
            shown_content += "\n" + REVIEW_HOLD_NOTE
        entry = {"role": "user", "content": "\n".join(
            [shown_content, *notes]),
            "ts": time.time()}
        if images:
            entry["images"] = images
        from . import media as media_mod
        shown = media_mod.attachments_in(user_text, self.cwd)       # images and PDFs the person can see
        if shown:
            entry["attachments"] = [{k: a[k] for k in ("kind", "name", "path", "w", "h", "pages") if k in a} for a in shown]
        from . import instructions as instructions_mod
        topics = instructions_mod.relevant(self.cwd, user_text, self.effective_window(),
                                           self.__dict__.setdefault("_instr_sent", set()))
        if topics:
            entry["content"] += f"\n\n[project instructions relevant to this request]\n{topics}"
        if user_text.strip() and not self.internal:    # /delegate or /solo with no request skip it;
            from . import prompt as prompt_mod         # helper sessions (delegated steps, briefings)
            entry["content"] = prompt_mod.env_note(self.cwd) + "\n\n" + entry["content"]  # keep clean heads
        self.checkpoints.append([])        # file snapshots taken during this turn
        from . import checkpoints as ckpt_mod
        try:                               # durable copy on a private git ref: /undo survives a restart
            self.__dict__.pop("_ckpt_ref", None)
            self.__dict__["_ckpt_ref"] = ckpt_mod.snapshot(self.cwd, self.id)
        except Exception:                  # noqa: BLE001 - the durable copy is a bonus; memory undo continues
            pass
        from . import hooks as hooks_mod
        for out in hooks_mod.run(self.hooks, "UserPromptSubmit", self.cwd, self.id, prompt=user_text,
                                 parent_session_id=self.parent_id):
            if out.blocked:
                self.on_event("turn_end", {"error": f"blocked by a UserPromptSubmit hook: {out.stderr or out.command}"})
                return
            if out.code == 0 and out.stdout:
                entry["content"] += f"\n\n[hook context]\n{out.stdout[:4000]}"
        # The model reads the message as typed (a value it needs, like a password for sudo, stays).
        # The views mask it when they render; the stored/transmitted message is real.
        # empty assistant replies teach the model to keep answering with nothing
        self.messages = [m for m in self.messages if not _is_empty_reply(m)]
        self.messages.append(entry)
        self.save()
        self.on_event("turn_start")          # views that join mid-turn (a reconnecting browser) catch up from here
        self.apply_cloud_check()             # a model on a dead cloud account: start on the next usable one
        from . import router as router_mod
        mc, handled = router_mod.route_turn(self, entry["content"], delegate_mode, cloud_turn)
        if handled:
            return
        self._weather_card(user_text)
        self._knowledge_note(entry, user_text)
        self._context_note(entry, user_text)
        prev_mc = self.model_config      # an overflow model for this one request only (router.py)
        self.__dict__["_turn_boot_model"] = prev_mc.name
        self.__dict__.pop("_idle_token", None)   # any pending idle compaction is no longer wanted
        self._model_activity_at = time.time()
        self.set_model_config(mc)
        turn = {"tools": 0, "used_todo": False, "item": None, "ok": False, "nudges": 0}
        self.__dict__.pop("_fallback_tried", None)  # a new turn starts at the first link again
        self._provider_override = None   # a fallback switch already changed model_config
        try:
            provider = llm.make_provider(self.model_config, self.settings)
            tool_defs = self._tool_defs()
            while True:
                if self._stop.is_set():
                    self.on_event("turn_end", aborted=True)
                    return
                self._deliver_pending()
                from . import tools as tools_mod
                for task_note in tools_mod.drain_finished():
                    self.messages.append({"role": "user", "content": f"[system] {task_note}"})
                    self.on_event("note", task_note)
                try:
                    consult.maybe_help(self)               # struggling? advice, or the strong model takes over for a while
                except Exception:  # noqa: BLE001 - help is a bonus, never a reason to stop
                    pass
                if self.compaction_needed() and not self.compacting:
                    self._compact_or_fit(self._provider_override or provider)
                elif not self.compacting:
                    self._maybe_precompute(self._provider_override or provider)
                self._supersede_reads()
                from . import masking
                masking.stub_args_in_place(          # old write/edit bodies are on disk: stop re-sending them
                    self.messages, keep=getattr(self.settings, "mask_keep", masking.KEEP),
                    scripts=getattr(self.settings, "mask_old_results", "off") == "on")
                if getattr(self.settings, "mask_old_results", "off") == "on":
                    if n := masking.mask_in_place(self.messages, keep=getattr(self.settings, "mask_keep", masking.KEEP)):
                        self.on_event("note", f"trimmed {n} old tool result(s) from the context (mask_old_results)")
                tool_defs = self._tool_defs()        # load_tools may have added a group
                if self.max_steps and turn["tools"] >= self.max_steps:
                    if turn["tools"] >= self.max_steps + STEP_GRACE:
                        self.on_event("turn_end", {"error": f"stopped after {turn['tools']} tool calls (step budget)",
                                                   "kind": "step_budget"})
                        return
                    if not turn.get("budget_said"):
                        turn["budget_said"] = True
                        self.messages.append({"role": "user", "content": STEP_BUDGET_NOTE})
                    if self.model_config.provider != "anthropic":   # Anthropic needs tools defined once used
                        tool_defs = []                # a subagent out of steps answers with what it has
                self.on_event("request", self.tokens_now())
                assistant = self._stream_assistant(provider, tool_defs)
                if _is_empty_reply(assistant) and not getattr(self, "_provider_error", None) \
                        and not self._stop.is_set():
                    # some local models occasionally end their reply immediately (one
                    # end-of-turn token); nudge once instead of storing an empty reply
                    self.on_event("empty_retry")
                    self.messages.append({"role": "user", "content": EMPTY_NUDGE})
                    try:
                        assistant = self._stream_assistant(provider, tool_defs)
                    finally:
                        self.messages.pop()
                if _is_empty_reply(assistant):
                    had_error = bool(getattr(self, "_provider_error", None))
                    recoverable = self.__dict__.pop("_error_recoverable", False) or not had_error
                    error = getattr(self, "_provider_error", None) or (
                        "the model returned an empty reply twice — try rephrasing, /compact, "
                        "or /model to switch models")
                    self._provider_error = None
                    if had_error and llm.is_malformed_tool_call(error) and not self._stop.is_set() \
                            and turn.get("malformed", 0) < MALFORMED_CALL_RETRIES:
                        # the model's own tool call was unparseable (provider 500): no failover or wait helps,
                        # so tell it and let it try again — at most a few times per turn
                        turn["malformed"] = turn.get("malformed", 0) + 1
                        self.on_event("note", f"…the model wrote a malformed tool call — asking it to retry "
                                              f"({turn['malformed']}/{MALFORMED_CALL_RETRIES})")
                        self.messages.append({"role": "user", "content": MALFORMED_CALL_NUDGE})
                        continue
                    if recoverable and self._recover_unattended(turn, error, backoff=had_error):
                        continue                  # failed over / backed off: keep the turn going
                    kind = self.__dict__.pop("_error_kind", None)
                    if not self._stop.is_set():
                        self.on_event("turn_end", {"error": error, **({"kind": kind} if kind else {})})
                    else:
                        self.on_event("turn_end", aborted=True)
                    return
                assistant.setdefault("ts", time.time())
                leaked_unread = False
                if not assistant.get("tool_calls"):
                    text = assistant.get("content") or ""
                    rescued = _dsml_tool_calls(text, self.tools) or \
                        ([r] if (r := _text_tool_call(text, self.tools)) else [])
                    if leaks.has_leak(text):          # keep the prose, never the leaked markup, in history
                        assistant["content"] = leaks.strip_leaks(text)
                        leaked_unread = not rescued   # a call the model wrote as text that could not be read
                    if rescued:
                        assistant["tool_calls"] = [{"id": f"call_text_{uuid.uuid4().hex[:8]}",
                                                    "name": name, "arguments": args} for name, args in rescued]
                        self.on_event("note", f"🔧 the model wrote its {rescued[0][0]} call"
                                              f"{'s' if len(rescued) > 1 else ''} into the reply "
                                              "text — running it anyway")
                self.messages.append(assistant)
                self.save()
                calls = assistant.get("tool_calls") or []
                if not calls and leaked_unread and turn.get("leaks", 0) < MALFORMED_CALL_RETRIES \
                        and not self._stop.is_set():
                    turn["leaks"] = turn.get("leaks", 0) + 1
                    self.on_event("note", f"…the model wrote a tool call as text that could not be read — asking it "
                                          f"to retry ({turn['leaks']}/{MALFORMED_CALL_RETRIES})")
                    self.messages.append({"role": "user", "content": MALFORMED_CALL_NUDGE})
                    continue
                if not calls:
                    truncated = assistant.pop("_truncated", False)   # cut off at max_output_tokens (llm.py)
                    if truncated:
                        if turn["nudges"] < TRUNCATION_NUDGES:
                            turn["nudges"] += 1
                            self.on_event("note", f"…output hit the model's token cap — asking it to continue "
                                                  f"({turn['nudges']}/{TRUNCATION_NUDGES})")
                            self.messages.append({"role": "user", "content": TRUNCATION_NUDGE})
                            continue
                        self.on_event("note", "the model's output was cut at its max_output_tokens limit again "
                                              "— the reply may be incomplete; ask for the rest or chunk smaller")
                    if self.has_pending():        # the user spoke while this reply was being written: answer them too
                        continue
                    steps = self._open_todo_steps(turn)
                    if steps and not self.review_hold and not _needs_user(assistant.get("content") or ""):   # a multi-step job must not stall after one step to wait for a "go ahead"
                        turn["idle"] = turn.get("idle", 0) + 1
                        if turn["idle"] <= KEEP_GOING_MAX_IDLE:
                            self.on_event("note", "…open todo steps remain — carrying on "
                                                  f"({turn['idle']}/{KEEP_GOING_MAX_IDLE})")
                            self.messages.append({"role": "user", "content": KEEP_GOING_NUDGE.format(steps=steps)})
                            continue
                    said = (assistant.get("content") or "").strip()
                    if _announces_action(said) and turn.get("stalls", 0) < STALL_MAX and not self.review_hold \
                            and not self._stop.is_set():
                        turn["stalls"] = turn.get("stalls", 0) + 1
                        self.on_event("note", "…the model announced an action without calling a tool — "
                                              f"asking it to make the call ({turn['stalls']}/{STALL_MAX})")
                        self.messages.append({"role": "user", "content": STALL_NUDGE.format(
                            said=re.split(r"\n\s*\n", said)[-1].strip()[:80])})
                        continue
                    turn["ok"] = True
                    self.on_event("turn_end")
                    return
                if len(calls) > 1 and self._parallel_safe(calls):
                    for c in calls:                       # the UI stays single-threaded: announce, run, land
                        self.on_event("tool_call", c)
                    results = self._run_parallel(calls)   # a failing call carries its own error result
                    for call in calls:
                        entry = results.get(call["id"])
                        if entry is not None:
                            self.messages.append(entry)
                            if entry.get("outputs"):
                                self.on_event("outputs", call, entry["outputs"])
                            self.on_event("tool_result", call, entry["content"], entry.get("is_error", False))
                        self._auto_todo_step(user_text, call, assistant, turn)
                else:
                    for idx, call in enumerate(calls):
                        if self._stop.is_set():
                            self._append_tool_results(calls[idx:])
                            self.on_event("turn_end", aborted=True)
                            return
                        self.__dict__["_tool_batch"] = max(1, len(calls) - idx)
                        self._execute_tool(call)
                        self._auto_todo_step(user_text, call, assistant, turn)
                turn["idle"] = 0                          # it acted: the keep-going allowance starts over
                runaway = consult.hard_stop(self)         # Cline's mistake/loop budget as a hard stop
                if runaway and not self._stop.is_set():
                    self.on_event("note", f"🛑 {runaway}")
                    self.on_event("turn_end", {"error": runaway, "kind": "loop_guard"})
                    return
        finally:
            self._restore_weather_note()
            if self.model_config is not prev_mc and self._provider_override is None:
                self.set_model_config(prev_mc)      # the overflow model ran this request only
            consult.end_burst(self, "request finished")      # always hand the next request back to the cheap model
            self._auto_todo_finish(turn)
            if turn["ok"]:
                self._auto_commit(user_text)
            from . import hooks as hooks_mod
            hooks_mod.run(self.hooks, "Stop", self.cwd, self.id, parent_session_id=self.parent_id)
            self.save()
            self._schedule_idle_compact()

    def _auto_commit(self, user_text: str) -> None:
        """Opt-in (settings.auto_commit): commit exactly the files hexiel changed
        this turn — never anything else in the working tree."""
        if not getattr(self.settings, "auto_commit", False) or not self.checkpoints:
            return
        import subprocess
        files = [str(p) for p, _ in self.checkpoints[-1]]
        if not files:
            return
        title = " ".join(user_text.split())[:60] or "changes"
        try:
            subprocess.run(["git", "-C", self.cwd, "add", "--", *files], capture_output=True, timeout=30)
            done = subprocess.run(["git", "-C", self.cwd, "commit", "-q", "-m", f"hexiel: {title}",
                                   "-m", "\n".join(f"- {Path(f).name}" for f in files), "--", *files],
                                  capture_output=True, text=True, timeout=30)
            if done.returncode == 0:
                self.on_event("auto_commit", len(files), title)
        except (OSError, subprocess.SubprocessError):
            pass

    # ---------------------------------------------------------------- automatic todo upkeep

    def _auto_todo_step(self, user_text: str, call: dict, assistant: dict, turn: dict) -> None:
        """Track multi-step requests and keep the checkpoint fresh — in Python,
        so it costs no tokens. Skipped when the model manages todo itself."""
        turn["tools"] += 1
        if self.parent_id:
            return          # a subagent never touches the chat's todo checkpoint
        if call.get("name") == "todo":
            turn["used_todo"] = True
            self.__dict__["_todo_used"] = True
        if turn["used_todo"]:
            return
        try:
            if turn["item"] is None and turn["tools"] >= todo_mod.AUTO_MIN_TOOLS:
                turn["item"] = todo_mod.auto_track(self.cwd, user_text)
            if turn["item"] is None:
                return      # a quick question must not overwrite an ongoing task's checkpoint
            said = " ".join((assistant.get("content") or "").split())[:90]
            args = call.get("arguments") or {}
            first = next((str(v) for v in args.values() if v), "")[:60]
            # the call itself makes the note English; the model's words are words, never a cut-off
            todo_mod.auto_checkpoint(self.cwd, f"{call.get('name')}({first})", said)
        except Exception:  # noqa: BLE001 - bookkeeping must never break a turn
            pass

    def _open_todo_steps(self, turn: dict) -> str:
        """The unfinished steps of the todo list THIS session wrote (via the todo tool), as one short string; ''
        when there are none, the list is not ours (a stale file from an earlier session) or keep_going is off."""
        if not getattr(self.settings, "keep_going", True) or not self.__dict__.get("_todo_used"):
            return ""
        try:
            _, _, items = todo_mod.read_todos(self.cwd)
        except Exception:  # noqa: BLE001
            return ""
        open_items = [i.text for i in items if i.state != "x"]
        if not open_items:
            return ""
        more = f" (+{len(open_items) - 3} more)" if len(open_items) > 3 else ""
        return "; ".join(t[:70] for t in open_items[:3]) + more

    def _auto_todo_finish(self, turn: dict) -> None:
        if not turn.get("item"):
            return
        last = next((m.get("content", "") for m in reversed(self.messages)
                     if m.get("role") == "assistant" and m.get("content")), "")
        try:
            todo_mod.auto_finish(self.cwd, turn["item"], turn["ok"], last,
                                 outcome="done" if turn["ok"] else "interrupted")
        except Exception:  # noqa: BLE001
            pass

    def _stream_assistant(self, provider, tool_defs) -> dict:
        """Stream one assistant response, waiting out rate limits (auto-resume)
        and switching to the fallback profile when a limit won't reset soon."""
        attempt = 0
        timeouts = 0
        overflow_attempts = 0
        shrink_steps = (0.85, 0.7, 0.5, 0.35)
        while True:
            stop = self._budget_stop()
            if stop:
                from . import availability
                availability.mark(self.model_config, "budget", stop, self.settings)
                if self._switch_to_fallback(stop):
                    self._fit_after_model_switch(provider)
                    continue
                self._provider_error = stop
                self.__dict__["_error_kind"] = "budget"       # the 💸 note already said why: views don't repeat it
                return {"role": "assistant", "content": ""}
            try:
                from . import vision
                vision.describe_history(self)          # a text-only model gets images as text, never silently dropped
            except Exception:  # noqa: BLE001 - describing is a bonus, never a blocker
                pass
            try:
                return self._stream_once(self._provider_override or provider, tool_defs)
            except llm.RateLimitError as exc:
                chain_ready = bool(self.model_config.fallbacks) or bool(self.settings.fallback_profile)
                if isinstance(exc, llm.TransientError):
                    # not a rate limit: the server is down, unreachable or hung. A request that timed out
                    # already waited request_timeout seconds, so don't repeat that more than once.
                    timeouts += exc.timed_out
                    if chain_ready and (timeouts >= MAX_TIMEOUT_RETRIES or (not exc.timed_out and attempt >= 3)):
                        # genuinely unreachable (two full-timeout waits, or a run of failed
                        # connections in a row): fail over instead of failing the turn
                        cool_down(self.model_config.name, None)       # ...and don't re-probe it every turn
                        if self._switch_to_fallback(str(exc)):
                            attempt, timeouts = 0, 0
                            self._fit_after_model_switch(provider)
                            continue
                    if timeouts >= MAX_TIMEOUT_RETRIES:
                        self._provider_error = (f"{exc} — the model server accepted the request but never answered "
                                                f"(it may be hung or overloaded). Check it, then send your message again.")
                        return {"role": "assistant", "content": ""}
                    wait = self._limit_wait(exc, attempt)
                    if wait is None:
                        if chain_ready and self._switch_to_fallback(str(exc)):
                            attempt, timeouts = 0, 0
                            self._fit_after_model_switch(provider)
                            continue
                        self._provider_error = explain_mod.explain(str(exc), self.model_config)
                        return {"role": "assistant", "content": ""}
                    self.on_event("model_unreachable", wait, explain_mod.explain(str(exc), self.model_config)[:200], attempt + 1, self._retry_at(wait))
                    if not self._sleep_interruptibly(wait):
                        return {"role": "assistant", "content": ""}
                    attempt += 1
                    continue
                wait = self._limit_wait(exc, attempt)
                if wait is None:
                    cool_down(self.model_config.name, exc.retry_after)
                    from . import availability
                    availability.note_failure(self.model_config, exc, self.settings)   # every chain skips the account
                    if self._switch_to_fallback(str(exc)):
                        attempt = 0
                        self._fit_after_model_switch(provider)
                        continue
                    self._provider_error = explain_mod.explain(str(exc), self.model_config) + (
                        "" if self.settings.auto_resume else " (auto-resume is off)")
                    return {"role": "assistant", "content": ""}
                self.on_event("rate_limited", wait, str(exc)[:200], attempt + 1, self._retry_at(wait))
                if not self._sleep_interruptibly(wait):
                    return {"role": "assistant", "content": ""}
                self.on_event("resumed")
                attempt += 1
            except llm.ProviderError as exc:
                # a context-window rejection must not fail the turn: compact/trim and retry with a
                # progressively smaller target (OpenCode's SHRINK_STEPS idea), never resending the
                # exact rejected prompt unchanged.
                if overflow_attempts >= len(shrink_steps) or not llm.is_context_overflow(str(exc)):
                    from . import availability
                    if availability.note_failure(self.model_config, exc, self.settings) is not None:
                        # a rejected key or an empty account: the next model in the chain, not a dead turn
                        cool_down(self.model_config.name, None)
                        if self._switch_to_fallback(explain_mod.explain(str(exc), self.model_config)):
                            attempt, timeouts = 0, 0
                            self._fit_after_model_switch(provider)
                            continue
                    self._provider_error = explain_mod.explain(str(exc), self.model_config)
                    return {"role": "assistant", "content": ""}
                rejected = max(self.estimate_tokens(), self.tokens_now())
                step = shrink_steps[overflow_attempts]
                overflow_attempts += 1
                target = max(1, int(rejected * step))
                self.on_event("note", "✂ the request exceeds the model's context window — "
                                      f"compacting to {int(step * 100)}% and retrying "
                                      f"({overflow_attempts}/{len(shrink_steps)})")
                if overflow_attempts == 1:
                    try:
                        self.compact(self._provider_override or provider)
                    except Exception:                    # noqa: BLE001 - deterministic trim is the floor
                        pass
                if self.compaction_needed() or self.estimate_tokens() >= rejected:
                    self._mech_trim_overflow(target)
                if self.estimate_tokens() >= rejected:
                    self._force_fit(max(1, int(self.prompt_window() * 0.5)))
                continue

    def _interruptible(self, stream, provider):
        """Yield from a provider stream while staying responsive to stop(): the request runs in a worker
        thread, so Ctrl+C works even while the model server is silent (reading a long prompt can take
        minutes). On stop the connection is cut, which also makes the server abandon the request."""
        items: queue.Queue = queue.Queue()
        done = object()
        cancelled = threading.Event()

        def pump():
            try:
                for item in stream:
                    if cancelled.is_set():
                        break
                    items.put(item)
            except BaseException as exc:  # noqa: BLE001 - re-raised in the consuming thread
                if not cancelled.is_set():
                    items.put(exc)
            finally:
                try:
                    getattr(stream, "close", lambda: None)()
                finally:
                    items.put(done)

        threading.Thread(target=pump, daemon=True, name="hexiel-stream").start()
        try:
            while True:
                try:
                    item = items.get(timeout=0.2)
                except queue.Empty:
                    if self._stop.is_set():
                        return
                    continue
                if item is done:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            if self._stop.is_set():
                cancelled.set()
                abort = getattr(provider, "abort", None)
                if abort:
                    abort()

    def _sleep_interruptibly(self, seconds: float) -> bool:
        """Sleep, waking early if the turn is stopped. False when it was stopped."""
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self._stop.is_set():
                return False
            time.sleep(min(1.0, deadline - time.time()))
        return True

    def _limit_wait(self, exc: "llm.RateLimitError", attempt: int) -> float | None:
        """Seconds to wait before retrying, or None to stop waiting."""
        if not self.settings.auto_resume or exc.long_term and exc.retry_after is None:
            return None
        if self.__dict__.get("_oneshot") and isinstance(exc, llm.TransientError):
            return None                                   # `hexiel -p` with no reachable server: say so, don't wait it out
        if exc.retry_after is not None:
            # the server's reset time wins, but never tighter than a 60-120 s floor: a tiny retry-after
            # would otherwise hammer the struggling server (a floor keeps the requests respectable)
            wait = max(float(exc.retry_after), min(60 * (2 ** attempt if attempt else 1), 120))
        else:
            wait = min(30 * 2 ** attempt, 900)
        wait += 2                                         # land just after the reset
        if wait > self.settings.auto_resume_max_wait or attempt >= 12:
            return None
        return wait

    @staticmethod
    def _retry_at(wait: float) -> str:
        """Local clock time of the retry, for 'resuming at 12:41:05' notes."""
        return (datetime.datetime.now() + datetime.timedelta(seconds=wait)).strftime("%H:%M:%S")

    def _recover_unattended(self, turn: dict, error: str, backoff: bool = True) -> bool:
        """A dropped connection, empty or degenerate reply used to end the turn and wait for the user to
        type again — a stall whenever nobody is watching. With auto_resume on, move to the next model in
        the fallback chain (or back off and retry the same one) up to MAX_UNATTENDED_RECOVERIES times."""
        if self._stop.is_set() or not self.settings.auto_resume:
            return False
        if turn.get("recoveries", 0) >= MAX_UNATTENDED_RECOVERIES:
            return False
        turn["recoveries"] = turn.get("recoveries", 0) + 1
        self.on_event("note", f"…{error[:120]} — recovering automatically "
                              f"({turn['recoveries']}/{MAX_UNATTENDED_RECOVERIES})")
        if self._switch_to_fallback(error):
            return True
        if not backoff:                      # a bare empty reply: only a different model can help, never a wait
            return False
        if llm._LONG_TERM.search(error):     # a spent quota won't come back by retrying the same model
            return False
        wait = min(30 * 2 ** (turn["recoveries"] - 1), 240)    # chain exhausted: back off, retry the same model
        self.__dict__.pop("_fallback_tried", None)              # let the chain be walked again next time
        self.on_event("model_unreachable", wait, error[:200], turn["recoveries"], self._retry_at(wait))
        return self._sleep_interruptibly(wait)

    def _budget_stop(self) -> str:
        """The budget hard stop (spend.over_budget) for the bill the current model is paid from — said once
        per cycle in the chat, then the fallback chain takes over or the turn ends with the reason."""
        from . import spend
        try:
            account = spend.account_for(self.model_config)
            reason = spend.over_budget(self.settings, account) if account else ""
        except Exception:  # noqa: BLE001 - a broken meter must never block a request
            return ""
        if reason and self.__dict__.get("_budget_said") != reason:
            self.__dict__["_budget_said"] = reason
            self.on_event("note", f"💸 {reason}")
        return reason

    def apply_cloud_check(self) -> None:
        """Run before each turn. The first time, wait for the session-start account check (availability.start)
        and say which cloud accounts are being skipped. Every time: when the session's model sits on an
        account known to be unusable, move to the next usable model of its fallback chain now — no request
        is wasted on it — and say until when; router.overflow_or_main switches back once the cooldown ends."""
        from . import availability
        pending = self.__dict__.pop("_cloud_check", None)
        if pending is not None:
            thread, box = pending
            thread.join(availability.PROBE_TIMEOUT + 6)
            said = self.__dict__.setdefault("_cloud_said", set())
            for key, entry in box.get("found") or []:
                if key not in said:
                    said.add(key)
                    self.on_event("note", f"☁ {availability.describe(entry, key)}")
        if self.internal:
            return
        hit = availability.unusable(self.model_config)
        if hit is None:
            return
        original = self.model_config.name
        self.__dict__["_turn_boot_model"] = original     # it is the session's own model: return to it later
        self.__dict__.pop("_fallback_tried", None)
        minutes = int(availability.cooldown_seconds(self.settings) // 60)
        why = availability.KIND_TEXT.get(hit.get("kind"), "unusable")
        if self._switch_to_fallback(f"{why} (known — not retried until {availability.until_text(hit)})"):
            self.on_event("note", f"☁ {original}: {why} — using {self.model_config.name} until "
                                  f"{availability.until_text(hit)}, then {original} is tried again "
                                  f"(cloud_cooldown_minutes = {minutes}; /accounts recheck to try now)")
            self.save()
        self.__dict__.pop("_fallback_tried", None)

    def _switch_to_fallback(self, reason: str) -> bool:
        """Switch to the next profile left in this model's fallback chain ([models.*] `fallbacks`;
        with none set, the old fallback_profile). The tried names pile up for this turn, so a chain
        is walked in order and a failing round never sends the turn back and forth forever. When
        the failing model is the session's own (not a per-turn overflow model), it is remembered as
        the failing primary, so the session returns to it once its cooldown has run out."""
        from .config import load_config
        boot = self.__dict__.get("_turn_boot_model", self.model_config.name)
        failing = self.model_config.name
        chain = list(self.model_config.fallbacks) or (
            [self.settings.fallback_profile] if self.settings.fallback_profile else [])
        tried = self.__dict__.setdefault("_fallback_tried", {self.model_config.name})
        tried.add(self.model_config.name)
        from . import availability
        for name in chain:
            if name in tried or cooling_down(name):   # a usage limit was just hit: skip until it resets
                continue
            try:
                fallback = load_config().model(name)
            except (KeyError, SystemExit):
                continue
            hit = availability.unusable(fallback)
            if hit is not None:                       # same dead account (e.g. kimi after glm-flash): skip without a request
                tried.add(name)
                self.on_event("note", f"↪ fallback {name} is skipped ({availability.describe(hit, availability.key_for(fallback))})")
                continue
            try:
                provider = llm.make_provider(fallback, self.settings)
            except SystemExit as exc:                 # a missing API key must skip this rung, never end the session
                tried.add(name)
                self.on_event("note", f"↪ fallback {name} is unusable ({str(exc).strip()[:100] or 'no API key'}) — trying the next one")
                continue
            self.on_event("fallback", self.model_config.name, name, reason[:200])
            if failing == boot:                       # only an actual switch makes it the failed primary
                self.__dict__.setdefault("_failed_over_from", failing)
            self.set_model_config(fallback)
            self._provider_override = provider
            return True
        return False

    def _fit_after_model_switch(self, provider=None) -> None:
        """A smaller model may have a much smaller context window: compact/trim before the retry."""
        if self.compacting or not self.compaction_needed():
            return
        prov = self._provider_override or provider
        if prov is None:
            try:
                prov = llm.make_provider(self.model_config, self.settings)
            except Exception:  # noqa: BLE001
                prov = None
        self._compact_or_fit(prov)

    def _tool_defs(self) -> list:
        from . import digest
        absent = self._absent_tools()
        return digest.add_full_param([{"name": t.name, "description": t.description, "parameters": t.parameters}
                                      for t in self.offered_tools() if t.name not in absent], self.settings)

    def offered_tools(self) -> list:
        """The tools the model is offered: all of them, or the lead's small set in orchestrate mode."""
        from . import orchestrate
        return orchestrate.lead_tools(self, self.tools) if orchestrate.is_on(self) else self.tools

    def request_system(self) -> str:
        """The system prompt as sent: orchestrate mode adds the lead's rules (switchable mid-chat with /mode)."""
        from . import orchestrate
        return orchestrate.system_prompt(self, self.system_prompt)

    def _absent_tools(self) -> set:
        """Tools whose program isn't on this machine: their definitions are not sent (fewer tokens, and the model
        never reaches for something that can only fail). The `have` tool still says how to install them."""
        absent = set()
        try:
            from .tools import _pwsh_argv
            if not _pwsh_argv():
                absent.add("powershell")
            chain = getattr(self._tool_ctx, "chain", None)
            if chain is not None and getattr(chain, "tools", None) and chain.container is None:
                absent.add("container")
        except Exception:  # noqa: BLE001
            pass
        from . import phone
        if not phone.connected(self):              # offered only while the hexiel phone app is on this chat
            absent.add("phone")
        return absent

    def _stream_once(self, provider, tool_defs) -> dict:
        """Stream one assistant response; returns the finalized message dict."""
        final = None
        reasoning: list[str] = []
        streamed: list[str] = []
        leak = leaks.LeakFilter()        # a tool call written as text never reaches a screen (see leaks.py)
        if repair_tool_pairs(self.messages):     # e.g. a chat saved mid-command, then resumed
            self.save()
        sent = len(self.messages)       # the prompt covers exactly these messages
        request_sig = self._request_signature()
        from . import modelbusy
        slot = modelbusy.enter(self.model_config, lambda t: self.on_event("note", t),
                                self.parent_id or self.id)
        try:
            stream = provider.stream(self.messages, self.request_system(), tool_defs,
                                     model=self.model_config.model,
                                     max_output_tokens=self.request_max_output_tokens(),
                                     extra_body=self.model_config.extra_body,
                                     timeout=self.settings.request_timeout,
                                     echo_reasoning=self.model_config.echo_reasoning,
                                     max_tokens_param=self.model_config.max_tokens_param,
                                     keep_alive=self.model_config.keep_alive,
                                     num_ctx=self.model_config.num_ctx,
                                     conversation_id=self.id)
            for event, *payload in self._interruptible(stream, provider):
                if self._stop.is_set():
                    break
                if event == "text":
                    shown = leak.feed(payload[0])
                    if shown:
                        self.on_event("text", shown)
                    streamed.append(payload[0])
                    if len(streamed) % 20 == 0 and _degenerate("".join(streamed)[-600:]):
                        self._provider_error = DEGENERATE_HELP
                        self._error_recoverable = True
                        return {"role": "assistant", "content": ""}
                elif event == "thinking":
                    self.on_event("thinking", payload[0])
                    if self.model_config.echo_reasoning:
                        reasoning.append(payload[0])
                elif event == "assistant":
                    final = payload[0]
                    if _degenerate_calls(final.get("tool_calls") or []):
                        # a looping tool-call batch: drop it here, before a single call runs
                        self._provider_error = DEGENERATE_CALLS_HELP
                        self._error_recoverable = True
                        return {"role": "assistant", "content": ""}
                elif event == "done":
                    usage = payload[0]
                    if usage:
                        # OpenAI-style providers report the cached share in prompt_tokens_details
                        detail = usage.get("prompt_tokens_details") or {}
                        if detail.get("cached_tokens"):
                            usage["cached_tokens"] = detail["cached_tokens"]
                        self.last_usage = usage
                        self._usage_msgs = sent
                        self._usage_model = self._model_key(self.model_config)
                        self._usage_sig = request_sig
                        self.record_usage(self.model_config.model, usage)
                        t = self.usage_totals
                        t["requests"] += 1
                        t["prompt_tokens"] += usage.get("prompt_tokens", 0)
                        t["cached_tokens"] += usage.get("cached_tokens", 0)
                        t["completion_tokens"] += usage.get("completion_tokens", 0)
                        self.total_completion_tokens += usage.get("completion_tokens", 0)
                        self.on_event("usage", usage)
        except llm.RateLimitError:
            if final is None and not reasoning:
                raise                      # nothing streamed yet: safe to wait and retry
            self._provider_error = "rate limited mid-response"
        except httpx.TransportError as exc:
            # a timeout or dropped connection is not a bug in hexiel: retry when nothing
            # has streamed yet, otherwise end the turn with a clear message
            if final is None and not reasoning and not streamed:
                timed_out = isinstance(exc, httpx.TimeoutException)
                raise llm.TransientError(
                    f"the model server didn't answer within {self.settings.request_timeout}s" if timed_out
                    else f"the connection to the model server failed ({type(exc).__name__}) — retrying",
                    timed_out=timed_out) from exc
            self._provider_error = (f"the connection to the model server dropped mid-reply "
                                    f"({type(exc).__name__}) — send your message again to retry")
            self._error_recoverable = True
        except llm.ProviderError as exc:
            self._provider_error = explain_mod.explain(str(exc), self.model_config)
            if llm.is_malformed_tool_call(str(exc)):
                self._error_recoverable = True       # a different model may write the call properly
        finally:
            tail = leak.flush()
            if tail:
                self.on_event("text", tail)
            slot.release()
        final = final if final is not None else {"role": "assistant", "content": ""}
        if reasoning:
            final["reasoning"] = "".join(reasoning)
        return final

    # ---------------------------------------------------------------- tool execution

    @staticmethod
    def _tool_message(call: dict, text: str, is_error: bool = False, images=None) -> dict:
        entry = {"role": "tool", "tool_call_id": call["id"], "content": text}
        if is_error:
            entry["is_error"] = True
        if images:
            entry["images"] = images
        return entry

    def _file_text(self, path) -> str | None:
        """Current text of a file the model names, for the redaction write guard."""
        if not isinstance(path, str) or not path:
            return None
        from .tools import _resolve_path
        target = _resolve_path(path, self.tool_ctx)
        if not target.is_file():
            return None
        return target.read_text(encoding="utf-8", errors="replace")

    def _screen(self, call: dict) -> tuple:
        """The checks before any work on one call: (tool, rule, needs_ask, guarded, refusal).
        A refusal is (text, is_error): the call is answered without running anything."""
        from . import permissions
        tool = next((t for t in self.tools if t.name == call["name"]), None)
        if tool is None:
            return None, None, False, False, (f"error: unknown tool '{call['name']}'", True)
        args = call["arguments"]
        missing = [k for k in (tool.parameters or {}).get("required", [])
                   if not isinstance(args, dict) or args.get(k) is None]
        if missing:
            # the model's mistake, not hexiel's: tell it what to send instead of crashing and filing an error report
            return None, None, False, False, (
                f"error: {tool.name} needs {' and '.join(repr(k) for k in missing)} — "
                f"call {tool.name} again with {'it' if len(missing) == 1 else 'them'} filled in", True)
        if getattr(self.settings, "redact_secrets", "full") != "off":
            from . import redact as redact_mod
            refusal = redact_mod.placeholder_refusal(tool.name, args, lambda: self._file_text(args.get("path")))
            if refusal:
                self.on_event("note", "⚠ refused a write containing a <redacted> placeholder (it would corrupt the file)")
                return None, None, False, False, (refusal, True)
        rule = permissions.decide(self.rules, tool.name, args, self.cwd)
        if rule == "deny":
            return None, None, False, False, (
                f"Blocked by a permission rule: {call['name']} is denied for this "
                "target. Do not retry it; find another approach or ask the user.", True)
        if self.plan_mode and not tool.readonly and tool.name not in PLAN_MODE_ALLOWED:
            return None, None, False, False, (
                "Plan mode is on: no changes are made. Describe the change you "
                "would make instead; the user will turn plan mode off to apply it.", True)
        if self.review_hold and not tool.readonly and tool.name not in PLAN_MODE_ALLOWED:
            return None, None, False, False, (REVIEW_HOLD_BLOCK, True)
        skips_approval = getattr(tool, "always_ok", False) or rule == "allow"
        needs_ask = rule == "ask" or (not tool.readonly and not skips_approval and not self.auto_approve)
        guarded = False
        if (not needs_ask and self.auto_approve and self.guard_commits and rule != "allow"
                and not tool.readonly and not getattr(tool, "always_ok", False)):
            what = permissions.commit_action(tool.name, args)
            if what:
                guarded = needs_ask = True
                self.on_event("note", f"🔒 this would run {what} — asking first "
                                      "(auto-approve is set to everything except commits)")
        spends = _spends(tool, args, getattr(self, "_tool_ctx", None))
        if spends:
            # paid cloud work (AI video generation) and destructive/expensive environment creation
            # (henv create/destroy) ask every time, in auto mode and past allow rules too;
            # guarded, so an "always" answer is not turned into a rule
            guarded = needs_ask = True
            self.on_event("note", f"⚠️ {spends} — asking first")
        return tool, rule, needs_ask, guarded, None

    def _parallel_safe(self, calls: list[dict]) -> bool:
        """True when the whole batch may run concurrently: read-only tools plus checks-only answers,
        with no approval gate anywhere in it (the main thread stays the only place a UI approval fires)."""
        from . import permissions
        for call in calls:
            tool = next((t for t in self.tools if t.name == call["name"]), None)
            if tool is None:
                continue                       # answered by the checks alone
            args = call["arguments"]
            if not isinstance(args, dict):
                return False
            if [k for k in (tool.parameters or {}).get("required", []) if args.get(k) is None]:
                continue                       # answered by the checks alone
            rule = permissions.decide(self.rules, tool.name, args, self.cwd)
            if rule == "ask" or _spends(tool, args, getattr(self, "_tool_ctx", None)):
                return False                   # this one needs the main thread
            if tool.readonly:
                continue
            if (self.plan_mode or self.review_hold) and tool.name not in PLAN_MODE_ALLOWED:
                continue                       # plan-mode / review-hold refusal: a message, no work, no approval
            if getattr(tool, "always_ok", False) or rule == "allow":
                if not (self.auto_approve and self.guard_commits
                        and permissions.commit_action(tool.name, args)):
                    continue                   # runs without asking
            return False
        return True

    def _run_tool(self, call: dict, tool, batch: int = 1) -> tuple[dict, float]:
        """Hooks, cache, snapshot, run, digest — for one screened call. Returns (message, elapsed);
        elapsed 0.0 marks a cache hit. History is written by the caller, so the parallel path can
        land results in call order."""
        from . import hooks as hooks_mod
        for out in hooks_mod.run(self.hooks, "PreToolUse", self.cwd, self.id,
                                 tool=tool.name, tool_input=call["arguments"],
                                 parent_session_id=self.parent_id):
            if out.blocked:
                reason = out.stderr or f"blocked by hook: {out.command}"
                return self._tool_message(call, f"A PreToolUse hook blocked this call: {reason}", True), 0.0
        cache_key = stamp = prior = None
        if tool.name in CACHEABLE_TOOLS:
            from .tools import cache_stamp
            cache_key = (tool.name, json.dumps(call["arguments"], sort_keys=True))
            stamp = cache_stamp(tool.name, call["arguments"], self.tool_ctx)
            prior = self.tool_ctx.result_cache.get(cache_key)
            if prior is not None and prior[0] == stamp and self._still_in_history(prior[2]):
                cached = ("(unchanged since the identical earlier call — see that result above)"
                          if tool.name in ("read", "outline") else
                          prior[1].text + "\n(cached — identical earlier call this session, nothing changed since)")
                return self._tool_message(call, self._cap_tool_output(cached, batch)), 0.0
        self._snapshot(tool.name, call["arguments"])
        started = time.time()
        coerced, coerce_error = _coerce_args(tool, call["arguments"])
        if coerce_error:
            # a scalar the model sent in the wrong shape (k="six", read_only="maybe"): tell it what to
            # send. Not a hexiel bug, so never an incident.
            return self._tool_message(
                call, f"error: {tool.name} needs {coerce_error} — call {tool.name} again with it corrected", True
            ), 0.0
        call = {**call, "arguments": coerced}
        try:
            result = tool.run(call["arguments"], self.tool_ctx)
        except Exception as exc:  # noqa: BLE001 - record + recover, model continues
            if isinstance(exc, KeyError) and _left_out(tool, call["arguments"], exc):
                # one of the tool's own arguments was left out (its schema doesn't mark it required): the model's
                # mistake, so it is told what to send — not filed as an error in hexiel
                result = ToolResult(text=f"error: {tool.name} needs {exc.args[0]!r} — call {tool.name} again with "
                                         "it filled in", is_error=True)
            else:
                import traceback
                from . import heal as heal_mod
                path = heal_mod.record_incident(self.cwd, kind=f"tool-{tool.name}",
                                                detail=f"{tool.name} raised {exc!r}",
                                                traceback_text=traceback.format_exc(),
                                                context={"arguments": call["arguments"]})
                self.on_event("incident", tool.name, str(path))
                result = ToolResult(text=f"internal error in {tool.name}: {exc!r} "
                                         f"(recorded to {path}); work around it or retry",
                                    is_error=True)
        # a tool (built-in or custom) may return a bare string or None instead of a ToolResult —
        # never let that crash the turn; wrap it so the rest of the pipeline (hooks, digest, history) works
        if not isinstance(result, ToolResult):
            result = ToolResult(text="" if result is None else str(result))
        for out in hooks_mod.run(self.hooks, "PostToolUse", self.cwd, self.id, tool=tool.name,
                                 tool_input=call["arguments"], tool_response=result.text,
                                 parent_session_id=self.parent_id):
            if out.blocked and out.stderr:          # feedback for the model (e.g. lint errors)
                result = ToolResult(text=f"{result.text}\n\n[PostToolUse hook]\n{out.stderr[:4000]}",
                                    images=result.images, is_error=result.is_error,
                                    outputs=getattr(result, "outputs", []))
        from . import digest
        # Tool output is the model's working material — it must see real values (read a .env, use a
        # password). Secrets are masked only where the person sees them (the views), never here.
        shown = digest.maybe_digest(self, call, result)           # a tool's own model may condense a big output
        consult.record_result(self, call, bool(result.is_error), result.text)
        if not tool.readonly:
            self.tool_ctx.generation += 1                 # files may have changed: cached tree searches go stale
        if cache_key is not None and not result.is_error:
            if tool.name == "read" and prior is not None and self._still_in_history(prior[2]):
                shown = _read_delta(prior[1].text, result.text) or shown     # a re-read after edits: just the changes
            self.tool_ctx.result_cache[cache_key] = (stamp, result, call.get("id"))
        shown_text = self._cap_tool_output(shown.text, batch)
        entry = self._tool_message(call, shown_text, result.is_error, getattr(result, "images", None))
        outputs = [str(p) for p in (getattr(result, "outputs", None) or []) if p]
        if outputs:
            entry["outputs"] = outputs                    # the views show these files (never sent to a model)
        return entry, time.time() - started

    def _still_in_history(self, call_id) -> bool:
        """The earlier result is still in the context, whole (not cleared or elided by compaction), so the
        model can be pointed at it instead of being sent it again."""
        for m in reversed(self.messages):
            if m.get("role") == "tool" and m.get("tool_call_id") == call_id:
                text = m.get("content") or ""
                return isinstance(text, str) and not text.startswith(("[cleared", "[prior tool output elided"))
        return False

    def _execute_tool(self, call: dict) -> None:
        """One call, sequential: checks → approval (main thread, the UI) → run → history + events."""
        tool, rule, needs_ask, guarded, refusal = self._screen(call)
        if refusal is not None:
            entry = self._tool_message(call, refusal[0], refusal[1])
            self.messages.append(entry)
            self.on_event("tool_result", call, refusal[0], refusal[1])
            return
        if needs_ask:
            verdict = self.on_approve(tool.name, call["arguments"])
            if verdict == "always" and not guarded:
                # scoped: "always" for git status means git status, not every command
                from . import permissions
                self.rules.allow.append(permissions.always_rule(tool.name, call["arguments"]))
            elif verdict == "no":
                entry = self._tool_message(call, f"User denied the {call['name']} tool call. "
                                                 "Find another approach or ask the user.", True)
                self.messages.append(entry)
                self.on_event("tool_result", call, "denied by user", True)
                return
        self.on_event("tool_call", call)
        batch = int(self.__dict__.pop("_tool_batch", 1) or 1)
        entry, elapsed = self._run_tool(call, tool, batch=batch)
        self.messages.append(entry)
        if entry.get("outputs"):
            self.on_event("outputs", call, entry["outputs"])     # before tool_result: views attach them to its line
        self.on_event("tool_result", call, entry["content"], entry.get("is_error", False), elapsed)

    def _run_parallel(self, calls: list[dict]) -> dict:
        """A whole safe batch concurrently (_parallel_safe checked before): a failing call returns
        its own error result and never cancels its siblings. Returns {tool_call_id: message};
        history is written by the caller, in call order, after the batch."""
        from concurrent.futures import ThreadPoolExecutor

        def one(call: dict) -> dict:
            try:
                tool, rule, needs_ask, guarded, refusal = self._screen(call)
                if refusal is not None:
                    return self._tool_message(call, refusal[0], refusal[1])
                return self._run_tool(call, tool, batch=len(calls))[0]
            except Exception as exc:      # noqa: BLE001 - fault isolation: a sibling's crash is contained
                return self._tool_message(call, f"error: could not run {call.get('name')} in parallel: "
                                                f"{exc!r}", True)
        with ThreadPoolExecutor(max_workers=min(8, len(calls)), thread_name_prefix="hexiel-tools") as pool:
            return dict(zip((c["id"] for c in calls), pool.map(one, calls)))

    # ---------------------------------------------------------------- plan -> build

    def plan_exit(self, args: dict) -> "ToolResult":
        """The `plan_exit` tool (OpenCode's plan -> build hand-off): the model hands over its finished plan, the user
        approves it in the normal approval prompt, and approval turns plan mode / the review hold off."""
        plan = str(args.get("plan", "")).strip()
        if not (self.plan_mode or self.review_hold):
            return ToolResult(text="error: not in plan mode — there is nothing to exit; just do the work", is_error=True)
        if not plan:
            return ToolResult(text="error: plan is required — give the complete plan to approve", is_error=True)
        if self._on_approve is self._default_approve:
            return ToolResult(text="Plan recorded. There is no one here to approve it interactively: present the plan "
                                   "as your final answer and wait for the user.")
        verdict = self.on_approve("plan_exit", {"text": plan})
        if verdict == "no":
            return ToolResult(text="The user did not approve the plan yet. Ask what they want changed, revise the "
                                   "plan, and call plan_exit again when it is ready. Change nothing meanwhile.")
        self.plan_mode = self.review_hold = False
        self.on_event("note", "✓ plan approved — build mode: hexiel will carry it out")
        return ToolResult(text="Approved. Plan mode is off — carry out the plan now, step by step.")

    # ---------------------------------------------------------------- subagents

    def run_subagent(self, args: dict, extra_tools=(), on_helper=None) -> "ToolResult":
        """The `task` tool: a helper with its own context does the work and only its final
        answer comes back into this conversation. Research mode (the default) is read-only;
        write mode gets the full toolkit inside a mandatory git worktree (created on the spot
        when none is named) and approves its own steps — the tree is ephemeral and merged
        deliberately, so parallel write fan-out stays safe on one repo. A `role` (orchestrate.py:
        explore, edit, run, research, media) picks a focused toolset, prompt, budget and model;
        run/media (and edit with worktree=false) work in this tree with this chat's approvals."""
        from . import orchestrate
        prompt = str(args.get("prompt", "")).strip()
        if not prompt:
            return ToolResult(text="error: prompt is required", is_error=True)
        role = orchestrate.get_role(args)
        if args.get("role") and role is None:
            return ToolResult(text=f"error: unknown role {args.get('role')!r} — use one of: "
                                   + ", ".join(orchestrate.role_names()), is_error=True)
        mode = _subagent_mode(args, role)
        if mode != "research" and (self.plan_mode or self.review_hold):
            return ToolResult(text="error: plan mode is on — only read-only subagents (explore, research) run now; "
                                   "put the change in the plan instead", is_error=True)
        label = str(args.get("description", "")).strip()[:60] or (role.name if role else "subagent")
        slots = orchestrate.slots(self)
        if not slots.acquire(blocking=False):
            self.on_event("note", f"… {label}: waiting for a free subagent slot "
                                  f"(max_subagents = {getattr(self.settings, 'max_subagents', 4)})")
            while not slots.acquire(timeout=0.5):
                if self._stop.is_set():
                    return ToolResult(text="error: cancelled by the user before the subagent started", is_error=True)
        try:
            return self._run_helper(args, prompt, role, mode, label, extra_tools, on_helper)
        finally:
            slots.release()

    def _subagent_model(self, role) -> ModelConfig:
        """The role's profile, else subagent_profile, else this chat's model (an unknown name is said, not fatal)."""
        from . import orchestrate
        from .config import load_config
        name = orchestrate.profile_for(self.settings, role.name if role else "")
        if not name:
            return self.model_config
        try:
            return load_config().model(name)
        except (KeyError, SystemExit, ValueError):
            self.on_event("note", f"↳ subagent profile {name!r} is not in your [models.*] — using {self.model_config.name}")
            return self.model_config

    def _run_helper(self, args: dict, prompt: str, role, mode: str, label: str, extra_tools, on_helper) -> "ToolResult":
        from . import orchestrate
        from . import findings as findings_mod
        model = self._subagent_model(role)
        if role is not None:
            tools = orchestrate.role_tools(role, self.tools)
            system = _role_system(role, mode, self.cwd)
        else:
            tools = [t for t in self.tools if t.name not in orchestrate.HELPER_EXCLUDE
                     and (mode == "write" or t.readonly)]
            system = SUBAGENT_WRITE if mode == "write" else SUBAGENT_SYSTEM
        board = self.findings
        if board is None:
            board = self.findings = findings_mod.Findings()
        tools = tools + list(extra_tools) + findings_mod.tools_for(board, label)
        helper = Session(model, self.settings, self.cwd, tools, system)
        helper.bind_tool_ctx(self.tool_ctx)
        helper.parent_id = self.parent_id or self.id    # hooks and the model-busy check see a helper of THIS chat
        helper.agent_mode = "solo"
        helper.hooks = self.hooks
        helper.rules = self.rules                      # this chat's allow/ask/deny rules hold inside the helper too
        helper.findings = board                        # one board for the whole tree of helpers
        helper.max_steps = role.steps if role else 0
        mode, wt_note = self._subagent_box(helper, args, mode, label, extra_tools)
        tag = f"{role.name} · {model.name}" if role else model.name
        helper.on_event = lambda event, *p, **k: self._helper_event(label, event, p)
        self._helper_approvals(helper, mode)
        helper.save = lambda: None                  # helpers don't create saved sessions
        from .planner import _link_stop
        link = _link_stop(self, helper)             # Stop on this chat stops the subagent too
        if on_helper is not None:
            on_helper(helper)                       # agent teams: register for messages, watch its steps
        self.on_event("note", f"↳ {tag}: {label} — started")
        started = time.time()
        try:
            known = board.render(exclude=label)
            if known:
                prompt = (f"Already established by other helpers on this chat (do not redo this work; build on it, "
                          f"and use read_findings for more):\n{known}\n\n---\n{prompt}")
            limit = (f"\n\n(Keep your final answer under ~{role.words} words; include paths and line numbers.)"
                     if role else SUBAGENT_LIMIT)
            helper.run_turn(prompt + limit + "\nIf you learn something other helpers may need before "
                            "you finish, call share_finding.")
        finally:
            link.set()
        if self._stop.is_set():
            return ToolResult(text="error: cancelled by the user before the subagent finished", is_error=True)
        answer = next((m.get("content", "") for m in reversed(helper.messages)
                       if m.get("role") == "assistant" and m.get("content")), "")
        with self.__dict__.setdefault("_usage_lock", threading.Lock()):   # parallel helpers finish together
            for key in self.usage_totals:
                self.usage_totals[key] += helper.usage_totals.get(key, 0)
            self.merge_usage(helper)
        steps = sum(1 for m in helper.messages if m.get("role") == "tool")
        took = f"{steps} tool call(s), {time.time() - started:.0f}s"
        if answer:                                  # later helpers start from this; the lead already has it
            board.post(label, "final answer", answer[:findings_mod.ENTRY_CAP])
        if not answer:
            self.on_event("note", f"✗ {tag}: {label} — no answer ({took})")
            return ToolResult(text=f"the subagent finished without an answer after {steps} step(s)",
                              is_error=True)
        self.on_event("note", f"✓ {tag}: {label} — done ({took})")
        cap = role.answer_chars if role else 8000
        head = f"[{role.name} subagent on {model.name}: {steps} tool call(s), result only]" if role \
            else f"[subagent: {steps} tool call(s), result only]"
        return ToolResult(text=f"{head}{wt_note}\n{answer[:cap]}")

    def _helper_event(self, label: str, event: str, payload: tuple) -> None:
        """A subagent's progress in this chat's views: each tool step, and its notes (prefixed)."""
        if event == "tool_call" and payload:
            self.on_event("subagent", label, payload[0].get("name", ""))
        elif event == "note" and payload:
            self.on_event("note", f"↳ {label}: {payload[0]}")

    def _helper_approvals(self, helper: "Session", mode: str) -> None:
        """Read-only helpers never need a yes. A write box approves its own steps inside its throwaway
        worktree; ask rules and paid calls still reach the user. In-place helpers (run, media, edit without
        a worktree) follow this chat's auto-approve mode and ask the user through this chat's views."""
        from .planner import _ask
        if mode == "research":
            helper.on_approve = lambda *a: "no"
            return
        helper.on_approve = lambda *a, **k: _ask(self, *a, **k)     # parallel helpers' prompts take turns
        if mode == "write":
            helper.auto_approve, helper.guard_commits = True, False
            return
        helper.auto_approve, helper.guard_commits = self.auto_approve, self.guard_commits
        if not hasattr(self, "_helpers"):
            self._helpers = weakref.WeakSet()      # so /auto reaches it while it runs
        self._helpers.add(helper)

    def _subagent_box(self, helper: "Session", args: dict, mode: str, label: str, extra_tools) -> tuple:
        """Put a helper in its git worktree when asked (or in write mode, always). Returns (mode, note):
        a write helper whose worktree fails is downgraded to read-only, never let loose on the real tree."""
        want_wt = args.get("worktree") if mode != "inplace" else False
        write_auto = mode == "write" and not want_wt   # a write agent without a box: make one up front
        if write_auto:
            want_wt = re.sub(r"[^a-zA-Z0-9-]+", "-", label)[:24].strip("-") or ""
        if not want_wt:
            return mode, ""
        from . import worktree as wt_mod
        try:
            w = None
            if isinstance(want_wt, str) and want_wt not in ("1", "true", "yes"):
                # an explicit request may abbreviate (find matches prefixes); an auto-derived
                # write box must adopt an EXACT name only — a prefix match would land its
                # commits on someone else's branch
                w = wt_mod.find(self.cwd, want_wt) if not write_auto \
                    else next((c for c in wt_mod.list_worktrees(self.cwd)[1:]
                               if c.path.name == wt_mod.slug(want_wt)), None)
            if w is not None:
                wt_cwd, fresh = str(w.path), False
            else:
                name = want_wt if isinstance(want_wt, str) and want_wt not in ("1", "true", "yes") else ""
                w = wt_mod.create(self.cwd, name,
                                  hooks=self.hooks, session_id=self.id,
                                  on_note=lambda line: self.on_event("note", f"↳ wt {label}: {line}"))
                wt_cwd, fresh = str(w.path), True
        except Exception as exc:  # noqa: BLE001 - isolation failing must not fail the task
            if mode == "write":
                self.on_event("note", f"↳ {label}: worktree unavailable ({exc}) — "
                                      "downgraded to a read-only subagent")
                from . import orchestrate
                helper.tools = [t for t in self.tools if t.readonly and t.name not in orchestrate.HELPER_EXCLUDE] \
                    + list(extra_tools)
                helper.system_prompt = SUBAGENT_SYSTEM
                return "research", ""
            self.on_event("note", f"↳ subagent runs in place (worktree unavailable: {exc})")
            return mode, ""
        helper.cwd = wt_cwd                    # the subagent reads/writes in the worktree only
        from .tools import ToolContext
        src_ctx = self.tool_ctx
        ctx = ToolContext(cwd=wt_cwd, chain=src_ctx.chain,
                          search_backend=src_ctx.search_backend,
                          searxng_url=src_ctx.searxng_url, skills=src_ctx.skills,
                          test_commands=src_ctx.test_commands)
        helper.bind_tool_ctx(ctx)
        note = f"\n(its own git worktree: {w.path} on branch {w.branch or '(detached)'}" \
               + ("" if fresh else ", pre-existing")
        if mode == "write":
            note += " — the helper wrote here and committed; merge or inspect: "
            note += f"git merge {w.branch}   |   inspect: {w.path}   |   rm it: /wt remove {w.path.name}"
        elif fresh:
            note += f"\nReview/merge it: git merge {w.branch}   |   rm it: /wt remove {w.path.name}"
        note += f"\nThe worktree path is absolute — resolve paths against {wt_cwd}, not {self.cwd}."
        return mode, note

    # ---------------------------------------------------------------- checkpoints / undo

    def _snapshot(self, tool_name: str, args: dict) -> None:
        """Remember a file's content before a file tool changes it (for /undo)."""
        if tool_name not in FILE_TOOLS or not self.checkpoints or self.tool_ctx is None:
            return
        from .tools import _resolve_path
        raw = args.get("out") if tool_name in ("image", "video") and args.get("out") else args.get("path")
        if not raw:
            return
        try:
            path = _resolve_path(raw, self.tool_ctx)
            if any(p == path for p, _ in self.checkpoints[-1]):
                return                       # keep the oldest state from this turn
            original = path.read_bytes() if path.is_file() else None
        except OSError:
            return
        self.checkpoints[-1].append((path, original))

    def undo(self) -> list[str]:
        """Revert the most recent turn that changed files; returns what was restored. In-memory first
        (this process's tracked file edits), then the durable git checkpoint (restart-proof)."""
        while self.checkpoints and not self.checkpoints[-1]:
            self.checkpoints.pop()
        if not self.checkpoints:
            from . import checkpoints as ckpt_mod
            if ckpt_mod.is_repo(self.cwd):
                notes, refusal = ckpt_mod.restore_last(self.cwd, self.id)
                if notes:
                    return notes
                if refusal and "no checkpoint" not in refusal:
                    return [f"⧖ {refusal} — nothing undone"]     # a real refusal (e.g. a commit since)
            return []
        if not self.checkpoints:
            return []
        restored = []
        for path, original in reversed(self.checkpoints.pop()):
            try:
                if original is None:
                    path.unlink(missing_ok=True)
                    restored.append(f"removed {path}")
                else:
                    path.write_bytes(original)
                    restored.append(f"restored {path}")
            except OSError as exc:
                restored.append(f"could not restore {path}: {exc}")
        return restored

    def _append_tool_results(self, remaining: list[dict]) -> None:
        for call in remaining:
            self.messages.append({"role": "tool", "tool_call_id": call["id"],
                                  "content": "interrupted by user", "is_error": True})

    @property
    def tool_ctx(self):
        if self._tool_ctx is None:
            raise RuntimeError("tool context not bound; call bind_tool_ctx() first")
        return self._tool_ctx

    def bind_tool_ctx(self, tool_ctx) -> None:
        self._tool_ctx = tool_ctx
        tool_ctx.session = self                  # tools that need the session (describe_image) can use it
        try:
            from . import symbols
            symbols.warm(self.cwd)                # the symbol index builds in the background: where_is/find are instant
        except Exception:  # noqa: BLE001 - an index is a bonus, never a blocker
            pass
        if tool_ctx.stop_event is None:       # lets Ctrl+C kill a command that is running (first binder wins)
            tool_ctx.stop_event = self._stop

    # ---------------------------------------------------------------- token accounting

    def tokens_now(self) -> int:
        """Size of the next request's prompt: the server's exact count for the last request, plus an
        estimate of everything appended since (the reply and tool results are not in that count).
        Counts are model-specific: after a switch to another model, estimate afresh."""
        usage = self.last_usage.get("prompt_tokens") if self.last_usage else 0
        if usage and self._usage_model and self._usage_model != self._model_key(self.model_config):
            usage = 0
        if usage and getattr(self, "_usage_sig", "") and self._usage_sig != self._request_signature():
            usage = 0
        if usage:
            return usage + self._msgs_tokens(self.messages[self._usage_msgs:])
        return self.estimate_tokens()

    def _request_signature(self) -> str:
        """Fingerprint of the request shape (model, system prompt, offered tool names) so a measured
        token count is only trusted while the same shape is sent."""
        import hashlib
        h = hashlib.sha256()
        mc = self.model_config
        h.update(repr(self._model_key(mc)).encode())
        h.update(self.request_system().encode("utf-8", "replace"))
        try:
            names = [t.name for t in self.offered_tools()]
        except Exception:  # noqa: BLE001
            names = []
        h.update(repr(names).encode())
        return h.hexdigest()[:24]

    def usage_split(self) -> tuple[int, int]:
        """(measured, estimated) prompt tokens for the next request; measured is the provider's
        count for the unchanged prefix, estimated is everything appended or changed since."""
        if not self.last_usage:
            return 0, self.estimate_tokens()
        usage = self.last_usage.get("prompt_tokens") or 0
        if (self._usage_model and self._usage_model != self._model_key(self.model_config)) or \
                (getattr(self, "_usage_sig", "") and self._usage_sig != self._request_signature()):
            return 0, self.estimate_tokens()
        measured = int(usage)
        estimated = self._msgs_tokens(self.messages[self._usage_msgs:]) if usage else 0
        return measured, estimated

    def _baseline_tokens(self) -> int:
        """Fixed prompt overhead: system prompt + offered tool schemas (no history)."""
        return max(0, self.estimate_tokens() - self._msgs_tokens(self.messages))

    def _baseline_blocks_compaction(self) -> bool:
        return self._baseline_tokens() >= self.compaction_threshold_tokens()

    def _compact_or_fit(self, provider) -> None:
        """Auto-compaction entry: summarize when history is reducible; if fixed overhead alone is
        already over the threshold, warn once and trim only to the real prompt window."""
        if self.compacting or not self.compaction_needed():
            return
        if self._baseline_blocks_compaction():
            key = (self.model_config.name, self.effective_window())
            warned = self.__dict__.setdefault("_baseline_warned", set())
            if key not in warned:
                warned.add(key)
                self.on_event("note", f"⚠ system prompt + tool schemas alone use ~{self._baseline_tokens():,} tokens, "
                                      f"over this model's compaction point ({self.prompt_window():,}-token prompt window) "
                                      "— skipping summary compaction; use a larger window or fewer tools")
            hard = max(self._baseline_tokens() + 64, int(self.prompt_window() * 0.95))
            if self.estimate_tokens() > hard:
                self._force_fit(hard)
            return
        try:
            self.compact(provider)
        except Exception:  # noqa: BLE001 - deterministic trim is the floor
            pass
        if self.compaction_needed():
            self._force_fit()

    def estimate_tokens(self) -> int:
        return llm.est_tokens(self.request_system()) + self._tool_schema_tokens() + self._msgs_tokens(self.messages)

    def _tool_schema_tokens(self) -> int:
        offered = self.offered_tools()
        key = tuple(t.name for t in offered)
        if getattr(self, "_schema_cache", (None, 0))[0] != key:
            blob = json.dumps([{"name": t.name, "description": t.description, "parameters": t.parameters}
                               for t in offered])
            self._schema_cache = (key, max(llm.est_tokens(blob), 300))
        return self._schema_cache[1]

    @staticmethod
    def _msgs_tokens(messages: list[dict]) -> int:
        total = 0
        for msg in messages:
            total += llm.est_tokens(msg.get("content", "")) + 8
            for call in msg.get("tool_calls") or []:
                total += llm.est_tokens(json.dumps(call.get("arguments", {}))) + 20
            for image in msg.get("images", []):
                total += image.get("approx_tokens", 800)
        return total

    def _tests_changed(self, snapshot: dict) -> None:
        try:
            self.on_event("tests", snapshot)
        except Exception:                    # noqa: BLE001 - a view must never break a test run
            pass

    def compaction_threshold_tokens(self, mc=None) -> int:
        """The prompt size at which auto-compaction triggers: compact_buffer ("20%" or tokens)
        when configured, else compact_threshold of the prompt window."""
        mc = mc or self.model_config
        buf = str(getattr(self.settings, "compact_buffer", "") or "").strip()
        if buf:
            window = self.effective_window(mc)
            if buf.endswith("%"):
                try:
                    share = float(buf[:-1]) / 100.0
                    if 0 < share < 1:
                        return max(1, min(self.prompt_window(mc), int(window * (1 - share))))
                except ValueError:
                    pass
            else:
                try:
                    reserve = int(float(buf))
                    if 0 < reserve < window:
                        return max(1, min(self.prompt_window(mc), window - reserve))
                except ValueError:
                    pass
        return max(1, int(self.prompt_window(mc) * mc.compact_share(self.settings.compact_threshold)))

    def compaction_needed(self) -> bool:
        if not self.messages:
            return False
        current = max(self.estimate_tokens(), self.tokens_now())
        return current >= self.compaction_threshold_tokens()

    def _prune_spill_dir(self, out_dir: Path) -> None:
        """Keep the spill directory bounded: drop files older than 7 days, then the oldest over 200."""
        try:
            files = sorted((f for f in out_dir.iterdir() if f.is_file()),
                           key=lambda f: f.stat().st_mtime, reverse=True)
            now = time.time()
            for i, f in enumerate(files):
                try:
                    if i >= 200 or now - f.stat().st_mtime > 7 * 86400:
                        f.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def _spill_tool_output(self, text: str, name: str = "tool") -> str:
        """Save a full oversized tool result so the model can still read it in ranges."""
        try:
            out_dir = Path(home_data_dir()) / "tool-output"
            out_dir.mkdir(parents=True, exist_ok=True)
            self._prune_spill_dir(out_dir)
            path = out_dir / f"{uuid.uuid4().hex[:12]}-{name}.txt"
            path.write_text(text)
            return str(path)
        except OSError:
            return ""

    def _cap_tool_output(self, text: str, batch: int = 1) -> str:
        """Keep a tool result from swallowing the model's context window by itself. The cap scales
        with the effective prompt window and is divided across a parallel batch; the full text is
        spilled to a file with a note so nothing is lost."""
        if not text:
            return text
        try:
            from .tools import MAX_OUTPUT
        except Exception:  # noqa: BLE001
            MAX_OUTPUT = 30_000
        window = self.prompt_window()
        used = self.estimate_tokens()
        remaining = max(220, window - used)
        share_tokens = max(220, int(min(window * 0.28 / max(1, batch), remaining * 0.6)))
        max_chars = max(1200, min(MAX_OUTPUT, share_tokens * 4))
        if len(text) <= max_chars:
            return text
        spilled = self._spill_tool_output(text)
        where = f" full {len(text):,} chars saved at {spilled} — read it in ranges for more." if spilled else ""
        return (text[:max_chars]
                + f"\n\n... [output clipped to {max_chars:,} chars (~{share_tokens:,} tokens) to fit the model's "
                  f"{self.effective_window():,}-token context window;{where}]")

    SUPERSEDE_MIN_CHARS = 64 * 1024     # a history rewrite invalidates the prompt cache from that block on:
                                        # only rewrite when the reclaim justifies the one cache miss

    def _supersede_reads(self) -> None:
        """Context economy (Cline's outdated-read rule): when a file was READ AGAIN later in the history,
        the earlier read's file body shrinks to a one-line stamp the model can follow to the newer read.
        Rewrites land in batches (>= SUPERSEDE_MIN_CHARS reclaimable) so the provider's prompt cache is
        not invalidated for pocket change."""
        calls: dict[str, str] = {}                   # tool_call_id -> path + line range
        reads: list[tuple[int, str, str]] = []       # (index in history, path, result text)
        for i, msg in enumerate(self.messages):
            for call in msg.get("tool_calls") or []:
                if call.get("name") == "read" and isinstance(call.get("arguments"), dict):
                    a = call["arguments"]            # a different line range is a different read: it never supersedes
                    calls[str(call.get("id", ""))] = (f"{a.get('path', '')}\0{a.get('offset', '')}\0{a.get('limit', '')}"
                                                      if a.get("path") else "")
            if (msg.get("role") == "tool" and not msg.get("is_error")
                    and calls.get(str(msg.get("tool_call_id", "")))):
                path = calls[str(msg["tool_call_id"])]
                reads.append((i, path, str(msg.get("content", ""))))
        newest: dict[str, int] = {}
        for i, path, _ in reads:
            newest[path] = i                         # the last read of each path
        stale = [(i, path, text) for i, path, text in reads
                 if newest[path] > i and len(text.split("\n", 1)[-1]) > 200]
        if not stale:
            return
        reclaim = sum(len(t) for _i, _p, t in stale)
        if reclaim < self.SUPERSEDE_MIN_CHARS:
            return
        for i, path, text in stale:
            head = text.split("\n", 1)[0]            # the path line
            self.messages[i]["content"] = (f"{head}\n[outdated — a newer read of this file is in the "
                                           "history; the file body it showed was replaced here]")
        self.on_event("note", f"✂ {len(stale)} superseded read{'s' if len(stale) != 1 else ''} shrunk "
                              f"(~{reclaim // 1024} KB reclaimed for the context window)")
        self.save()

    def _reset_usage(self) -> None:
        self.last_usage = {}
        self._usage_msgs = 0
        self._usage_model = ""
        self._usage_sig = ""

    def context_recall(self, query: str = "", blob_id: str = "", limit: int = 5, max_chars: int = 4000) -> str:
        from . import dcompact
        return dcompact.recall(self, query=query, blob_id=blob_id, limit=limit, max_chars=max_chars)

    def restore_context(self, snapshot_id: str) -> bool:
        """Undo a deterministic compaction using its archived session snapshot."""
        import json as _json
        from . import dcompact
        raw = dcompact.get_blob(snapshot_id)
        if not raw:
            return False
        try:
            msgs = _json.loads(raw)
        except ValueError:
            return False
        if not isinstance(msgs, list):
            return False
        self.messages = msgs
        self._reset_usage()
        self.save()
        return True

    def _force_fit(self, target_tokens: int | None = None, keep_prefix: int = 0) -> bool:
        """Deterministically shrink the history until it fits `target_tokens` (default: the model's
        compaction threshold). Unlike summary compaction this always makes progress: elide old
        tool output, clip oversized tool results, drop the oldest whole rounds, then clip remaining
        text. Tool results stay attached to their calls. Returns True when the history fits."""
        if not self.messages:
            return True
        threshold = self.compaction_threshold_tokens()
        target = int(target_tokens) if target_tokens is not None else threshold
        baseline = max(0, self.estimate_tokens() - self._msgs_tokens(self.messages))
        target = max(target, baseline + 64)       # system prompt + tools alone cannot be trimmed here
        changed = False

        def fits() -> bool:
            return self.estimate_tokens() <= target

        # 1. old tool results before the newest assistant tool round become one-line stamps
        rounds = [i for i, m in enumerate(self.messages)
                  if m.get("role") == "assistant" and m.get("tool_calls")]
        last_round = rounds[-1] if rounds else len(self.messages)
        for m in self.messages[:last_round]:
            if m.get("role") == "tool" and isinstance(m.get("content"), str) and len(m["content"]) > 160:
                m["content"] = f"[prior tool output elided: ~{len(m['content'])} chars]"
                m.pop("images", None)
                changed = True
        if fits():
            if changed:
                self._reset_usage()
            return True

        # 2. clip oversized tool results (oldest first, progressively harder)
        for limit in (4000, 1500, 600):
            for m in self.messages:
                if fits():
                    break
                if m.get("role") == "tool" and isinstance(m.get("content"), str) and len(m["content"]) > limit:
                    orig = m["content"]
                    m["content"] = orig[:limit] + f"\n... [clipped {len(orig) - limit:,} chars to fit the context window]"
                    m.pop("images", None)
                    changed = True
            if fits():
                break
        if fits():
            if changed:
                self._reset_usage()
            return True

        # 3. drop the oldest complete units, protecting the leading prefix (e.g. a new
        #    auto-compaction summary), the newest real user message and the newest assistant round
        keep = max(0, min(int(keep_prefix), len(self.messages)))
        user_idx = [i for i, m in enumerate(self.messages)
                    if m.get("role") == "user"
                    and not str(m.get("content", "")).startswith("<auto-compaction>")]
        newest_user = user_idx[-1] if user_idx else len(self.messages)
        rounds = [i for i, m in enumerate(self.messages)
                  if m.get("role") == "assistant" and m.get("tool_calls")]
        newest_round = rounds[-1] if rounds else len(self.messages)
        protected = [x for x in (newest_user, newest_round) if keep <= x < len(self.messages)]
        protect_from = min(protected) if protected else len(self.messages)
        while not fits() and len(self.messages) > keep + 2 and keep < protect_from:
            i = keep
            first = self.messages[i]
            if first.get("role") == "assistant" and first.get("tool_calls"):
                j = i + 1
                while j < len(self.messages) and self.messages[j].get("role") == "tool":
                    j += 1
                if j > protect_from:
                    break                        # never eat into the protected newest round/user
                del self.messages[i:j]
            else:
                del self.messages[i]
            while keep < len(self.messages) and self.messages[keep].get("role") == "tool":
                del self.messages[keep]          # never leave an orphaned tool result after the prefix
            changed = True
        if fits():
            if changed:
                self._reset_usage()
            return True

        # 4. last resort: clip the remaining text fields, tool/assistant first and user text last
        order = sorted(range(len(self.messages)),
                       key=lambda i: (self.messages[i].get("role") == "user", i))
        for limit in (1000, 400, 160):
            for i in order:
                if fits():
                    break
                if i >= len(self.messages):
                    continue
                m = self.messages[i]
                val = m.get("content")
                if isinstance(val, str) and len(val) > limit:
                    m["content"] = val[:limit] + "\n… [clipped to fit the context window]"
                    m.pop("images", None)
                    changed = True
            if fits():
                break
        if changed:
            self._reset_usage()
        return fits()

    def _mech_trim_overflow(self, target_tokens: int | None = None) -> None:
        """Deterministic overflow recovery: summary compaction can fail exactly when the window is full,
        so if the request is still too big, keep only the newest tail worth ~55% of the window (or the
        given shrink target) and trim oversized messages outright."""
        if self.messages and not self.compaction_needed() and target_tokens is None:
            return
        before_n = len(self.messages)
        before = self.estimate_tokens()
        target = int(target_tokens) if target_tokens is not None else int(self.prompt_window() * 0.55)
        fitted = self._force_fit(target)
        if len(self.messages) < before_n:
            dropped = before_n - len(self.messages)
            self.on_event("note", f"✂ {dropped} older message{'s' if dropped != 1 else ''} elided (overflow recovery)")
        elif self.estimate_tokens() < before:
            self.on_event("note", "✂ oversized tool output clipped (overflow recovery)")
        if not fitted:
            self.on_event("note", "⚠ system prompt + tool schemas alone nearly fill this model's context window — "
                                  "use a larger context window or fewer tools")
        self._reset_usage()
        self.save()

    # ---------------------------------------------------------------- idle compaction (cache-TTL aligned)

    def _schedule_idle_compact(self) -> None:
        """After an idle stretch with a big prompt, compact shortly before the provider's ~1 h cache
        TTL expires (Claude-Code 'idle compaction'): the next message then re-reads the compacted
        history at ~10% input cost instead of the whole uncached tail (or a long local re-process).
        The timer dies the moment new work starts (its token goes stale)."""
        size = max(self.estimate_tokens(), self.tokens_now())
        if size < IDLE_COMPACT_MIN_TOKENS:
            return
        idle_for = time.time() - getattr(self, "_model_activity_at", 0.0)
        delay = CACHE_TTL - IDLE_COMPACT_MARGIN - idle_for
        if delay <= 0:
            return
        import threading
        token = uuid.uuid4().hex
        self.__dict__["_idle_token"] = token
        timer = threading.Timer(delay, self._idle_compact, (token,))
        timer.daemon = True
        timer.start()
        self.__dict__["_idle_compact_timer"] = timer

    def _idle_compact(self, token: str) -> None:
        if self.__dict__.get("_idle_token") != token or self._stop.is_set():
            return                      # new activity since: it is somebody else's context now
        if self.compacting or self.has_pending():
            return                      # a turn is starting anyway, with the pending input in it
        try:
            provider = self._provider_override or llm.make_provider(self.model_config, self.settings)
        except Exception:               # noqa: BLE001 - compaction needs a provider; without one, skip
            provider = None
        try:
            if provider is None:
                self._force_fit()
            else:
                self.compact(provider)
        except Exception:               # noqa: BLE001 - an idle compaction must never disturb anything
            pass

    # ---------------------------------------------------------------- compaction

    def _elide_stale_tools(self) -> int:
        """Token-economy pre-step: rewrite old tool results (everything before
        the kept tail) as one-line stamps so compaction summarizes cheap text.
        Returns the number of messages elided."""
        split = self._turn_split(self.messages)
        if split <= 0:
            return 0
        elided = 0
        for msg in self.messages[:split]:
            if msg.get("role") == "tool" and msg.get("content"):
                kind_guess = len(msg["content"])
                msg["content"] = f"[prior tool output elided: ~{kind_guess} chars]"
                elided += 1
            if msg.pop("reasoning", None):          # stale reasoning is never needed again
                elided += 1
            # old images would otherwise be re-sent on every request
            if msg.pop("images", None):
                msg["content"] = (msg.get("content") or "") + "\n[image elided from context]"
                elided += 1
        return elided

    def _pinned_runtime(self) -> str:
        """Running timers, background shell tasks and helper sessions pinned into a checkpoint so a
        weak summarizer cannot lose live work (OpenCode pins background work too)."""
        lines = []
        try:
            from . import timers as timers_mod
            for t in sorted(timers_mod.live(self), key=lambda t: t["ends"])[:10]:
                lines.append(f"- timer: {timers_mod.describe(t)}")
        except Exception:  # noqa: BLE001
            pass
        try:
            from . import tools as tools_mod
            tasks = list(getattr(tools_mod, "_TASKS", {}).values())
            running = [t for t in tasks if getattr(t, "running", lambda: False)()]
            for t in running[:10]:
                lines.append(f"- background task {getattr(t, 'id', '?')}: {getattr(t, 'label', '')[:120]}")
        except Exception:  # noqa: BLE001
            pass
        try:
            helpers = list(getattr(self, "_helpers", ()) or ())
            for h in helpers[:10]:
                lines.append(f"- subagent: {getattr(h, 'id', '?')} cwd={getattr(h, 'cwd', '')}")
        except Exception:  # noqa: BLE001
            pass
        return "\n".join(lines)

    def _maybe_precompute(self, provider) -> None:
        """Start a background summary when the prompt is within a fixed lead of the threshold
        (OpenCode's precompute idea). The held summary is used only if the head it covers is
        still an exact prefix when compaction actually runs."""
        if not getattr(self.settings, "background_compaction", True):
            return
        if str(getattr(self.settings, "compaction_engine", "auto")).lower() == "python":
            return
        if self.__dict__.get("_precomputing"):
            return
        threshold = self.compaction_threshold_tokens()
        current = max(self.estimate_tokens(), self.tokens_now())
        lead = min(60_000, max(1_000, int(threshold * 0.25)))
        if not (threshold - lead <= current < threshold):
            return
        held = self.__dict__.get("_precomputed_summary")
        if held and held.get("head_hash") and held.get("count") == len(self.messages):
            return
        if self.__dict__.get("_precompute_failures", 0) >= 2:
            return
        messages = [dict(m) for m in self.messages]
        split = self._turn_split(messages)
        window = self.prompt_window()
        if split <= 0 or self._msgs_tokens(messages[split:]) > window * 0.45:
            inner = self._split_by_budget(messages, int(window * 0.3))
            if inner > split:
                split = inner
        if split <= 0:
            split = self._split_by_budget(messages, int(window * 0.35))
        if split <= 0:
            return
        head = messages[:split]
        import hashlib
        head_hash = hashlib.sha256(json.dumps(head, sort_keys=True, default=str).encode()).hexdigest()
        previous_summary = str(messages[0].get("content", "")).startswith(
            ("<auto-compaction>", "<deterministic-compaction>"))
        prompt = COMPACT_PROMPT + (COMPACT_UPDATE_SUFFIX if previous_summary else "")
        self.__dict__["_precomputing"] = True

        def work():
            try:
                prov = provider
                if prov is None:
                    prov = llm.make_provider(self.model_config, self.settings)
                mc = self.model_config
                out_cap = min(mc.max_output_tokens, COMPACT_MAX_TOKENS)
                avail = max(1000, self.prompt_window(mc) - out_cap - llm.est_tokens(prompt) - 256)
                transcript = self._transcript(head, budget_chars=avail * 4)
                parts = []
                stream = prov.stream(
                    [{"role": "user", "content": transcript}], prompt, [],
                    model=mc.model, max_output_tokens=out_cap,
                    extra_body=mc.extra_body, timeout=self.settings.request_timeout,
                    keep_alive=mc.keep_alive, num_ctx=mc.num_ctx)
                for event, *payload in stream:
                    if event == "text":
                        parts.append(payload[0])
                    elif event == "done" and payload and payload[0]:
                        self.record_usage(mc.model, payload[0])
                text = "".join(parts).strip()
                if text:
                    self.__dict__["_precomputed_summary"] = {
                        "head_hash": head_hash, "count": len(messages), "split": split,
                        "text": text, "at": time.time()}
                else:
                    self.__dict__["_precompute_failures"] = self.__dict__.get("_precompute_failures", 0) + 1
            except Exception:  # noqa: BLE001 - background precompute is optional
                self.__dict__["_precompute_failures"] = self.__dict__.get("_precompute_failures", 0) + 1
            finally:
                self.__dict__["_precomputing"] = False

        threading.Thread(target=work, daemon=True, name="hexiel-precompute").start()

    def compact(self, provider, manual: bool = False) -> None:
        """Summarize the older history and replace it, Claude-Code style.
        First a free local step: stale tool outputs are stamped out of history;
        if that alone shrinks the context under the threshold, no model call is
        spent on a summarized transcript at all."""
        if self.compacting:
            return
        messages = self.messages
        n_elided = self._elide_stale_tools()
        if n_elided and not manual and not self.compaction_needed():
            self.on_event("compact_end", {"elided": n_elided}, {})
            self.save()
            return
        self.messages = messages  # elision stays in history either way
        engine = str(getattr(self.settings, "compaction_engine", "auto") or "auto").lower()
        if engine in ("auto", "python"):
            try:
                from . import dcompact
                stats = dcompact.deterministic_compact(self, target_tokens=self.compaction_threshold_tokens(),
                                                        manual=manual)
            except Exception:  # noqa: BLE001 - deterministic pass is an optimization, never a blocker
                stats = {"changed": False}
            if stats.get("changed"):
                if not self.compaction_needed() or engine == "python":
                    if self.compaction_needed():
                        self._force_fit()
                    self.on_event("note", f"🗜 deterministic compaction: {stats['before']:,} → "
                                          f"{stats['after']:,} tokens, {stats.get('archived', 0)} item(s) archived "
                                          "losslessly (context_recall can fetch them)")
                    self.on_event("compact_end", {"before": stats["before"], "after": stats["after"],
                                                  "deterministic": True}, {})
                    self.save()
                    return
                self.on_event("note", f"🗜 deterministic compaction reduced {stats['before']:,} → "
                                      f"{stats['after']:,} tokens; summarizing the remainder")
        elif engine == "python":
            # deterministic only: still guarantee the window fits with the mechanical floor
            if self.compaction_needed():
                self._force_fit()
                self.on_event("compact_end", {"before": self.estimate_tokens(), "after": self.estimate_tokens(),
                                              "deterministic": True}, {})
                self.save()
            return
        split = self._turn_split(messages)
        # One very long agentic turn (100+ tool calls) can fill the window by itself. Then "the last 1-2
        # turns" is nearly everything: compacting would save ~nothing and re-trigger on the very next
        # step, over and over (each pass also invalidates the model server's prompt cache). Split inside
        # the turn instead, keeping only the newest messages.
        window = self.prompt_window()
        in_turn = False
        if self._msgs_tokens(messages[split:]) > window * 0.45:
            inner = self._split_by_budget(messages, int(window * 0.3))
            if inner > split:
                split, in_turn = inner, True
        if split == 0:
            if manual:
                split = len(messages)  # forced: compact even without a clean boundary
            else:
                split = self._split_by_budget(messages, int(window * 0.35))
                if split == 0:
                    # nothing older to summarize (one huge tool round): deterministic trim instead
                    before = self.estimate_tokens()
                    self._force_fit()
                    after = self.estimate_tokens()
                    self.on_event("note", "✂ no older turn to summarize — trimmed oversized output to fit the context window")
                    self.on_event("compact_end", {"before": before, "after": after,
                                                  "dropped": 0, "kept": len(self.messages)}, {})
                    self.save()
                    return
        head, tail = messages[:split], messages[split:]
        if not head:
            self.on_event("compact_end", {}, {})
            return
        n_at_start = len(messages)
        self.compacting = True
        self.on_event("compact_start")
        before = self.last_usage.get("prompt_tokens") or self.estimate_tokens()
        out_parts = []
        failure = None
        failed = None
        previous_summary = str(messages[0].get("content", "")).startswith(
            ("<auto-compaction>", "<deterministic-compaction>")) if messages else False
        prompt = COMPACT_PROMPT + (COMPACT_UPDATE_SUFFIX if previous_summary else "")
        held = self.__dict__.pop("_precomputed_summary", None)
        import hashlib as _hashlib
        head_hash = _hashlib.sha256(json.dumps(head, sort_keys=True, default=str).encode()).hexdigest()
        used_precomputed = bool(held and held.get("head_hash") == head_hash and held.get("text"))
        if used_precomputed:
            out_parts = [held["text"]]
            failure = None
            self.on_event("note", "⚡ used the background summary prepared before compaction was due")
        try:
            for mc, prov in ([] if used_precomputed else self._compaction_models(provider)):
                out_parts.clear()
                try:
                    if mc is not self.model_config:
                        self.set_active_model(mc, "summarizing")
                    # the summarizer has its own window: fit the transcript to THAT model, and
                    # shrink the transcript through the same steps if the provider rejects it
                    out_cap = min(mc.max_output_tokens, COMPACT_MAX_TOKENS)
                    avail = max(1000, self.prompt_window(mc) - out_cap - llm.est_tokens(prompt) - 256)
                    for shrink in (1.0, 0.85, 0.7, 0.5, 0.35):
                        out_parts.clear()
                        transcript = self._transcript(head, budget_chars=max(800, int(avail * shrink)) * 4)
                        try:
                            stream = prov.stream(
                                [{"role": "user", "content": transcript}], prompt, [],
                                model=mc.model, max_output_tokens=out_cap,
                                extra_body=mc.extra_body, timeout=self.settings.request_timeout,
                                keep_alive=mc.keep_alive, num_ctx=mc.num_ctx)
                            for event, *payload in self._interruptible(stream, prov):
                                if event == "text":
                                    out_parts.append(payload[0])
                                elif event == "done" and payload and payload[0]:
                                    self.record_usage(mc.model, payload[0])
                            break
                        except (llm.ProviderError, httpx.HTTPError) as exc:
                            if llm.is_context_overflow(str(exc)) and shrink != 0.35:
                                continue
                            raise
                    # validate the summary shape when it is long enough to be a real summary;
                    # a model that skipped the template gets one reminder (never a hard failure)
                    summary_text = "".join(out_parts).strip()
                    if len(summary_text) >= 200 and not any(h in summary_text for h in COMPACT_SECTIONS):
                        self.on_event("note", "…the summary skipped the required sections — asking once more")
                        out_parts.clear()
                        stream = prov.stream(
                            [{"role": "user", "content": transcript},
                             {"role": "user", "content": COMPACT_NUDGE}], prompt, [],
                            model=mc.model, max_output_tokens=out_cap,
                            extra_body=mc.extra_body, timeout=self.settings.request_timeout,
                            keep_alive=mc.keep_alive, num_ctx=mc.num_ctx)
                        for event, *payload in self._interruptible(stream, prov):
                            if event == "text":
                                out_parts.append(payload[0])
                            elif event == "done" and payload and payload[0]:
                                self.record_usage(mc.model, payload[0])
                    failure = None
                    break
                except (llm.ProviderError, httpx.HTTPError) as exc:
                    failure = exc
                    failed = (mc, exc)
        except BaseException:
            self.compacting = False
            raise
        finally:
            if self.active_model:
                self.active_model = ""
                self.on_event("model_active")
        if failure is None and failed is not None:      # a faster model fell over and the next one did the job
            failed_mc, failed_exc = failed
            self.on_event("note", f"⚠ {failed_mc.name} couldn't summarize ({str(failed_exc)[:120]}) — "
                                  f"summarized with {mc.name} instead")
        if failure is not None:
            self.compacting = False
            self.messages = messages  # uncompacted
            self.on_event("provider_error", f"compaction failed: {failure}")
            return
        if self._stop.is_set():       # cancelled mid-summary: keep the history as it was, never a partial summary
            self.compacting = False
            self.messages = messages
            return
        summary = "".join(out_parts).strip()
        if not summary:               # a model that answered with nothing must not replace the history with nothing
            self.compacting = False
            self.messages = messages
            self.on_event("provider_error", "compaction failed: the model returned an empty summary")
            return
        if self.messages is not messages or len(messages) != n_at_start:
            # an idle-timer compaction raced a new turn: the history moved on while the summary was written
            self.compacting = False
            return
        try:   # durable facts become project memory — no extra model call
            from . import memory as memory_mod
            memory_mod.save_auto_facts(self.cwd, memory_mod.parse_durable_facts(summary))
        except Exception:  # noqa: BLE001
            pass
        request = ""
        if in_turn:   # the user's message that started this turn is in the summarized part: keep it verbatim
            asked = next((m for m in reversed(head) if m["role"] == "user"
                          and not str(m.get("content", "")).startswith("<auto-compaction>")), None)
            if asked:
                request = f"\n\nThe user's current request, verbatim:\n{str(asked.get('content', ''))[:4000]}"
        else:
            # a manual /compact between turns: the last real user message still sits in the kept tail,
            # but after many small turns it may be far back — say where the work stands regardless
            asked = next((m for m in reversed(messages) if m["role"] == "user"
                          and not str(m.get("content", "")).startswith("<auto-compaction>")), None)
            if asked:
                request = f"\n\nThe user's most recent request (it may be shown in full in the kept history):\n" \
                          f"{str(asked.get('content', ''))[:1500]}"
        todos = todo_mod.action_list({}, self.cwd)          # the todo list is the ground truth of the task:
        if not todos.startswith("(no todo list"):           # a weak summarizer can lose it, so pin it verbatim
            request += f"\n\nThe open todo list, unchanged by the compaction:\n{todos}"
        pinned = self._pinned_runtime()
        if pinned:
            request += f"\n\nRunning work, unchanged by the compaction:\n{pinned}"
        compacted: list[dict] = [{"role": "user", "content":
                                  f"<auto-compaction>\n\n{summary}{request}\n</auto-compaction>\n\n"
                                  + ON_COMPACTION_NOTE}]
        self.messages = compacted + tail
        self._reset_usage()
        if self.compaction_needed():
            self._force_fit(keep_prefix=1)       # a huge kept tail must still fit the window
        self.compacting = False
        after = self.estimate_tokens()
        self.on_event("compact_end", {"before": before, "after": after,
                                      "dropped": len(head), "kept": len(tail)})
        self.save()

    def _turn_split(self, messages: list[dict]) -> int:
        """Index where the compacted tail begins: the last 1–2 real user turns."""
        user_idx = [i for i, m in enumerate(messages) if m["role"] == "user"]
        if not user_idx:
            return 0
        last = user_idx[-1]
        if len(user_idx) >= 2 and (last - user_idx[-2]) <= 12:
            return user_idx[-2]
        return last

    def _compaction_models(self, provider) -> list:
        """(model profile, provider) pairs to try, in order: the compact_profile model (usually a fast cloud model,
        so a summary takes seconds instead of many minutes on slow local hardware), then this session's own."""
        from .availability import unusable
        pairs = []
        name = getattr(self.settings, "compact_profile", "")
        if name and name != self.model_config.name:
            from .config import load_config
            try:
                mc = load_config().model(name)
                if unusable(mc) is None:      # its cloud account is already known to be out: don't pay for the 429
                    pairs.append((mc, llm.make_provider(mc, self.settings)))
            except (KeyError, ValueError, SystemExit):     # unknown profile or no API key: just use our own model
                self.on_event("note", f"⚠ compact_profile {name!r} is not usable (unknown profile or missing API key) "
                                      "— summarizing with the current model")
        fallback = getattr(self.settings, "cloud_fallback_profile", "")
        if name and fallback and fallback not in (name, self.model_config.name):      # the summary model failed: the cloud fallback is next
            from .config import load_config
            try:
                mc = load_config().model(fallback)
                if unusable(mc) is None:
                    pairs.append((mc, llm.make_provider(mc, self.settings)))
            except (KeyError, ValueError, SystemExit):
                pass
        pairs.append((self.model_config, provider))
        return pairs

    def _split_by_budget(self, messages: list[dict], budget: int) -> int:
        """Index where a tail worth about `budget` tokens begins, starting on an assistant message so a
        tool result is never separated from the call that produced it. The newest assistant round is
        always included even when it alone exceeds the budget (0 only when no such boundary exists)."""
        if not messages:
            return 0
        used = 0
        start = len(messages)
        while start > 0:
            n = self._msgs_tokens(messages[start - 1:start])
            if start < len(messages) and used + n > budget:
                break
            start -= 1
            used += n
        if start >= len(messages):
            start = len(messages) - 1            # always include at least the newest message
        # snap forward to an assistant boundary
        snapped = start
        while snapped < len(messages) and messages[snapped].get("role") != "assistant":
            snapped += 1
        if snapped < len(messages):
            return snapped if snapped > 0 else 0
        # no assistant after start: snap back to the newest assistant before start (keeps a whole round)
        prev = start
        while prev > 0 and messages[prev - 1].get("role") != "assistant":
            prev -= 1
        if prev > 0 and messages[prev - 1].get("role") == "assistant":
            return prev - 1
        return 0

    def _transcript(self, head: list[dict], budget_chars: int | None = None) -> str:
        """Render the summarized history for the summarizer. When it does not fit, exchanges
        are shortened oldest-first in levels (OpenCode's idea): full, tool outputs clipped,
        tool outputs omitted / inputs clipped, user text only, omitted. The newest exchange is
        never omitted, and the count of omitted older exchanges is stated."""
        if not head:
            return ""
        groups: list[list[dict]] = []
        for msg in head:
            if msg.get("role") == "user" or not groups:
                groups.append([msg])
            else:
                groups[-1].append(msg)

        def clip(text: str, n: int) -> str:
            if len(text) <= n:
                return text
            half = max(1, n // 2)
            return text[:half] + f"\n[… {len(text) - n:,} chars omitted …]\n" + text[-half:]

        def render_msg(msg: dict, level: int) -> str:
            role = msg.get("role")
            content = msg.get("content", "")
            if not isinstance(content, str):
                content = json.dumps(content, default=str)
            if level >= 4:
                return ""
            if level >= 3 and role != "user":
                return ""
            if role == "tool":
                if level >= 2:
                    return "[tool result omitted]"
                if level >= 1:
                    return f"[tool result] {clip(content, 2000)}"
                return f"[tool result] {content}"
            if msg.get("tool_calls"):
                if level >= 3:
                    return ""
                parts = []
                for call in msg["tool_calls"]:
                    arg = json.dumps(call.get("arguments", {}), default=str)
                    if level >= 2:
                        arg = clip(arg, 400)
                    elif level >= 1:
                        arg = clip(arg, 1200)
                    parts.append(f"[assistant -> {call.get('name', 'tool')}] {arg}")
                if content.strip() and level < 2:
                    parts.append(f"[assistant] {clip(content, 2000 if level >= 1 else 8000)}")
                return "\n".join(parts)
            if role == "assistant":
                if level >= 3:
                    return ""
                if level >= 2:
                    return f"[assistant] {clip(content, 800)}"
                if level >= 1:
                    return f"[assistant] {clip(content, 2000)}"
                return f"[assistant] {content[:8000]}"
            if level >= 3:
                return f"[user] {clip(content, 2000)}"
            if level >= 1:
                return f"[user] {clip(content, 4000)}"
            return f"[user] {content}"

        def render(levels: list[int]) -> tuple[str, int]:
            chunks = []
            omitted = 0
            for i, group in enumerate(groups):
                rendered = [render_msg(m, levels[i]) for m in group]
                rendered = [x for x in rendered if x]
                if not rendered:
                    omitted += 1
                    continue
                chunks.append("\n".join(rendered))
            note = f"[{omitted} older exchange{'s' if omitted != 1 else ''} omitted]\n\n" if omitted else ""
            return note + "\n\n".join(chunks), omitted

        header = "Below is a conversation transcript. Summarize it per the instructions.\n"
        levels = [0] * len(groups)
        text, _ = render(levels)
        budget = budget_chars or 10 ** 9
        if len(header) + len(text) > budget:
            newest = len(groups) - 1
            for level in (1, 2, 3, 4):
                for i in range(len(groups)):
                    if len(header) + len(text) <= budget:
                        break
                    if level == 4 and i == newest:
                        continue                 # the newest exchange is shortened, never omitted
                    if levels[i] >= level:
                        continue
                    old = render_msg(groups[i][0], levels[i]) if len(groups[i]) == 1 else ""
                    # recompute the whole text for simplicity; group counts are small
                    levels[i] = level
                    text, _ = render(levels)
                    _ = old
            # still too large (one enormous newest exchange): clip the final text around the middle
            if len(header) + len(text) > budget:
                keep = max(400, budget - len(header) - 200)
                marker = "\n… (transcript clipped to fit the summarizer's window) …\n"
                first = min(600, keep // 4)
                text = text[:first] + marker + text[-(keep - first):]
        return header + text

    # ---------------------------------------------------------------- persistence

    def save(self) -> None:
        if getattr(self, "ephemeral", False):        # a /sidequest detour is temporary: it leaves no chat file behind
            return
        sessions = Path(home_data_dir() / "sessions")
        try:
            sessions.mkdir(parents=True, exist_ok=True)
            payload = {
                "id": self.id, "created": self.created, "cwd": self.cwd,
                "model": (getattr(self, "_escalated_from", None) or self.model_config).name,
                "messages": self.messages[-400:],
            }
            if self.__dict__.get("_context_manifest"):
                payload["context_manifest"] = self._context_manifest[-500:]
            if self.__dict__.get("_context_snapshot_id"):
                payload["context_snapshot"] = self._context_snapshot_id
            if getattr(self, "auto_override", None):       # set for this chat only: resuming it keeps the mode
                payload["auto_mode"] = self.auto_override
            if self.timers:
                payload["timers"] = self.timers
            payload.update(prompt_edit.save_extra(self))       # an edited /prompt rides the saved chat
            target = sessions / f"{self.id}.json"
            tmp = sessions / f".{self.id}.{os.getpid()}.tmp"      # write whole file, then swap: a kill never leaves half a chat
            tmp.write_text(json.dumps(payload))
            os.replace(tmp, target)
        except (OSError, TypeError, ValueError):
            pass

    @classmethod
    def resume_latest(cls, cwd: str | None = None) -> dict | None:
        """Most recent session — for `cwd`'s project when given, so `hexiel -c`
        in one repo never resumes a conversation from another."""
        try:
            sessions = sorted((home_data_dir() / "sessions").glob("*.json"),
                              key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return None
        legacy = None   # sessions saved before cwd was recorded
        for path in sessions:
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if cwd is None or data.get("cwd") == cwd:
                return data
            if legacy is None and "cwd" not in data:
                legacy = data
        return legacy
