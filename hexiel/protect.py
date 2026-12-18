"""Lock a file with a password, and delete a file so its bytes are gone.

Two jobs that belong together because both are about a file's bytes outliving the moment you want them to:

- `op=encrypt` / `op=decrypt` wrap a file so only the password opens it. AES-256-GCM via `cryptography`,
  with the key derived by scrypt. The format is written down in `MAGIC` and explained in the module so the
  file can be opened again without this program.
- `op=shred` overwrites a file before removing it, so the data is not merely unlinked.

What shred can and cannot promise is stated plainly in the result, because a tool that overstates this is
worse than one that says nothing: overwriting works on the blocks the file's own data sits on. On a
copy-on-write filesystem (btrfs, ZFS, APFS), on an SSD with wear levelling, or on any journaling filesystem
that has already written a copy elsewhere, the old bytes may survive somewhere this cannot reach. The honest
answer for data that must not be recovered is full-disk encryption applied before the file existed.
"""

import getpass
import hashlib
import os
import secrets
from pathlib import Path

from .tools import ToolContext, ToolDef, ToolResult, text_result

MAGIC = b"HEXIEL1\n"  # written at the top of an encrypted file so a mistake is obvious
SALT_BYTES = 16
NONCE_BYTES = 12
KEY_BYTES = 32
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
MAX_FILE = (
    1 << 30
)  # 1 GiB: above this it reads the whole file into memory, which is not kind
SHRED_PASSES = 3
CHUNK = 1 << 20


class ProtectError(Exception):
    """Something the caller did or asked for that cannot work. Reported, never raised to the model."""


def _crypto():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        return AESGCM
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise ProtectError(
            "encryption needs the `cryptography` package: pip install cryptography\n"
            "  (or: pip install hexiel[protect])"
        ) from exc


def _key(password: str, salt: bytes) -> bytes:
    """A 32-byte key from a password. scrypt is deliberately slow: it is the only thing between a stolen
    file and its contents."""
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=KEY_BYTES,
        maxmem=0,
    )


def _password(args: dict, confirm: bool) -> str:
    """The password for this call. From `password` when given, else asked for interactively.

    Never read from the environment or a file: those are how a password ends up somewhere it can be read."""
    given = args.get("password")
    if given:
        return str(given)
    first = getpass.getpass("password: ")
    if not first:
        raise ProtectError("no password given")
    if confirm and getpass.getpass("repeat: ") != first:
        raise ProtectError("the passwords do not match")
    return first


def _size_check(path: Path) -> None:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ProtectError(f"cannot read {path}: {exc}") from exc
    if size > MAX_FILE:
        raise ProtectError(
            f"{path} is {size / 1e9:.1f} GB; the limit is {MAX_FILE / 1e9:.0f} GB"
        )


# ---------------------------------------------------------------- encrypt / decrypt


def _encrypt(path: Path, password: str, delete_source: bool) -> str:
    AESGCM = _crypto()
    _size_check(path)
    salt, nonce = secrets.token_bytes(SALT_BYTES), secrets.token_bytes(NONCE_BYTES)
    key = _key(password, salt)
    data = path.read_bytes()
    blob = MAGIC + salt + nonce + AESGCM(key).encrypt(nonce, data, MAGIC)
    out = path.with_name(path.name + ".enc")
    if out.exists():
        raise ProtectError(f"{out} already exists - refusing to overwrite it")
    # Write the new file first, and only remove the original once it is safely on disk.
    out.write_bytes(blob)
    removed = ""
    if delete_source:
        path.unlink()
        removed = f"\nthe original {path.name} was removed"
    return (
        f"encrypted {path.name} -> {out.name} ({len(data)} bytes in, {len(blob)} bytes out)\n"
        f"AES-256-GCM, key from scrypt. Decrypt with: protect op=decrypt path={out.name}{removed}"
    )


def _decrypt(path: Path, password: str, delete_source: bool) -> str:
    AESGCM = _crypto()
    _size_check(path)
    blob = path.read_bytes()
    if not blob.startswith(MAGIC):
        raise ProtectError(
            f"{path.name} is not a hexiel-encrypted file (no {MAGIC.strip().decode()} header)"
        )
    body = blob[len(MAGIC) :]
    salt, nonce, payload = (
        body[:SALT_BYTES],
        body[SALT_BYTES : SALT_BYTES + NONCE_BYTES],
        body[SALT_BYTES + NONCE_BYTES :],
    )
    if len(salt) != SALT_BYTES or len(nonce) != NONCE_BYTES or not payload:
        raise ProtectError(f"{path.name} is truncated or damaged")
    key = _key(password, salt)
    try:
        data = AESGCM(key).decrypt(nonce, payload, MAGIC)
    except Exception as exc:
        raise ProtectError(
            "could not decrypt: wrong password, or the file has been altered since it was encrypted"
        ) from exc
    # .enc is the name encrypt() produces; a file with any other name keeps it and just loses the suffix.
    name = path.name[:-4] if path.name.endswith(".enc") else path.name + ".decrypted"
    out = path.with_name(name)
    if out.exists():
        raise ProtectError(f"{out} already exists - refusing to overwrite it")
    out.write_bytes(data)
    removed = ""
    if delete_source:
        path.unlink()
        removed = f"\nthe encrypted file {path.name} was removed"
    return f"decrypted {path.name} -> {out.name} ({len(data)} bytes){removed}"


