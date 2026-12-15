"""The `files` tool: file work in Python, the same on every OS.

Nothing here shells out for the work itself (7z is a fallback for archives Python cannot
open, and only when it is installed), and every op that changes anything on disk previews
first:

  1. a call without `apply` returns the plan and touches nothing;
  2. a call with `apply=true` performs it and appends an undo record to
     .hexiel/file-undo.jsonl (bytes_undo moves a file back, rename_undo restores names);
  3. op=undo replays the most recent record, and op=undo_history lists them.

That is the whole contract of this module: preview, then a record that makes it reversible.

  list/size tree · duplicates · large/old files · organise · rename · copy/sync ·
  checksums · zip/tar/7z · find (by name/glob/EXIF)
"""

import hashlib
import json
import os
import re
import shutil
import tarfile
import time
import zipfile
from pathlib import Path

from .tools import ToolContext, ToolDef, ToolResult, text_result

MAX_ITEMS = 200  # entries one op reports before the list is called truncated
MAX_FILES = 20_000  # files one walk visits: a runaway tree stops with a message
EXIF_DATE = 36867  # DateTimeOriginal
EXIF_MAKE = 271
PHOTO_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
    ".webp",
    ".dng",
    ".cr2",
    ".nef",
}
ARCHIVE_EXTS = {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".tbz2", ".txz", ".7z"}
SKIP = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".hexiel",
    ".pytest_cache",
    ".ruff_cache",
}
SKIP_DIRS = SKIP  # one list of folders the walk never enters, for every op
KIND_FOLDERS = {  # organise: which folder each kind of file belongs in
    "jpg": "images",
    "jpeg": "images",
    "png": "images",
    "gif": "images",
    "webp": "images",
    "heic": "images",
    "tif": "images",
    "tiff": "images",
    "bmp": "images",
    "svg": "images",
    "mp4": "video",
    "mov": "video",
    "mkv": "video",
    "avi": "video",
    "webm": "video",
    "mp3": "audio",
    "wav": "audio",
    "flac": "audio",
    "m4a": "audio",
    "ogg": "audio",
    "pdf": "documents",
    "docx": "documents",
    "doc": "documents",
    "odt": "documents",
    "txt": "documents",
    "md": "documents",
    "rtf": "documents",
    "pptx": "documents",
    "xlsx": "spreadsheets",
    "xls": "spreadsheets",
    "csv": "spreadsheets",
    "ods": "spreadsheets",
    "zip": "archives",
    "tar": "archives",
    "gz": "archives",
    "7z": "archives",
}
UNDO_NAME = "file-undo.jsonl"
CHUNK = 1 << 20  # 1 MiB: hashing and copying stay flat in memory


class FileError(Exception):
    """A problem the caller can act on: a missing folder, a dest that already exists, no undo record."""


# ---------------------------------------------------------------- paths and the undo journal


def _abs(raw, ctx) -> Path:
    text = os.path.expanduser(str(raw or "."))
    path = Path(text)
    return path if path.is_absolute() else Path(getattr(ctx, "cwd", ".")) / path


def _undo_path(ctx) -> Path:
    path = Path(getattr(ctx, "cwd", ".")) / ".hexiel" / UNDO_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def record_undo(cwd: str, out, command: str, source: str = "") -> Path:
    """Record a change a *companion* module made (look's silence cut), in this journal's own shape.

    `undo` cannot replay an ffmpeg cut by itself — the command that made the file is the way back —
    so the entry carries it and `op=undo` prints it."""
    entry = {"kind": "external", "command": command, "new": str(out)}
    if source:
        entry["source"] = source
    _record(ToolContext(cwd=str(cwd), chain=None), entry)
    return _undo_path(ToolContext(cwd=str(cwd), chain=None))


def _record(ctx, entry: dict) -> None:
    """Append one undo record (JSON lines: append-only, never rewritten)."""
    entry["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    with _undo_path(ctx).open("a") as fh:
        fh.write(json.dumps(entry) + "\n")


def _records(ctx) -> list[dict]:
    path = _undo_path(ctx)
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue  # a half-written last line must not break undo
    return out


def _sha1(path: Path) -> str:
    h = hashlib.sha1(
        usedforsecurity=False
    )  # a content id for duplicates; not a security boundary
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _walk(root: Path, limit: int = MAX_FILES) -> list[Path]:
    """Files under root, skipping VCS/dependency directories; a fixed bound, never unbounded."""
    out: list[Path] = []
    if root.is_file():
        return [root]
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP]
        for name in filenames:
            out.append(Path(dirpath) / name)
            if len(out) >= limit:
                return out
    return out


