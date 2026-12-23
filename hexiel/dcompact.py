"""Deterministic (Python-only) context compaction.

Builds a compact view over an unchanged original session: every user message and the newest
turn stay verbatim, tool output is reduced to deterministic extracts, and the full originals
are archived in a content-addressed blob store with stable IDs so `context_recall` can fetch
the exact text again. No model call is involved, and the transformation is verified before
it replaces the session history."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from .config import home_data_dir

BLOB_DIR_NAME = "context-blobs"
KEY_LINE = re.compile(
    r"(?i)(error|exception|traceback|fail(?:ed|ure)?|passed|tests?|assert|diff --git|"
    r"exit code|warning:|fatal:|panic:|stack trace|\bPASS\b|\bFAIL\b)")
BIG_ARG_KEYS = {"content", "new_text", "old_text", "body", "text", "old_string", "new_string",
                "patch", "diff", "data", "code"}
LEDGER_NOTE = (
    "This earlier conversation was compacted deterministically by Python. Nothing was paraphrased: "
    "user messages and the newest turn are verbatim, and every archived tool output or message is "
    "stored losslessly by ID. Call context_recall(id=\"…\") to retrieve the exact original text."
)


def blob_dir() -> Path:
    return Path(home_data_dir()) / BLOB_DIR_NAME


def _blob_path(blob_id: str) -> Path:
    return blob_dir() / f"{blob_id}.txt"


def put_blob(text: str) -> tuple[str, int]:
    """Store text by content hash; returns (id, chars)."""
    raw = text.encode("utf-8", "replace")
    blob_id = hashlib.sha256(raw).hexdigest()[:24]
    path = _blob_path(blob_id)
    try:
        blob_dir().mkdir(parents=True, exist_ok=True)
        if not path.exists():
            tmp = path.with_name(f".{blob_id}.{time.time_ns()}.tmp")
            tmp.write_text(text, encoding="utf-8", errors="replace")
            tmp.replace(path)
    except OSError:
        pass
    return blob_id, len(text)


def get_blob(blob_id: str) -> str:
    try:
        return _blob_path(blob_id).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _keywords(text: str, limit: int = 18) -> list[str]:
    words = re.findall(r"[A-Za-z0-9_./:-]{4,60}", text)
    seen: list[str] = []
    for w in words:
        lw = w.lower()[:60]
        if lw not in seen:
            seen.append(lw)
            if len(seen) >= limit:
                break
    return seen


def _entry(session, text: str, kind: str, label: str = "", index: int | None = None) -> dict:
    blob_id, chars = put_blob(text)
    manifest = session.__dict__.setdefault("_context_manifest", [])
    existing = next((e for e in manifest if e.get("id") == blob_id), None)
    if existing is None:
        entry = {
            "id": blob_id,
            "kind": kind,
            "chars": chars,
            "sha256": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(),
            "label": label[:200],
            "keywords": _keywords(text),
            "index": index if index is not None else len(manifest),
            "at": time.time(),
        }
        manifest.append(entry)
    else:
        entry = existing
    return entry


def _extract_tool(content: str, call: dict | None, limit: int) -> str:
    """Deterministic reduction of a tool result: keep head/tail and key lines."""
    if len(content) <= limit:
        return content
    # leave room for the header, key lines and the archive reference in _compress_message
    body_budget = max(120, limit - 180)
    half = max(60, body_budget // 2)
    head, tail = content[:half], content[-half:]
    key: list[str] = []
    for line in content.splitlines():
        if len(line) > 220:
            line = line[:220] + "…"
        if KEY_LINE.search(line) and line not in head and line not in tail and line not in key:
            key.append(line)
            if len(key) >= 8:
                break
    name = (call or {}).get("name", "tool")
    path = ""
    args = (call or {}).get("arguments") or {}
    if isinstance(args, dict):
        path = str(args.get("path") or args.get("command") or args.get("pattern") or "")[:160]
    parts = [f"[{name} result reduced deterministically; full {len(content):,} chars archived]"]
    if path:
        parts.append(f"target: {path}")
    parts.append(head.rstrip())
    if key:
        parts.append("key lines:\n" + "\n".join(f"  {ln}" for ln in key))
    parts.append("…\n" + tail.lstrip())
    return "\n".join(parts)


def _compact_args(args, session, index: int) -> tuple[dict, int]:
    """Trim huge write/edit bodies from tool-call arguments, archiving the original."""
    if not isinstance(args, dict):
        return args, 0
    out = {}
    archived = 0
    for k, v in args.items():
        size = len(v) if isinstance(v, str) else len(json.dumps(v, default=str))
        if k in BIG_ARG_KEYS and size > 200:
            blob_id, _ = put_blob(v if isinstance(v, str) else json.dumps(v, default=str))
            out[k] = f"<{size} chars archived id={blob_id}>"
            archived += 1
        elif isinstance(v, str) and len(v) > 400:
            out[k] = v[:400] + "…"
        else:
            out[k] = v
    return out, archived


def _call_map(messages: list[dict]) -> dict[str, dict]:
    calls: dict[str, dict] = {}
    for msg in messages:
        for call in msg.get("tool_calls") or []:
            if isinstance(call, dict):
                calls[str(call.get("id", ""))] = call
    return calls


def _newest_real_user(messages: list[dict]) -> int:
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m.get("role") != "user":
            continue
        text = str(m.get("content", ""))
        if not text.startswith(("<auto-compaction>", "<deterministic-compaction>")):
            return i
    return -1


def _compress_message(msg: dict, calls: dict, session, index: int, tool_limit: int,
                      archive: bool = True) -> tuple[dict, int]:
    """Return a deterministic copy of one message plus how many blobs were archived."""
    m = dict(msg)
    archived = 0
    m.pop("reasoning", None)
    if m.get("images"):
        m["content"] = (m.get("content") or "") + "\n[image elided by deterministic compaction]"
        m.pop("images", None)
    if m.get("tool_calls"):
        new_calls = []
        for call in m["tool_calls"]:
            c = dict(call)
            args, n = _compact_args(c.get("arguments") or {}, session, index)
            archived += n
            c["arguments"] = args
            new_calls.append(c)
        m["tool_calls"] = new_calls
    if m.get("role") == "tool" and isinstance(m.get("content"), str):
        content = m["content"]
        if archive and len(content) > tool_limit:
            entry = _entry(session, content, "tool", label=str(m.get("name") or m.get("tool_call_id") or ""),
                           index=index)
            call = calls.get(str(m.get("tool_call_id", "")))
            reduced = _extract_tool(content, call, tool_limit)
            m["content"] = f"{reduced}\n[full output id={entry['id']} chars={len(content):,}; use context_recall(id=\"{entry['id']}\")]"
            archived += 1
    return m, archived


def _ledger_lines(messages: list[dict], calls: dict, session, index_offset: int,
                  tool_limit: int = 500) -> tuple[list[str], int, int]:
    lines: list[str] = []
    archived = 0
    tokens_before = 0
    for j, msg in enumerate(messages):
        idx = index_offset + j
        role = msg.get("role")
        content = msg.get("content") or ""
        if not isinstance(content, str):
            content = json.dumps(content, default=str)
        if role == "user":
            lines.append(f"[user] {content}")
        elif role == "assistant":
            if msg.get("tool_calls"):
                for call in msg["tool_calls"]:
                    name = call.get("name", "tool")
                    args, n = _compact_args(call.get("arguments") or {}, session, idx)
                    archived += n
                    lines.append(f"[assistant -> {name}] {json.dumps(args, default=str)[:800]}")
                if content.strip():
                    lines.append(f"[assistant] {content[:2000]}")
            elif content.strip():
                lines.append(f"[assistant] {content[:2000]}")
        elif role == "tool":
            if len(content) > tool_limit:
                entry = _entry(session, content, "tool", label=str(msg.get("name") or msg.get("tool_call_id") or ""),
                               index=idx)
                call = calls.get(str(msg.get("tool_call_id", "")))
                reduced = _extract_tool(content, call, tool_limit)
                lines.append(f"[tool] {reduced} [full id={entry['id']}]")
                archived += 1
            else:
                lines.append(f"[tool] {content}")
        elif role == "system":
            # system is already sent separately; keep any synthetic system note short
            if content.strip():
                lines.append(f"[system] {content[:500]}")
        tokens_before += 1
    return lines, archived, tokens_before


def _manifest_lines(session, limit: int = 60) -> list[str]:
    manifest = session.__dict__.get("_context_manifest") or []
    if not manifest:
        return []
    shown = manifest[-limit:]
    out = ["Archived context (exact originals, retrievable with context_recall):"]
    for e in shown:
        label = f" {e.get('label')}" if e.get("label") else ""
        kw = ", ".join((e.get("keywords") or [])[:6])
        out.append(f"- id={e['id']} kind={e.get('kind')} chars={e.get('chars')}{label}"
                   + (f" keywords: {kw}" if kw else ""))
    if len(manifest) > len(shown):
        out.append(f"- … {len(manifest) - len(shown)} more archived entries (search with context_recall)")
    return out


def _tokens(session, messages: list[dict]) -> int:
    baseline = max(0, session.estimate_tokens() - session._msgs_tokens(session.messages))
    return baseline + session._msgs_tokens(messages)


def _verify(session, original: list[dict], new: list[dict], target: int) -> list[str]:
    problems: list[str] = []
    manifest = session.__dict__.get("_context_manifest") or []
    ids = {e.get("id") for e in manifest}
    # current/newest user message must be verbatim
    ui = _newest_real_user(original)
    if ui >= 0:
        want = str(original[ui].get("content", ""))
        if not any(m.get("role") == "user" and m.get("content") == want for m in new):
            problems.append("newest user message is not present verbatim")
    # every original user message is either verbatim in new (as its own message or inside the
    # deterministic ledger) or archived by sha
    new_texts = [str(m.get("content", "")) for m in new]
    manifest_shas = {e.get("sha256") for e in manifest}
    for m in original:
        if m.get("role") == "user":
            text = str(m.get("content", ""))
            if any(text in t for t in new_texts):
                continue
            sha = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
            if sha not in manifest_shas:
                problems.append("a user message was neither kept nor archived")
                break
    # tool-call / result pairing in the new history
    call_ids = set()
    result_ids = set()
    for m in new:
        for c in m.get("tool_calls") or []:
            call_ids.add(str(c.get("id", "")))
        if m.get("role") == "tool":
            result_ids.add(str(m.get("tool_call_id", "")))
    if result_ids - call_ids:
        problems.append("orphaned tool result")
    # archived IDs referenced in text exist
    for m in new:
        text = str(m.get("content", ""))
        for found in re.findall(r"(?:id=|id=\")([0-9a-f]{24})", text):
            if found not in ids and not _blob_path(found).exists():
                problems.append(f"referenced archive {found} is missing")
                break
    if _tokens(session, new) > target and _tokens(session, new) >= _tokens(session, original):
        problems.append("compacted history is not smaller than the original")
    return problems


def deterministic_compact(session, target_tokens: int | None = None, manual: bool = False) -> dict:
    """Try to compact `session.messages` deterministically. Returns stats; mutates the session
    only when the result is smaller and passes verification."""
    original = [dict(m) for m in session.messages]
    if not original:
        return {"changed": False, "before": 0, "after": 0, "archived": 0}
    target = int(target_tokens) if target_tokens is not None else session.compaction_threshold_tokens()
    baseline = max(0, session.estimate_tokens() - session._msgs_tokens(session.messages))
    target = max(target, baseline + 64)
    before = session.estimate_tokens()
    calls = _call_map(original)
    manifest_before = len(session.__dict__.setdefault("_context_manifest", []))

    # archive a reversible snapshot of the original messages
    snap = _entry(session, json.dumps(original, default=str), "session-snapshot",
                  label=f"{len(original)} messages before deterministic compaction", index=-1)
    snap_id = snap["id"]

    ui = _newest_real_user(original)
    head = original[:ui] if ui > 0 else []
    tail_src = original[ui:] if ui >= 0 else original
    # if there is a previous deterministic/auto compaction at index 0 and a real user after it, keep it in head ledger
    archived = 0
    ledger_lines, n_arch, _ = _ledger_lines(head, calls, session, 0, tool_limit=500) if head else ([], 0, 0)
    archived += n_arch

    # tail: compress tool results; newest assistant tool round gets a larger allowance
    rounds = [i for i, m in enumerate(tail_src)
              if m.get("role") == "assistant" and m.get("tool_calls")]
    last_round = rounds[-1] if rounds else len(tail_src)
    tail: list[dict] = []
    for i, msg in enumerate(tail_src):
        limit = 1600 if i >= last_round else 500
        cm, n = _compress_message(msg, calls, session, (ui if ui > 0 else 0) + i, limit)
        archived += n
        tail.append(cm)

    new_messages: list[dict] = []
    if ledger_lines or archived:
        header = [f"<deterministic-compaction>\n{LEDGER_NOTE}", "[conversation ledger]"] + ledger_lines
        ml = _manifest_lines(session)
        if ml:
            header += [""] + ml
        header.append("</deterministic-compaction>")
        new_messages.append({"role": "user", "content": "\n".join(header)})
    new_messages += tail

    # if still over target, shrink the ledger first (drop assistant/tool ledger lines, keeping user lines)
    def trim_ledger(lines: list[str], max_chars: int) -> list[str]:
        if not lines:
            return lines
        out = list(lines)
        # drop oldest assistant/tool ledger lines first
        for i, line in enumerate(list(out)):
            if len("\n".join(out)) <= max_chars:
                break
            if line.startswith("[assistant") or line.startswith("[tool]"):
                out[i] = ""
        out = [x for x in out if x]
        # then clip very long user ledger lines (archive the full original user message already in snapshot)
        return out

    if _tokens(session, new_messages) > target:
        # rebuild with a tighter ledger and tighter tool extracts
        tighter = []
        for m in new_messages:
            m2 = dict(m)
            if m2.get("role") == "user" and str(m2.get("content", "")).startswith("<deterministic-compaction>"):
                lines = m2["content"].splitlines()
                # keep header/footer, shrink ledger body lines
                head_lines = lines[:3]
                foot = [ln for ln in lines if ln.startswith("</deterministic-compaction>")]
                body = [ln for ln in lines[3:] if ln not in foot]
                body = trim_ledger(body, max(1200, target * 2))
                m2["content"] = "\n".join(head_lines + body + foot)
            tighter.append(m2)
        new_messages = tighter

    # last deterministic pass: clip any remaining oversized tool results/assistant text in the tail
    if _tokens(session, new_messages) > target:
        for limit in (800, 400, 200):
            for i, m in enumerate(new_messages):
                if _tokens(session, new_messages) <= target:
                    break
                if m.get("role") == "tool" and isinstance(m.get("content"), str) and len(m["content"]) > limit:
                    content = m["content"]
                    if "full output id=" not in content and len(content) > limit:
                        entry = _entry(session, content, "tool", label=str(m.get("name") or ""), index=i)
                        m["content"] = (content[:limit] + f"\n… [clipped; full id={entry['id']} chars={len(content):,}]")
                        archived += 1
                    elif len(content) > limit:
                        m["content"] = content[:limit] + "\n… [clipped to fit the context window]"
            if _tokens(session, new_messages) <= target:
                break

    # if still over, drop oldest complete assistant/tool rounds in the tail while keeping user messages
    def drop_old_rounds(messages: list[dict]) -> None:
        while _tokens(session, messages) > target and len(messages) > 2:
            # find oldest assistant with tool_calls before the newest round
            rounds_now = [i for i, m in enumerate(messages)
                          if m.get("role") == "assistant" and m.get("tool_calls")]
            if len(rounds_now) <= 1:
                break
            start = rounds_now[0]
            end = start + 1
            while end < len(messages) and messages[end].get("role") == "tool":
                end += 1
            # archive assistant text if any before dropping
            for m in messages[start:end]:
                if m.get("role") == "assistant" and str(m.get("content", "")).strip():
                    _entry(session, str(m.get("content", "")), "assistant", index=start)
            del messages[start:end]

    if _tokens(session, new_messages) > target:
        drop_old_rounds(new_messages)

    after = _tokens(session, new_messages)
    # a pure-text history with nothing archived is the AI summary's job: do not churn it just to
    # save per-message overhead (and never silently paraphrase text)
    changed = archived > 0 and after < before - max(16, int(before * 0.02))
    if changed:
        # only commit manifest entries added during this attempt if we commit the result
        problems = _verify(session, original, new_messages, target)
        if problems:
            # roll back manifest additions
            del session._context_manifest[manifest_before:]
            return {"changed": False, "before": before, "after": before, "archived": 0,
                    "problems": problems, "snapshot": snap_id}
        session.messages = new_messages
        session._reset_usage()
        session.__dict__["_context_snapshot_id"] = snap_id
        return {"changed": True, "before": before, "after": after,
                "archived": len(session._context_manifest) - manifest_before, "snapshot": snap_id,
                "problems": []}
    del session._context_manifest[manifest_before:]
    return {"changed": False, "before": before, "after": before, "archived": 0}


def recall(session, query: str = "", blob_id: str = "", limit: int = 5, max_chars: int = 4000) -> str:
    """Search the deterministic archive manifest (or fetch one exact blob) and return exact text."""
    manifest = session.__dict__.get("_context_manifest") or []
    if blob_id:
        text = get_blob(blob_id)
        if not text:
            return f"error: no archived context with id {blob_id}"
        return text if len(text) <= max_chars else text[:max_chars] + f"\n… [truncated {len(text) - max_chars:,} chars; increase max_chars]"
    terms = [t.lower() for t in re.findall(r"[A-Za-z0-9_./:-]{2,}", query or "")]
    scored = []
    for e in manifest:
        hay = " ".join([str(e.get("label", "")), " ".join(e.get("keywords") or [])]).lower()
        score = sum(1 for t in terms if t in hay)
        if not terms or score:
            scored.append((score, e.get("index", 0), e))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    if not scored:
        return "no archived context matches that query"
    out = []
    for score, _idx, e in scored[:max(1, min(20, limit))]:
        text = get_blob(str(e.get("id", "")))
        if terms:
            matched = []
            lines = text.splitlines()
            for i, line in enumerate(lines):
                low = line.lower()
                if any(t in low for t in terms):
                    matched.append(f"{i + 1}: {line[:500]}")
                    if len(matched) >= 12:
                        break
            if matched:
                snippet = "matching lines:\n" + "\n".join(matched)
                if len(snippet) > max_chars:
                    snippet = snippet[:max_chars] + "\n…"
                snippet += f"\n… [full text id={e['id']} chars={len(text):,}; fetch with context_recall(id=\"{e['id']}\")]"
            else:
                snippet = text[:max_chars]
        else:
            snippet = text[:max_chars]
            if len(text) > max_chars:
                snippet += f"\n… [{len(text) - max_chars:,} more chars; fetch with context_recall(id=\"{e['id']}\")]"
        out.append(f"[id={e['id']} kind={e.get('kind')} chars={e.get('chars')} {e.get('label', '')}]\n{snippet}")
    return "\n\n".join(out)
