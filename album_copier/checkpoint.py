"""Resumable, verified publication of a single original on the destination volume."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
import unicodedata
from collections.abc import Callable, Iterable
from contextlib import contextmanager, suppress
from functools import cache
from pathlib import Path


WORK_DIR = ".iphone-copy-work"
_MARKER = b"iPhone Album Copier checkpoint v1\n"
_INTERVAL = 8 * 1024 * 1024
_BLOCK = 1024 * 1024


def _plain(path: Path, directory=False) -> bool:
    """Reject links, junctions, and externally hard-linked checkpoint files."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not correct_type or reparse or (not directory and info.st_nlink != 1):
        raise OSError(f"Unsafe checkpoint path: {path}")
    return True


class _Files:
    def __init__(self, target: Path):
        self.folder = target.parent / WORK_DIR
        name = unicodedata.normalize("NFC", target.name).casefold().encode("utf-8")
        key = hashlib.sha256(name).hexdigest()
        self.lock = self.folder / (key + ".lock")
        self.record = self.folder / (key + ".json")
        self.pending = self.folder / (key + ".new")
        self.data = self.folder / (key + ".data")

    def discard(self):
        for path in (self.data, self.record, self.pending):
            if _plain(path):
                path.unlink()


def _token(identity: str, version: str | None, size: int) -> str:
    return hashlib.sha256(json.dumps([identity, version, size]).encode()).hexdigest()


def _decode_digest(text: str) -> bytes:
    if not isinstance(text, str) or len(text) != 64:
        raise ValueError("Invalid checkpoint digest.")
    digest = bytes.fromhex(text)
    if digest.hex() != text:
        raise ValueError("Invalid checkpoint digest.")
    return digest


def _state(files: _Files, token: str, size: int) -> tuple[int, bytes, bytes | None]:
    if _plain(files.record) and _plain(files.data):
        try:
            with files.record.open("rb") as state:
                record = json.loads(state.read(1024))
            offset = record["offset"]
            digest = _decode_digest(record["digest"])
            expected = record["expected"]
            if expected is not None:
                expected = _decode_digest(expected)
            if (record["token"] == token and type(offset) is int and 0 < offset <= size
                    and files.data.stat().st_size >= offset):
                return offset, digest, expected
        except (ValueError, TypeError, KeyError, UnicodeError):
            pass
    return 0, b"", None


def checkpoint_bytes(target: Path, identity: str, version: str | None, size: int) -> int:
    """Count reusable allocation for preflight without creating any files."""
    if version is None:
        return 0
    files = _Files(target)
    try:
        if _plain(target.parent, directory=True) and _plain(files.folder, directory=True) and _plain(files.lock):
            with files.lock.open("rb") as lock:
                if lock.read(len(_MARKER) + 1) == _MARKER:
                    return _state(files, _token(identity, version, size), size)[0]
    except OSError:
        pass
    return 0


@cache
def _windows_kernel():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    return kernel