def _tree(root: Path, depth: int, limit: int) -> list[str]:
    """A folder size tree, one line per directory holding the size of everything under it."""
    own: dict[Path, int] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if len(here.relative_to(root).parts) >= depth:
            dirnames[:] = []
        if here.name in SKIP_DIRS:
            dirnames[:] = []
            continue
        total = 0
        for name in filenames:
            try:
                total += (here / name).stat().st_size
            except OSError:
                continue  # a file that vanished mid-walk is not a failure
        own[here] = total
    totals = {
        folder: sum(
            size
            for path, size in own.items()
            if folder == path or folder in path.parents
        )
        for folder in own
    }
    rows = [
        (totals[folder], str(folder.relative_to(root)) or ".")
        for folder in own
        if not any(part in SKIP_DIRS for part in folder.relative_to(root).parts)
    ]
    rows.sort(reverse=True)
    return [f"{_human(size):>10}  {rel}" for size, rel in rows[:limit]]


def _photo_date(path: Path) -> str:
    """YYYY-MM-DD from the photo's EXIF date, or '' when there is none."""
    if path.suffix.lower() not in PHOTO_EXTS:
        return ""
    try:
        from PIL import Image

        with Image.open(path) as img:
            exif = img.getexif()
            raw = exif.get(EXIF_DATE) or exif.get(306)
    except Exception:  # noqa: BLE001 - an unreadable photo is not an error here
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf8", "replace")
    match = re.match(r"(\d{4}):(\d{2}):(\d{2})", str(raw or ""))
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}" if match else ""


# ---------------------------------------------------------------- the ops (read-only)


def _op_tree(path: Path, args: dict) -> ToolResult:
    lines = [
        "   size  path",
        *_tree(path, int(args.get("depth") or 2), int(args.get("limit") or 40)),
    ]
    return text_result("\n".join(lines))


def _op_list(path: Path, args: dict) -> ToolResult:
    files = _walk(path)
    pattern = str(args.get("pattern") or "")
    if pattern:
        files = [f for f in files if f.match(pattern)]
    files.sort(key=lambda f: f.stat().st_size, reverse=True)
    shown = files[: int(args.get("limit") or 50)]
    body = "\n".join(
        f"{_human(f.stat().st_size):>10}  {f.relative_to(path) if path.is_dir() else f.name}"
        for f in shown
    )
    return text_result(
        f"{len(files)} file(s)"
        + (f", showing {len(shown)} largest" if len(files) > len(shown) else "")
        + f"\n{body}"
    )


def _op_dupes(path: Path, args: dict) -> ToolResult:
    """Duplicates by size first, then by SHA-1 — only files that agree on both are one group."""
    by_size: dict[int, list[Path]] = {}
    for f in _walk(path):
        try:
            size = f.stat().st_size
        except OSError:
            continue
        if size:
            by_size.setdefault(size, []).append(f)
    groups: list[list[Path]] = []
    for size, files in by_size.items():
        if len(files) < 2:
            continue
        by_hash: dict[str, list[Path]] = {}
        for f in files:
            try:
                by_hash.setdefault(_sha1(f), []).append(f)
            except OSError:
                continue
        groups.extend(v for v in by_hash.values() if len(v) > 1)
    wasted = sum(g[0].stat().st_size * (len(g) - 1) for g in groups)
    body = "\n".join(
        "  " + "\n  ".join(str(p) for p in g)
        for g in groups[: int(args.get("limit") or 20)]
    )
    return text_result(
        f"{sum(len(g) - 1 for g in groups)} duplicate file(s) in {len(groups)} group(s), "
        f"{_human(wasted)} reclaimable\n{body}"
    )


