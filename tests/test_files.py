"""`files` — the bulk file tool. Every operation that changes anything must preview first and write an
undo record that can be replayed; the read-only listings must never touch a file. All files here are
made by the test (tiny, no fixtures, no network)."""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import files as F
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext


def ctx(tmp_path):
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


def run(c, op, **kw):
    return F._files({"op": op, **kw}, c)


def bucket(tmp_path):
    """Two identical photos, a text file, a markdown file and one big file."""
    (tmp_path / "a.txt").write_text("hello")
    (tmp_path / "photo1.jpg").write_bytes(b"same-bytes" * 4)
    (tmp_path / "photo2.jpg").write_bytes(b"same-bytes" * 4)
    (tmp_path / "notes.md").write_text("notes")
    (tmp_path / "big.bin").write_bytes(b"0" * 5000)
    return tmp_path


def names(tmp_path):
    return {
        p.name for p in tmp_path.rglob("*") if p.is_file() and ".hexiel" not in p.parts
    }


# ---------------------------------------------------------------- read-only listings


def test_list_shows_size_ordered_and_tree_sizes_the_folders(tmp_path):
    c = ctx(bucket(tmp_path))
    out = run(c, "list", limit=3)
    assert not out.is_error and "big.bin" in out.text and "5 file(s)" in out.text

    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/holiday.jpg").write_bytes(b"x" * 3000)
    tree = run(c, "tree")
    assert not tree.is_error and "photos" in tree.text
    assert "2.9 KB  photos" in tree.text  # the folder's own files, not the whole tree
    assert "big.bin" not in tree.text  # the tree is folders; list is what shows files
    assert ".hexiel" not in tree.text  # the tool's own records stay out of the tree


def test_find_filters_by_glob_and_never_writes(tmp_path):
    c = ctx(bucket(tmp_path))
    out = run(c, "find", pattern="*.jpg")
    assert (
        "photo1.jpg" in out.text
        and "photo2.jpg" in out.text
        and "a.txt" not in out.text
    )
    assert not (tmp_path / ".hexiel").exists()


def test_duplicates_group_by_content_not_by_name(tmp_path):
    c = ctx(bucket(tmp_path))
    out = run(c, "dupes")
    assert "photo1.jpg" in out.text and "photo2.jpg" in out.text
    assert "a.txt" not in out.text  # different bytes are never a group
    assert "reclaimable" in out.text


def test_checksums_are_stable(tmp_path):
    c = ctx(bucket(tmp_path))
    first, second = run(c, "checksums").text, run(c, "checksums").text
    assert first == second and "a.txt" in first


def test_large_lists_only_files_above_the_floor(tmp_path):
    c = ctx(bucket(tmp_path))
    out = run(c, "large", min_size="1KB")
    assert "big.bin" in out.text and "a.txt" not in out.text
    assert run(c, "large", min_size="10MB").text.startswith("no file")


def test_large_rejects_an_unreadable_size(tmp_path):
    out = run(ctx(bucket(tmp_path)), "large", min_size="lots")
    assert out.is_error and "10MB" in out.text


def test_old_finds_stale_files(tmp_path):
    c = ctx(bucket(tmp_path))
    stale = tmp_path / "ancient.txt"
    stale.write_text("x")
    long_ago = time.time() - 400 * 86400
    import os

    os.utime(stale, (long_ago, long_ago))
    out = run(c, "old", days=365)
    assert "ancient.txt" in out.text and "a.txt" not in out.text


# ---------------------------------------------------------------- rename: preview, apply, undo


def _records(tmp_path):
    path = tmp_path / ".hexiel" / "file-undo.jsonl"
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.is_file()
        else []
    )


def test_rename_previews_then_applies_and_undo_brings_the_names_back(tmp_path):
    c = ctx(bucket(tmp_path))
    preview = run(c, "rename", pattern="*.jpg", replace="holiday-{{n}}")
    assert "PREVIEW" in preview.text and "holiday-001.jpg" in preview.text
    assert not _records(tmp_path)  # a preview writes no undo record
    assert {"photo1.jpg", "photo2.jpg"} <= names(tmp_path)

    applied = run(c, "rename", pattern="*.jpg", replace="holiday-{{n}}", apply=True)
    assert not applied.is_error
    assert {"holiday-001.jpg", "holiday-002.jpg"} <= names(tmp_path)
    assert _records(tmp_path)[-1]["kind"] == "rename"

    assert "PREVIEW" in run(c, "undo").text
    undone = run(c, "undo", apply=True)
    assert not undone.is_error and "restored 2" in undone.text
    assert {"photo1.jpg", "photo2.jpg"} <= names(tmp_path)


