"""The `protect` tool: password-lock a file, or destroy one.

The encryption tests check the properties that matter when the trust boundary is a file rather than a process:
the plaintext must not appear in the output, a wrong password must not open it, and an altered file must be
detected rather than silently mis-decrypted.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hexiel import protect
from hexiel.tools import Toolchain, ToolContext

SECRET = "the launch code is 1234\n"


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


@pytest.fixture
def src(tmp_path):
    path = tmp_path / "secret.txt"
    path.write_text(SECRET)
    return path


# ---------------------------------------------------------------- encrypt


def test_encrypt_writes_a_separate_file_and_leaves_the_original(ctx, src):
    result = protect.run(
        {"op": "encrypt", "path": str(src), "password": "hunter2"}, ctx
    )
    assert not result.is_error, result.text
    enc = src.with_name(src.name + ".enc")
    assert enc.exists() and src.exists(), (
        "the original is kept unless delete_source is asked for"
    )


def test_the_plaintext_is_not_in_the_encrypted_file(ctx, src):
    """The whole point. A key derived and then ignored would still produce a file that opens."""
    protect.run({"op": "encrypt", "path": str(src), "password": "hunter2"}, ctx)
    raw = src.with_name(src.name + ".enc").read_bytes()
    assert SECRET.encode() not in raw
    assert b"launch code" not in raw
    assert raw.startswith(protect.MAGIC), (
        "the header is what tells a reader it is encrypted"
    )


def test_encrypting_twice_does_not_overwrite_the_first_file(ctx, src):
    protect.run({"op": "encrypt", "path": str(src), "password": "hunter2"}, ctx)
    again = protect.run({"op": "encrypt", "path": str(src), "password": "hunter2"}, ctx)
    assert again.is_error and "already exists" in again.text


def test_encrypt_then_decrypt_round_trips(ctx, src):
    protect.run({"op": "encrypt", "path": str(src), "password": "hunter2"}, ctx)
    enc = src.with_name(src.name + ".enc")
    src.unlink()
    result = protect.run(
        {"op": "decrypt", "path": str(enc), "password": "hunter2"}, ctx
    )
    assert not result.is_error, result.text
    assert src.read_text() == SECRET


def test_a_wrong_password_does_not_decrypt(ctx, src):
    protect.run({"op": "encrypt", "path": str(src), "password": "hunter2"}, ctx)
    enc = src.with_name(src.name + ".enc")
    src.unlink()
    result = protect.run(
        {"op": "decrypt", "path": str(enc), "password": "hunter3"}, ctx
    )
    assert result.is_error and "wrong password" in result.text.lower()
    assert not src.exists(), "nothing may be written when the password is wrong"


def test_an_altered_file_is_detected_not_silently_decrypted(ctx, src):
    """AES-GCM authenticates. Flipping one bit of ciphertext must fail loudly, never return other bytes."""
    protect.run({"op": "encrypt", "path": str(src), "password": "hunter2"}, ctx)
    enc = src.with_name(src.name + ".enc")
    raw = bytearray(enc.read_bytes())
    raw[-1] ^= 0x01
    enc.write_bytes(bytes(raw))
    src.unlink()
    result = protect.run(
        {"op": "decrypt", "path": str(enc), "password": "hunter2"}, ctx
    )
    assert result.is_error and "altered" in result.text


def test_decrypting_a_file_that_was_never_encrypted_says_so(ctx, src):
    result = protect.run(
        {"op": "decrypt", "path": str(src), "password": "hunter2"}, ctx
    )
    assert result.is_error and "not a hexiel-encrypted file" in result.text


def test_delete_source_removes_the_input_only_after_writing_the_output(ctx, src):
    protect.run(
        {
            "op": "encrypt",
            "path": str(src),
            "password": "hunter2",
            "delete_source": True,
        },
        ctx,
    )
    assert not src.exists(), "the original was asked to go"
    assert src.with_name(src.name + ".enc").exists(), (
        "the encrypted file must exist first"
    )


def test_delete_source_false_as_a_string_keeps_the_original(ctx, src):
    """bool("false") is True: a model sending delete_source="false" must not lose the source file."""
    protect.run(
        {
            "op": "encrypt",
            "path": str(src),
            "password": "hunter2",
            "delete_source": "false",
        },
        ctx,
    )
    assert src.exists(), "a string 'false' means keep the original"
    assert src.with_name(src.name + ".enc").exists()


def test_the_password_is_never_read_from_the_environment(ctx, src, monkeypatch):
    """A password in the environment is a password in every process listing and crash report."""
    monkeypatch.setenv("HEXIEL_PASSWORD", "from-the-environment")
    monkeypatch.setattr(protect.getpass, "getpass", lambda prompt="": "typed-in")
    result = protect.run({"op": "encrypt", "path": str(src)}, ctx)
    assert not result.is_error, result.text
    enc = src.with_name(src.name + ".enc")
    src.unlink()
    # the environment value must NOT open it; what the user typed must
    from_env = protect.run(
        {"op": "decrypt", "path": str(enc), "password": "from-the-environment"}, ctx
    )
    assert from_env.is_error, "a password from the environment must not work"
    assert not src.exists(), "a failed decrypt must not leave a file behind"
    typed = protect.run(
        {"op": "decrypt", "path": str(enc), "password": "typed-in"}, ctx
    )
    assert not typed.is_error, typed.text
    assert src.read_text() == SECRET


def test_a_mismatched_confirmation_is_refused(ctx, src, monkeypatch):
    answers = iter(["one", "two"])
    monkeypatch.setattr(protect.getpass, "getpass", lambda prompt="": next(answers))
    result = protect.run({"op": "encrypt", "path": str(src)}, ctx)
    assert result.is_error and "do not match" in result.text
    assert not src.with_name(src.name + ".enc").exists()


def test_a_missing_file_is_reported_not_raised(ctx, tmp_path):
    result = protect.run(
        {"op": "encrypt", "path": str(tmp_path / "nope.txt"), "password": "x"}, ctx
    )
    assert result.is_error and "no such file" in result.text


def test_a_directory_is_refused(ctx, tmp_path):
    result = protect.run({"op": "encrypt", "path": str(tmp_path), "password": "x"}, ctx)
    assert result.is_error and "not a file" in result.text


# ---------------------------------------------------------------- shred


def test_shred_needs_confirmation_and_then_really_removes(ctx, src):
    preview = protect.run({"op": "shred", "path": str(src)}, ctx)
    assert src.exists(), "nothing may happen without yes=true"
    assert "cannot be undone" in preview.text and "yes=true" in preview.text
    done = protect.run({"op": "shred", "path": str(src), "yes": True}, ctx)
    assert not done.is_error, done.text
    assert not src.exists()


def test_shred_overwrites_before_removing(ctx, tmp_path):
    """Not just unlink: the bytes on those blocks are replaced first, so a recovery tool that reads the
    blocks finds something else. Checked by watching the file while it still exists."""
    path = tmp_path / "data.txt"
    path.write_text("SENSITIVE-CONTENT-AAAA")
    seen = []
    real_unlink = Path.unlink

    def spy(self, *a, **k):
        if self == path:
            seen.append(path.read_bytes())
        return real_unlink(self, *a, **k)

    Path.unlink = spy
    try:
        protect.run(
            {"op": "shred", "path": str(path), "yes": True},
            ctx=ToolContext(cwd=str(tmp_path), chain=Toolchain()),
        )
    finally:
        Path.unlink = real_unlink
    assert seen, "the file was removed without being written to"
    assert b"SENSITIVE" not in seen[0], (
        "the content was still there when it was removed"
    )


def test_shred_says_what_it_cannot_promise(ctx, src):
    """On copy-on-write and SSDs the old bytes can survive. Claiming otherwise would be a lie with
    consequences, so the answer has to say so."""
    text = protect.run({"op": "shred", "path": str(src), "yes": True}, ctx).text
    assert "copy-on-write" in text and "not a guarantee" in text


def test_shred_an_empty_file_still_removes_it(ctx, tmp_path):
    path = tmp_path / "empty.txt"
    path.touch()
    assert not protect.run(
        {"op": "shred", "path": str(path), "yes": True}, ctx
    ).is_error
    assert not path.exists()


# ---------------------------------------------------------------- shape


def test_the_tool_is_writable_so_it_goes_through_approval():
    """encrypt and shred both change files irreversibly; neither may run without the gate."""
    tool = protect.tool_def()
    assert tool.name == "protect"
    assert tool.readonly is False


def test_unknown_op_is_refused(ctx, src):
    assert protect.run({"op": "explode", "path": str(src)}, ctx).is_error