# ---------------------------------------------------------------- shred


def _shred(path: Path, passes: int) -> str:
    """Overwrite with random bytes, then with zeros, then unlink. Reports what that does and does not do."""
    _size_check(path)
    size = path.stat().st_size
    if size == 0:
        path.unlink()
        return f"{path.name} was empty; removed"
    try:
        with open(path, "r+b", buffering=0) as handle:
            for _ in range(max(1, passes)):
                handle.seek(0)
                remaining = size
                while remaining:
                    block = min(CHUNK, remaining)
                    handle.write(secrets.token_bytes(block))
                    remaining -= block
                handle.flush()
                os.fsync(handle.fileno())
            handle.seek(0)
            remaining = size
            while (
                remaining
            ):  # a final zero pass, so a random-looking block is not left behind
                block = min(CHUNK, remaining)
                handle.write(b"\0" * block)
                remaining -= block
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise ProtectError(f"could not overwrite {path.name}: {exc}") from exc
    path.unlink()
    return (
        f"shredded {path.name} ({size} bytes overwritten with random data, then zeros, then removed)\n"
        f"on a copy-on-write filesystem (btrfs, ZFS, APFS), an SSD, or any filesystem that already wrote a "
        f"copy elsewhere, the old bytes may still exist where this cannot reach. Overwriting is not a "
        f"guarantee - full-disk encryption applied before the file existed is."
    )


# ---------------------------------------------------------------- ops


def _resolve(ctx: ToolContext, raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(ctx.cwd) / path
    if not path.exists():
        raise ProtectError(f"no such file: {path}")
    if not path.is_file():
        raise ProtectError(f"not a file: {path}")
    return path


def _op_encrypt(args: dict, ctx: ToolContext) -> ToolResult:
    from .helpers import as_bool_flag

    path = _resolve(ctx, str(args.get("path") or ""))
    return text_result(
        _encrypt(path, _password(args, True), as_bool_flag(args.get("delete_source"), default=False))
    )


def _op_decrypt(args: dict, ctx: ToolContext) -> ToolResult:
    from .helpers import as_bool_flag

    path = _resolve(ctx, str(args.get("path") or ""))
    return text_result(
        _decrypt(path, _password(args, False), as_bool_flag(args.get("delete_source"), default=False))
    )


def _op_shred(args: dict, ctx: ToolContext) -> ToolResult:
    path = _resolve(ctx, str(args.get("path") or ""))
    passes = int(args.get("passes") or SHRED_PASSES)
    if not args.get("yes"):
        return text_result(
            f"this would overwrite and delete {path} ({path.stat().st_size} bytes), and it cannot be undone.\n"
            f"call again with yes=true to do it"
        )
    return text_result(_shred(path, passes))


def run(args: dict, ctx: ToolContext) -> ToolResult:
    op = str(args.get("op") or "")
    try:
        if op == "encrypt":
            return _op_encrypt(args, ctx)
        if op == "decrypt":
            return _op_decrypt(args, ctx)
        if op == "shred":
            return _op_shred(args, ctx)
    except ProtectError as exc:
        return text_result(str(exc), is_error=True)
    return text_result(f"unknown op '{op}': encrypt, decrypt, shred", is_error=True)


def tool_def() -> ToolDef:
    """The `protect` tool: password-lock a file, or destroy one."""
    return ToolDef(
        "protect",
        "Lock a file with a password, or destroy a file's contents. op=encrypt writes <name>.enc "
        "(AES-256-GCM, key from scrypt; the original is kept unless delete_source=true) and never "
        "overwrites an existing output. op=decrypt reverses it. op=shred overwrites a file with random "
        "data and then zeros before deleting it - which reduces, but cannot guarantee, that it is "
        "unrecoverable. The password comes from `password`, else it is asked for interactively; it is "
        "never read from a file or the environment.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["encrypt", "decrypt", "shred"]},
                "path": {
                    "type": "string",
                    "description": "the file to encrypt, decrypt or shred",
                },
                "password": {
                    "type": "string",
                    "description": "omit to be asked for it interactively",
                },
                "delete_source": {
                    "type": "boolean",
                    "description": "for encrypt/decrypt: remove the input once the output is written",
                },
                "passes": {
                    "type": "integer",
                    "description": f"overwrite passes for shred (default {SHRED_PASSES})",
                },
                "yes": {
                    "type": "boolean",
                    "description": "confirm a shred, which cannot be undone",
                },
            },
            "required": ["op", "path"],
        },
        readonly=False,
        run=run,
    )