def _windows_lease(path: Path):
    """Request delete access up front so cleanup and unlocking cannot race."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = _windows_kernel()
    # GENERIC_READ | GENERIC_WRITE | DELETE, FILE_SHARE_READ, OPEN_ALWAYS,
    # FILE_FLAG_OPEN_REPARSE_POINT (an existing symlink must never be followed).
    raw = kernel.CreateFileW(str(path), 0xC0010000, 1, None, 4, 0x00200000, None)
    error = ctypes.get_last_error()
    if raw == wintypes.HANDLE(-1).value:
        if error == 32:  # ERROR_SHARING_VIOLATION
            raise OSError("Another copy is already writing this destination file.")
        raise ctypes.WinError(error)
    handle = os.fdopen(msvcrt.open_osfhandle(raw, os.O_RDWR | os.O_BINARY), "r+b")

    def remove():
        flag = ctypes.c_ubyte(1)
        # FileDispositionInfo marks the name for deletion while still owned.
        if not kernel.SetFileInformationByHandle(wintypes.HANDLE(raw), 4, ctypes.byref(flag), 1):
            raise ctypes.WinError(ctypes.get_last_error())

    return handle, error != 183, remove  # ERROR_ALREADY_EXISTS


def _lease(path: Path):
    if os.name == "nt":
        return _windows_lease(path)
    import fcntl

    try:
        handle = path.open("x+b")
        created = True
    except FileExistsError:
        _plain(path)
        handle = path.open("r+b")
        created = False
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise OSError("Another copy is already writing this destination file.") from exc
    return handle, created, path.unlink


def _work_folder(folder: Path):
    try:
        folder.mkdir()
    except FileExistsError:
        _plain(folder, directory=True)
    else:
        if os.name == "nt":
            import ctypes

            # A leading dot alone does not hide a directory in Windows Explorer.
            ctypes.windll.kernel32.SetFileAttributesW(str(folder), stat.FILE_ATTRIBUTE_HIDDEN)


@contextmanager
def _exclusive(files: _Files):
    deadline = time.monotonic() + 0.5
    while True:
        try:
            _work_folder(files.folder)
            handle, created, unlink = _lease(files.lock)
            break
        except (FileNotFoundError, PermissionError):
            # Windows can briefly keep the directory name in delete-pending state.
            if time.monotonic() >= deadline or not files.folder.parent.is_dir():
                raise
            time.sleep(0.01)

    remove_lock = False
    try:
        if not _plain(files.lock) or not os.path.samestat(os.fstat(handle.fileno()), files.lock.lstat()):
            raise OSError("Checkpoint ownership changed. Retry the copy.")
        remove_lock = created
        handle.seek(0)
        marker = handle.read(len(_MARKER) + 1)
        if marker != _MARKER:
            # A process may have stopped between exclusive creation and the first write.
            occupied = any(_plain(path) for path in (files.data, files.record, files.pending))
            if (not created and marker) or occupied:
                raise OSError(f"Unrecognized files occupy the checkpoint for {files.data.name}.")
            handle.seek(0)
            handle.write(_MARKER)
            handle.flush()
        remove_lock = False
        try:
            yield
        finally:
            remove_lock = not any(os.path.lexists(path) for path in (files.data, files.record, files.pending))
    finally:
        if remove_lock:
            with suppress(OSError):
                unlink()
        with suppress(OSError):
            handle.close()  # The OS also releases ownership after a process exit.
        with suppress(OSError):
            files.folder.rmdir()


def cleanup_verified(target: Path):
    """Reclaim journals left by an exit between atomic publish and normal cleanup."""
    files = _Files(target)
    try:
        if not (_plain(target.parent, directory=True) and _plain(files.folder, directory=True)
                and _plain(files.lock)):
            return
        with files.lock.open("rb") as lock:
            if lock.read(len(_MARKER) + 1) != _MARKER:
                return
        with _exclusive(files):
            if os.path.lexists(files.data):
                # POSIX publication can be interrupted between link() and unlink().
                # A different inode may still be useful for a different original.
                info = files.data.lstat()
                if (not stat.S_ISREG(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or
                    not os.path.samestat(info, target.lstat())):
                    return
                files.data.unlink()
            files.discard()
    except OSError:
        # A concurrently active writer owns its state and performs its own cleanup.
        return


def _hash_prefix(stream, size: int, check_cancel):
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        check_cancel()
        chunk = stream.read(min(_BLOCK, remaining))
        if not chunk:
            break
        digest.update(chunk)
        remaining -= len(chunk)
    return digest


def _save(files, stream, token, offset, digest, expected):
    # Commit the payload before its journal. Any uncommitted tail is truncated on retry.
    stream.flush()
    os.fsync(stream.fileno())
    record = {"token": token, "offset": offset, "digest": digest.hexdigest(),
              "expected": expected.hex() if expected is not None else None}
    _plain(files.pending)
    with files.pending.open("w", encoding="utf-8") as journal:
        json.dump(record, journal)
        journal.flush()
        os.fsync(journal.fileno())
    os.replace(files.pending, files.record)


def _publish(data: Path, target: Path):
    if os.name == "nt":
        data.rename(target)  # Fails if the destination now exists; works on FAT/exFAT.
    else:
        os.link(data, target)
        with suppress(OSError):
            data.unlink()


@contextmanager
def _source_blocks(iterable):
    blocks = iter(iterable)
    try:
        yield blocks
    finally:
        close = getattr(blocks, "close", None)
        if close is not None:
            close()


def _download(files, target, size, token, version, read_from, check_cancel, progress, expected):
    offset, prefix_hash, known = _state(files, token, size) if version is not None else (0, b"", None)
    if known is not None and expected is not None and expected != known:
        offset = 0
    expected = expected or known
    if not offset:
        files.discard()
    with files.data.open("r+b" if offset else "x+b") as out:
        digest = _hash_prefix(out, offset, check_cancel)
        if offset and digest.digest() != prefix_hash:
            offset, digest = 0, hashlib.sha256()
        out.seek(offset)
        out.truncate()
        progress(offset)
        saved = offset
        exhausted = False
        try:
            with _source_blocks(read_from(offset)) as blocks:
                for chunk in blocks:
                    check_cancel()
                    if offset + len(chunk) > size:
                        raise OSError(f"Expected {size:,} bytes for {target.name}. The source supplied more.")
                    out.write(chunk)
                    digest.update(chunk)
                    offset += len(chunk)
                    progress(offset)
                    if version is not None and offset - saved >= _INTERVAL and offset < size:
                        _save(files, out, token, offset, digest, expected)
                        saved = offset
                exhausted = True
            if offset != size:
                raise OSError(f"Expected {size:,} bytes for {target.name}, received {offset:,}.")
            check_cancel()
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            # A controlled interruption preserves even a small final prefix.
            if version is not None and offset > saved and (offset < size or exhausted):
                with suppress(OSError):
                    _save(files, out, token, offset, digest, expected)
            raise
    return digest, expected


def copy_verified(
    target: Path,
    identity: str,
    version: str | None,
    size: int,
    read_from: Callable[[int], Iterable[bytes]],
    check_source: Callable[[], None],
    check_cancel: Callable[[], None],
    progress: Callable[[int], None],
    *,
    expected_digest: bytes | None = None,
) -> bytes:
    """Resume a checked prefix, hash incoming bytes, reread the output, and publish.

    The caller supplies a source version specific to the device and original. Its
    reader validates that version on exhaustion, including a resume at EOF.
    """
    check_cancel()
    check_source()
    if expected_digest is not None and (not isinstance(expected_digest, bytes) or len(expected_digest) != 32):
        raise ValueError("Expected a binary SHA-256 digest.")
    if not _plain(target.parent, directory=True):
        raise OSError(f"Destination album folder is unavailable: {target.parent}")
    files = _Files(target)
    token = _token(identity, version, size)
    with _exclusive(files):
        try:
            digest, expected_digest = _download(
                files, target, size, token, version, read_from, check_cancel, progress, expected_digest,
            )
            received = digest.digest()
            retain = version is not None
            try:
                with files.data.open("rb") as local:
                    actual = _hash_prefix(local, size, check_cancel).digest()
                    verified = actual == received and local.tell() == size and not local.read(1)
                if not verified or (expected_digest is not None and actual != expected_digest):
                    retain = False
                    with suppress(OSError):
                        files.discard()
                    raise OSError(f"SHA-256 verification failed for {target.name}.")
                check_source()
                check_cancel()
                _publish(files.data, target)
            except BaseException:
                with suppress(OSError):
                    if retain and files.data.exists() and not target.exists():
                        with files.data.open("r+b") as out:
                            _save(files, out, token, size, digest, expected_digest)
                raise
        finally:
            # Publication is the commit point. An interrupted journal cleanup
            # is retried on a verified skip and must not change the copy result.
            with suppress(OSError):
                if version is None or not files.record.exists() or not files.data.exists() or target.exists():
                    files.discard()
        return received