def test_rename_keeps_the_extension_when_the_template_omits_it(tmp_path):
    c = ctx(bucket(tmp_path))
    run(c, "rename", pattern="*.jpg", replace="shot-{{name}}", apply=True)
    assert {"shot-photo1.jpg", "shot-photo2.jpg"} <= names(tmp_path)


def test_rename_refuses_to_overwrite_an_existing_name(tmp_path):
    c = ctx(bucket(tmp_path))
    out = run(c, "rename", pattern="a.txt", replace="notes.md", apply=True)
    assert out.is_error and "exists" in out.text.lower()
    assert (tmp_path / "a.txt").read_text() == "hello"  # the original is untouched


def test_undo_without_a_record_says_so(tmp_path):
    out = run(ctx(tmp_path), "undo", apply=True)
    assert not out.is_error and "no undo record" in out.text


def test_undo_history_lists_what_can_be_replayed(tmp_path):
    c = ctx(bucket(tmp_path))
    run(c, "rename", pattern="*.jpg", replace="x-{{n}}", apply=True)
    out = run(c, "undo_history")
    assert "rename" in out.text


# ---------------------------------------------------------------- organise, archive, copy


def test_organise_by_type_moves_into_kind_folders_and_undo_reverses_it(tmp_path):
    c = ctx(bucket(tmp_path))
    assert "PREVIEW" in run(c, "organise", by="type").text
    assert (tmp_path / "photo1.jpg").is_file()

    done = run(c, "organise", by="type", apply=True)
    assert not done.is_error
    assert (tmp_path / "images/photo1.jpg").is_file()
    assert (tmp_path / "documents/a.txt").is_file()

    run(c, "undo", apply=True)
    assert (tmp_path / "photo1.jpg").is_file()


def test_organise_by_month_uses_one_folder_per_month(tmp_path):
    """`by=month` groups only what is in the folder itself, under a YYYY-MM name."""
    c = ctx(bucket(tmp_path))
    out = run(c, "organise", by="month", apply=True)
    assert not out.is_error
    moved = [p for p in tmp_path.rglob("a.txt") if ".hexiel" not in p.parts]
    assert len(moved) == 1
    parent = moved[0].parent.name
    assert parent == time.strftime("%Y-%m") and parent[:4].isdigit()


def test_archive_makes_a_zip_then_extract_unpacks_it(tmp_path):
    c = ctx(bucket(tmp_path))
    assert "PREVIEW" in run(c, "archive", dest="pack.zip").text
    assert not (tmp_path / "pack.zip").exists()

    made = run(c, "archive", dest="pack.zip", apply=True)
    assert not made.is_error and (tmp_path / "pack.zip").is_file()
    listing = run(c, "archive_list", path="pack.zip")
    assert "a.txt" in listing.text and "notes.md" in listing.text

    out = run(
        c, "extract", path="pack.zip", dest=str(tmp_path / "unpacked"), apply=True
    )
    assert not out.is_error
    assert (tmp_path / "unpacked/a.txt").read_text() == "hello"


def test_extract_refuses_a_zip_that_climbs_out_of_the_destination(tmp_path):
    import zipfile

    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../escaped.txt", "nope")
    out = run(ctx(tmp_path), "extract", path="evil.zip", dest="here", apply=True)
    assert out.is_error
    assert not (tmp_path.parent / "escaped.txt").exists()


def test_copy_moves_one_file_and_sync_reports_the_tree(tmp_path):
    c = ctx(bucket(tmp_path))
    assert "PREVIEW" in run(c, "copy", path="a.txt", dest="backup/copy.txt").text
    assert not (tmp_path / "backup/copy.txt").exists()

    out = run(c, "copy", path="a.txt", dest="backup/copy.txt", apply=True)
    assert not out.is_error and (tmp_path / "backup/copy.txt").read_text() == "hello"

    synced = run(c, "copy", path=".", dest="backup", mode="sync", apply=True)
    assert not synced.is_error and (tmp_path / "backup/notes.md").is_file()

    run(c, "undo", apply=True)
    assert not (
        tmp_path / "backup/notes.md"
    ).exists()  # undo removes what the copy added


# ---------------------------------------------------------------- safety rails


def test_unknown_op_lists_the_ops(tmp_path):
    out = run(ctx(tmp_path), "frobnicate")
    assert out.is_error and "rename" in out.text and "dupes" in out.text


def test_missing_path_is_an_error_not_a_traceback(tmp_path):
    out = run(ctx(tmp_path), "list", path="nope")
    assert out.is_error and "no such file or folder" in out.text