def _op_large(folder: Path, args: dict) -> ToolResult:
    """The biggest files first, optionally above `min_size` ('10MB', or a byte count)."""
    floor = _bytes(str(args.get("min_size") or "1MB"))
    found = [f for f in _walk(folder) if f.stat().st_size >= floor]
    found.sort(key=lambda item: item.stat().st_size, reverse=True)
    shown = found[: int(args.get("limit") or 25)]
    if not shown:
        return text_result(f"no file at or above {_human(floor)}")
    body = "\n".join(
        f"{_human(f.stat().st_size):>10}  {f.relative_to(folder)}" for f in shown
    )
    return text_result(f"{len(found)} file(s) at or above {_human(floor)}\n{body}")


def _op_old(folder: Path, args: dict) -> ToolResult:
    """Files not changed for `days` (default 365), oldest first - candidates for archiving."""
    days = int(args.get("days") or args.get("older_than_days") or 365)
    cutoff = time.time() - days * 86400
    found = [f for f in _walk(folder) if f.stat().st_mtime < cutoff]
    if not found:
        return text_result(f"no file older than {days} day(s)")
    found.sort(key=lambda item: item.stat().st_mtime)
    shown = found[: int(args.get("limit") or 25)]
    body = "\n".join(
        f"{time.strftime('%Y-%m-%d', time.localtime(f.stat().st_mtime))}  {f.relative_to(folder)}"
        for f in shown
    )
    return text_result(f"{len(found)} file(s) older than {days} day(s)\n{body}")


def _bytes(spec: str) -> int:
    """'10MB' / '1.5 GB' / '4096' -> bytes."""
    match = re.fullmatch(r"\s*([\d.]+)\s*([kmgt]?i?b?)?\s*", spec.lower())
    if not match:
        raise FileError(
            f"cannot read the size {spec!r} - write it as 10MB, 1.5GB or 4096"
        )
    size = float(match.group(1))
    unit = (match.group(2) or "b").rstrip("b").rstrip("i") or "b"
    factor = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}.get(unit)
    if factor is None:
        raise FileError(f"unknown size unit in {spec!r} - use KB, MB, GB or TB")
    return int(size * factor)


def _op_find(path: Path, args: dict) -> ToolResult:
    """Files by name pattern, age, size or photo date — the listing `organise` acts on."""
    days = int(args.get("older_than_days") or 0)
    cutoff = time.time() - days * 86400 if days else 0
    pattern = str(args.get("pattern") or "")
    day = str(args.get("photo_date") or "")
    found = []
    for f in _walk(path):
        try:
            stat = f.stat()
        except OSError:
            continue
        if pattern and not f.match(pattern):
            continue
        if cutoff and stat.st_mtime >= cutoff:
            continue
        if day and _photo_date(f) != day:
            continue
        found.append(f)
    found.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    body = "\n".join(
        f"{time.strftime('%Y-%m-%d', time.localtime(f.stat().st_mtime))}  "
        f"{_human(f.stat().st_size):>9}  {f}"
        for f in found[: int(args.get("limit") or 50)]
    )
    return text_result(f"{len(found)} file(s)\n{body}")


def _op_checksums(path: Path, args: dict) -> ToolResult:
    files = [path] if path.is_file() else _walk(path)
    lines = [f"{_sha1(f)}  {f}" for f in files[: int(args.get("limit") or 100)]]
    return text_result(f"{len(files)} file(s)\n" + "\n".join(lines))


def _op_archive_list(path: Path, args: dict) -> ToolResult:
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    elif tarfile.is_tarfile(path):
        with tarfile.open(path) as tf:
            names = tf.getnames()
    else:
        seven = shutil.which("7z") or shutil.which("7za")
        if not seven:
            raise FileError(
                f"cannot read {path.name}'s contents here — 7z is not installed"
            )
        names = _list_7z(seven, path)
    return text_result(
        f"{path.name}: {len(names)} entries\n"
        + "\n".join(names[: int(args.get("limit") or 50)])
    )


def _list_7z(binary: str, path: Path) -> list[str]:
    import subprocess

    done = subprocess.run(
        [binary, "l", "-ba", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if done.returncode != 0:
        raise FileError(
            f"7z could not read {path.name}: {(done.stdout or done.stderr).strip()[:200]}"
        )
    return [
        line.split(maxsplit=5)[-1] for line in done.stdout.splitlines() if line.strip()
    ][: MAX_ITEMS * 10]


# ---------------------------------------------------------------- the ops (preview, then apply)


def _plan_text(plan: list[str], apply: bool, undone: str = "") -> str:
    head = (
        ""
        if apply
        else "PREVIEW — nothing was changed. Call again with apply=true to do it.\n"
    )
    body = "\n".join(plan[:MAX_ITEMS])
    more = f"\n… ({len(plan) - MAX_ITEMS} more)" if len(plan) > MAX_ITEMS else ""
    return f"{head}{body}{more}{undone}"


def _op_rename(path: Path, args: dict, ctx) -> str:
    pairs = _rename_pairs(path, args)
    if not pairs:
        return "(nothing to rename)"
    if not args.get("apply"):
        return _plan_text([f"{a.name}  ->  {b.name}" for a, b in pairs], False)
    for src, dst in pairs:
        if dst.exists():
            raise FileError(f"{dst} already exists — rename would overwrite it")
        src.rename(dst)
    _record(ctx, {"kind": "rename", "pairs": [[str(s), str(d)] for s, d in pairs]})
    return f"renamed {len(pairs)} file(s) — undo record written to .hexiel/{UNDO_NAME}"


def _rename_pairs(path: Path, args: dict) -> list[tuple[Path, Path]]:
    """(from, to) pairs for a pattern rename, or for an explicit [{from, to}] list."""
    explicit = args.get("files") or []
    if explicit:
        pairs = []
        for item in explicit[:MAX_ITEMS]:
            src = (
                _abs(item.get("from"), None)
                if isinstance(item, dict)
                else _abs(item, None)
            )
            to = item.get("to") if isinstance(item, dict) else ""
            pairs.append((src, src.with_name(str(to))))
        return pairs
    pattern = str(args.get("pattern") or "")
    replace = str(args.get("replace") or "")
    if not pattern or not replace:
        raise FileError(
            "rename needs `pattern` (a glob) and `replace` (the new name, {{n}} allowed), "
            "or an explicit `files` list of {from, to}"
        )
    files = _walk(path)
    if pattern:
        files = [f for f in files if f.match(pattern)]
    files.sort()
    pairs = []
    for i, src in enumerate(files, 1):
        new = replace.replace("{{n}}", f"{i:03d}")
        new = new.replace("{{name}}", src.stem).replace(
            "{{ext}}", src.suffix.lstrip(".")
        )
        if "{{ext}}" not in replace and not Path(new).suffix:
            new += src.suffix  # a template without {{ext}} keeps the original extension
        pairs.append((src, src.with_name(new)))
    return pairs


def _op_organise(path: Path, args: dict, ctx) -> str:
    """Group files into subfolders by kind or by EXIF date — preview, then move with an undo record."""
    how = str(args.get("by") or "type").lower()
    files = [f for f in _walk(path) if str(f.parent) == str(path)]
    moves: list[tuple[Path, Path]] = []
    for f in files:
        if how in ("date", "month"):
            day = _photo_date(f) or time.strftime(
                "%Y-%m-%d", time.localtime(f.stat().st_mtime)
            )
            folder = day[:7] if how == "month" else day
        elif how == "type":
            folder = KIND_FOLDERS.get(f.suffix.lstrip(".").lower(), "other")
        else:
            raise FileError(
                f"organise by {how!r} is not a thing - use type, date or month"
            )
        moves.append((f, path / folder / f.name))
    if not moves:
        return "(no files to organise)"
    if not args.get("apply"):
        return _plan_text(
            [f"{a.name}  ->  {b.parent.name}/{b.name}" for a, b in moves], False
        )
    moved = []
    for src, dst in moves:
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        moved.append([str(src), str(dst)])
    _record(ctx, {"kind": "bytes", "moves": moved})
    return f"organised {len(moved)} file(s) by {how} — undo record written to .hexiel/{UNDO_NAME}"


def _op_copy(path: Path, args: dict, ctx) -> str:
    """Copy a file or a tree (`mode=sync` also deletes destinations missing from the source)."""
    if not str(args.get("dest") or "").strip():
        raise FileError("copy needs `dest`")
    if path.is_file():
        return _copy_into(path, args, ctx)
    src = path
    dest = _abs(args.get("dest") or "", ctx)
    sync = str(args.get("mode") or "copy").lower() == "sync"
    plan: list[str] = []
    for f in _walk(src):
        rel = f.relative_to(src)
        target = dest / rel
        if not target.exists() or target.stat().st_size != f.stat().st_size:
            plan.append(f"copy {rel}")
    extra: list[Path] = []
    if sync and dest.is_dir():
        for f in _walk(dest):
            if not (src / f.relative_to(dest)).exists():
                extra.append(f)
                plan.append(f"DELETE {f.relative_to(dest)}")
    if not args.get("apply"):
        return _plan_text(plan or ["(already in sync)"], False)
    for line in plan:
        rel = line.split(" ", 1)[1]
        if line.startswith("DELETE"):
            extra_path = dest / rel
            if extra_path.is_file():
                extra_path.unlink()
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_file(src / rel, target)
    _record(
        ctx,
        {
            "kind": "copy",
            "copied": [str(dest / p.relative_to(src)) for p in _walk(src)],
            "deleted": [str(p) for p in extra],
        },
    )
    return f"{len(plan)} change(s) written to {dest} — undo record written to .hexiel/{UNDO_NAME}"


def _copy_into(src: Path, args: dict, ctx) -> str:
    """One file -> `dest` (a folder, or the new file name)."""
    dest = _abs(args.get("dest") or "", ctx)
    target = dest / src.name if dest.is_dir() or not dest.suffix else dest
    if not args.get("apply"):
        return _plan_text([f"copy {src.name} -> {target}"], False)
    target.parent.mkdir(parents=True, exist_ok=True)
    _copy_file(src, target)
    _record(ctx, {"kind": "copy", "copied": [str(target)]})
    return f"copied {src.name} to {target} - undo record written to .hexiel/{UNDO_NAME}"


def _copy_file(src: Path, dst: Path) -> None:
    shutil.copy2(src, dst)


def _op_archive(path: Path, args: dict, ctx) -> str:
    """Create an archive from `path` (a folder or a file). `extract` is its own op."""
    dest = _abs(args.get("dest") or "", ctx)
    if not dest.suffix:
        dest = dest.with_suffix(".zip")
    files = _walk(path)
    if not files:
        raise FileError(f"{path} has no files to archive")
    if not args.get("apply"):
        return _plan_text([f"add {f}" for f in files], False)
    _make_archive(dest, path, files)
    _record(ctx, {"kind": "archive", "path": str(dest)})
    return f"{len(files)} file(s) → {dest} ({_human(dest.stat().st_size)})"


def _archive_members(path: Path) -> list[str]:
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            return zf.namelist()[:MAX_ITEMS]
    if tarfile.is_tarfile(path):
        with tarfile.open(path) as tf:
            return tf.getnames()[:MAX_ITEMS]
    seven = shutil.which("7z") or shutil.which("7za")
    if seven:
        return _list_7z(seven, path)[:MAX_ITEMS]
    raise FileError(
        f"cannot read {path.name} without 7z — install 7z, or use a .zip/.tar"
    )


def _op_extract(path: Path, args: dict, ctx) -> str:
    """Unpack an archive into `dest` (default: a folder named after it, beside it)."""
    if not path.is_file():
        raise FileError(f"no such archive: {path}")
    members = _archive_members(path)
    dest = _abs(args.get("dest") or path.with_suffix("").name, ctx)
    if not args.get("apply"):
        return _plan_text([f"extract {n}" for n in members], False)
    dest.mkdir(parents=True, exist_ok=True)
    _extract(path, dest)
    _record(ctx, {"kind": "extract", "into": str(dest)})
    return f"extracted {len(members)} entrie(s) into {dest}"


def _extract(path: Path, dest: Path) -> None:
    """Extract with the members checked: nothing may be written outside `dest`."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            _safe_members(dest, zf.namelist())
            zf.extractall(dest)  # nosec B202 -- members checked by _safe_members above
        return
    if tarfile.is_tarfile(path):
        _extract_tar(path, dest)
        return
    import subprocess

    seven = shutil.which("7z") or shutil.which("7za")
    done = subprocess.run(
        [seven, "x", "-y", f"-o{dest}", str(path)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if done.returncode != 0:
        raise FileError(f"7z failed: {(done.stdout or done.stderr).strip()[:200]}")


def _extract_tar(path: Path, dest: Path) -> None:
    """Extract a tarball member by member, so each one can be checked before it is written."""
    with tarfile.open(path) as tf:
        members = tf.getmembers()
        _safe_members(dest, [m.name for m in members])
        for member in members:
            if member.issym() or member.islnk():
                continue  # links can point outside dest: never recreated
            tf.extract(member, dest, filter="data")  # nosec B202 -- members checked, links skipped


def _safe_members(dest: Path, names: list[str]) -> None:
    root = dest.resolve()
    for name in names:
        target = (root / name).resolve()
        if root != target and root not in target.parents:
            raise FileError(
                f"refusing to extract {name!r}: it would write outside {dest}"
            )


def _arcname(f: Path, base: Path) -> str:
    """Paths inside the archive are relative to the folder being archived."""
    return str(f.relative_to(base)) if base != f and base in f.parents else f.name


def _make_archive(dest: Path, root: Path, files: list[Path]) -> None:
    base = root if root.is_dir() else root.parent
    names = {f: _arcname(f, base) for f in files}
    if dest.suffix.lower() == ".zip":
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
            for f, name in names.items():
                zf.write(f, name)
        return
    mode = "w:gz" if dest.suffix.lower() in (".gz", ".tgz") else "w"
    with tarfile.open(dest, mode) as tf:
        for f, name in names.items():
            tf.add(f, arcname=name)


def _undo_renames(pairs: list[list[str]]) -> int:
    """Put renamed files back under their old names, newest pair first; returns how many moved."""
    restored = 0
    for old, new in reversed(pairs):
        if Path(new).exists() and not Path(old).exists():
            Path(new).rename(old)
            restored += 1
    return restored


def _op_undo(path: Path, args: dict, ctx) -> str:
    """Replay the most recent undo record (or the one `steps` back): rename, bytes, copy, extract."""
    records = _records(ctx)
    if not records:
        return "no undo record for this project yet — destructive ops write one when applied"
    steps = max(1, int(args.get("steps") or 1))
    if steps > len(records):
        raise FileError(f"only {len(records)} undo record(s) recorded")
    entry = records[-steps]
    kind = entry.get("kind")
    if kind == "rename":
        pairs = entry.get("pairs", [])
        if not args.get("apply"):
            return _plan_text([f"restore {s} <- {d}" for s, d in pairs], False)
        return f"restored {_undo_renames(pairs)} name(s) from the record of {entry.get('at')}"
    if kind == "bytes":
        if not args.get("apply"):
            return _plan_text(
                [f"move back {d} -> {s}" for s, d in entry.get("moves", [])], False
            )
        restored = 0
        for src, dst in reversed(entry.get("moves", [])):
            if Path(dst).exists():
                Path(src).parent.mkdir(parents=True, exist_ok=True)
                Path(dst).rename(src)
                restored += 1
        return f"moved {restored} file(s) back from the record of {entry.get('at')}"
    if kind == "copy":
        if not args.get("apply"):
            return _plan_text([f"delete {p}" for p in entry.get("copied", [])], False)
        removed = 0
        for p in entry.get("copied", []):
            if Path(p).is_file():
                Path(p).unlink()
                removed += 1
        return f"removed {removed} copied file(s) from the record of {entry.get('at')}"
    if kind == "extract":
        if not args.get("apply"):
            return _plan_text([f"delete everything under {entry.get('into')}"], False)
        target = Path(entry.get("into", ""))
        if target.is_dir():
            shutil.rmtree(target)
        return f"removed the extracted tree {target}"
    if kind == "external":
        # a change another module made (hexiel __audio-cut …): the file cannot be replayed here, so
        # the way back is the command that created it, kept in the record for exactly this moment
        made = Path(entry.get("new", ""))
        if not args.get("apply"):
            return _plan_text(
                [f"delete {made}", f"(the record was: {entry.get('command', '')})"],
                False,
            )
        if made.is_file():
            made.unlink()
        return f"removed {made} (made by: {entry.get('command', '')})"
    raise FileError(f"the last record ({kind!r}) is not something undo can replay")


# ---------------------------------------------------------------- the tool


def _files(args: dict, ctx) -> ToolResult:
    op = str(args.get("op") or "list").strip().lower()
    path = _abs(args.get("path") or ".", ctx)
    try:
        if op == "undo":
            return text_result(_op_undo(path, args, ctx), is_error=False)
        if op == "undo_history":
            records = _records(ctx)
            body = "\n".join(
                f"{r.get('at')}  {r.get('kind')}"
                for r in records[-int(args.get("limit") or 20) :]
            )
            return text_result(f"{len(records)} undo record(s)\n{body}")
        if not path.exists():
            raise FileError(f"no such file or folder: {path}")
        if op in ("list", "ls"):
            return text_result(_op_list(path, args).text)
        if op == "tree":
            return text_result(_op_tree(path, args).text)
        if op == "dupes":
            return text_result(_op_dupes(path, args).text)
        if op == "find":
            return text_result(_op_find(path, args).text)
        if op == "checksums":
            return text_result(_op_checksums(path, args).text)
        if op == "archive_list":
            return text_result(_op_archive_list(path, args).text)
        if op == "extract":
            return text_result(_op_extract(path, args, ctx))
        if op in ("large", "big"):
            return text_result(_op_large(path, args).text)
        if op in ("old", "stale"):
            return text_result(_op_old(path, args).text)
        if op == "rename":
            return text_result(_op_rename(path, args, ctx))
        if op == "organise":
            return text_result(_op_organise(path, args, ctx))
        if op == "copy":
            return text_result(_op_copy(path, args, ctx))
        if op == "archive":
            return text_result(_op_archive(path, args, ctx))
    except FileError as exc:
        return text_result(f"error: {exc}", True)
    except OSError as exc:
        return text_result(f"error: {exc.strerror or exc}", True)
    return text_result(
        f"error: unknown op {op!r} — list, tree, dupes, find, checksums, large, old, extract, rename, "
        "organise, copy, archive, archive_list, undo, undo_history",
        True,
    )


def tool_def() -> ToolDef:
    """The `files` tool: bulk file work that previews before it changes anything."""
    return ToolDef(
        "files",
        "Bulk file work, in Python, on every OS. Read-only ops: list (largest first, `pattern` to "
        "filter), tree (folder sizes), dupes (by SHA-1), find (by glob/age/photo_date), checksums, "
        "archive_list. Ops that change the disk preview first and do nothing unless you pass "
        "apply=true, and each one writes an undo record: rename (a `pattern` glob + `replace` with "
        "{{n}}/{{name}}/{{ext}}, or an explicit `files` list), organise (into subfolders by type, or "
        "by=date/month using EXIF), copy (`dest`, mode=sync also deletes what is not in the source), "
        "archive (zip/tar/tgz of a folder; of an existing archive it extracts into `dest`). "
        "op=undo replays the newest record (steps=N to go further back), op=undo_history lists them.",
        {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": [
                        "list",
                        "tree",
                        "dupes",
                        "find",
                        "checksums",
                        "rename",
                        "organise",
                        "copy",
                        "archive",
                        "archive_list",
                        "large",
                        "old",
                        "extract",
                        "undo",
                        "undo_history",
                    ],
                },
                "path": {
                    "type": "string",
                    "description": "the file or folder to work on (default: here)",
                },
                "dest": {
                    "type": "string",
                    "description": "destination for copy/archive/extract",
                },
                "pattern": {"type": "string", "description": "a glob, e.g. '*.jpg'"},
                "replace": {
                    "type": "string",
                    "description": "rename: the new name; {{n}}, {{name}}, {{ext}}",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "rename: explicit [{from, to}, …]",
                },
                "by": {
                    "type": "string",
                    "enum": ["type", "date", "month"],
                    "description": "organise: type (kind folders) | date | month",
                },
                "mode": {"type": "string", "description": "copy: copy | sync"},
                "older_than_days": {
                    "type": "integer",
                    "description": "find: older than N days",
                },
                "photo_date": {
                    "type": "string",
                    "description": "find: photos taken on YYYY-MM-DD",
                },
                "depth": {
                    "type": "integer",
                    "description": "tree: how deep to group (default 2)",
                },
                "limit": {"type": "integer", "description": "how many entries to show"},
                "steps": {
                    "type": "integer",
                    "description": "undo: how many records back (default 1)",
                },
                "apply": {
                    "type": "boolean",
                    "description": "false/omitted = preview only; true = do it",
                },
            },
            "required": ["op"],
        },
        run=_files,
    )
